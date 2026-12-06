import { getBatchKlineStreamUrl } from "../../../services/api.js";
import { isJsonRecord, type JsonRecord } from "../../../services/apiPayloadParsers.js";
import { canonicalizeIntervalValue, type IntervalString } from "../../../utils/intervals.js";
import type {
  KlineStreamControlMessage,
  KlineStreamController,
  KlineStreamFactory,
  KlineStreamOptions,
  KlineStreamSeries,
  KlineStreamSocket,
} from "../klineContracts.js";
import { klineSeriesIdentityQuery } from "../klineSeriesIdentity.js";
import { isPermanentSubscriptionFailure, parseKlineStreamMessage } from "./klineStreamMessages.js";

const SOCKET_OPEN = 1;

interface LogicalBatchSubscription {
  clientId: string;
  series: KlineStreamSeries;
  wireIdentity: Record<string, string>;
  intervals: IntervalString[];
  options: KlineStreamOptions;
  controller: KlineStreamController;
  closed: boolean;
  serverState: "absent" | "subscribing" | "subscribed";
  activeIntervals: IntervalString[];
  rejectedIntervals: Set<IntervalString>;
  retryAttempt: number;
  retryTimer: ReturnType<typeof setTimeout> | null;
}

export interface BatchKlineStreamCoordinatorOptions {
  socketFactory?: (url: string) => KlineStreamSocket;
  url?: string;
}

function canonicalIntervals(values: readonly IntervalString[] = []): IntervalString[] {
  const result = new Set<IntervalString>();
  values.forEach((value) => {
    const canonical = canonicalizeIntervalValue(value);
    if (canonical) result.add(canonical);
  });
  return [...result];
}

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function stringList(value: unknown): IntervalString[] {
  return Array.isArray(value)
    ? canonicalIntervals(value.filter((item): item is IntervalString => typeof item === "string"))
    : [];
}

/** One window-level physical socket with stable logical client IDs per Cell. */
export class BatchKlineStreamCoordinator {
  readonly reconnects = true;
  private readonly subscriptions = new Map<string, LogicalBatchSubscription>();
  private readonly socketFactory: (url: string) => KlineStreamSocket;
  private readonly url: string | undefined;
  private socket: KlineStreamSocket | null = null;
  private sequence = 0;
  private requestSequence = 0;
  private readonly counts = {
    messages: 0,
    klines: 0,
    closed: 0,
    amended: 0,
    parseErrors: 0,
    socketOpens: 0,
    socketCloses: 0,
    retriesScheduled: 0,
    retriesSent: 0,
  };

  constructor(options: BatchKlineStreamCoordinatorOptions = {}) {
    this.socketFactory = options.socketFactory || ((url) => new WebSocket(url));
    this.url = options.url;
  }

  readonly subscribe: KlineStreamFactory = (series, options = {}) => {
    const clientId = `chart-cell-${++this.sequence}`;
    const subscription = {
      clientId,
      series: { ...series },
      wireIdentity: klineSeriesIdentityQuery(series.exchange, series),
      intervals: canonicalIntervals(options.intervals),
      options,
      controller: null as unknown as KlineStreamController,
      closed: false,
      serverState: "absent" as const,
      activeIntervals: [],
      rejectedIntervals: new Set<IntervalString>(),
      retryAttempt: 0,
      retryTimer: null,
    };
    subscription.controller = {
      reconnects: this.reconnects,
      readyState: () => this.socket?.readyState,
      isOpen: () => this.isOpen(),
      send: (payload) => this.sendRaw(payload),
      sendPing: () => this.sendRaw("ping"),
      updateIntervals: (intervals) => {
        if (subscription.closed) return;
        subscription.intervals = canonicalIntervals(intervals);
        for (const rejected of subscription.rejectedIntervals) if (!subscription.intervals.includes(rejected)) subscription.rejectedIntervals.delete(rejected);
        if (subscription.intervals.length === 0) return;
        if (subscription.serverState === "absent") {
          this.sendCommand("subscribe", [subscription]);
        } else if (subscription.serverState === "subscribed") {
          this.sendCommand("update", [subscription]);
        }
      },
      close: () => this.closeSubscription(subscription),
    };
    this.subscriptions.set(clientId, subscription);
    this.ensureSocket();
    if (this.isOpen()) {
      // A new instrument can join an already-open workspace socket. Deliver
      // the lifecycle after the caller has installed its logical subscriber.
      queueMicrotask(() => {
        if (!subscription.closed && this.isOpen()) subscription.options.onOpen?.(subscription.controller);
      });
      if (subscription.intervals.length > 0) this.sendCommand("subscribe", [subscription]);
    }
    return subscription.controller;
  };

  diagnostics(): Record<string, unknown> {
    return {
      mode: "batch",
      physicalStreams: this.socket === null ? 0 : 1,
      open: this.isOpen(),
      logicalSubscribers: this.subscriptions.size,
      logicalSubscriptions: [...this.subscriptions.values()].reduce(
        (total, item) => total + item.intervals.length,
        0,
      ),
      clientIds: [...this.subscriptions.keys()].sort(),
      serverStates: [...this.subscriptions.values()].reduce<Record<string, number>>((counts, item) => {
        counts[item.serverState] = (counts[item.serverState] || 0) + 1;
        return counts;
      }, {}),
      activeLogicalSubscriptions: [...this.subscriptions.values()].reduce(
        (total, item) => total + item.activeIntervals.length,
        0,
      ),
      counts: { ...this.counts },
    };
  }

  activePhysicalStreamCount(): number {
    return this.socket === null ? 0 : 1;
  }

  closeAll(): void {
    this.subscriptions.forEach((item) => {
      item.closed = true;
      this.clearRetry(item);
    });
    this.subscriptions.clear();
    const socket = this.socket;
    this.socket = null;
    try { socket?.close(); } catch { /* best effort */ }
  }

  private ensureSocket(): void {
    if (this.socket !== null) return;
    const socket = this.socketFactory(this.url || getBatchKlineStreamUrl());
    this.socket = socket;
    // Closing the last subscription retires this socket immediately, but its
    // browser events can arrive after a replacement has acquired subscribers.
    // Never let those events reset the replacement's acknowledgements/epochs.
    socket.onopen = () => {
      if (this.socket !== socket) return;
      this.counts.socketOpens += 1;
      const active = [...this.subscriptions.values()].filter((item) => (
        !item.closed && item.intervals.length > 0
      ));
      active.forEach((item) => {
        this.clearRetry(item);
        item.options.onOpen?.(item.controller);
      });
      // Open callbacks can reconcile intervals and already submit a subscription.
      if (this.socket === socket) {
        this.sendCommand("subscribe", active.filter(item => !item.closed && item.serverState === "absent"));
      }
    };
    socket.onmessage = (event) => {
      if (this.socket !== socket) return;
      this.handleMessage(event);
    };
    socket.onerror = (event) => {
      if (this.socket !== socket) return;
      this.subscriptions.forEach((item) => item.options.onError?.(event, item.controller));
    };
    socket.onclose = (event) => {
      if (this.socket !== socket) return;
      this.counts.socketCloses += 1;
      this.socket = null;
      this.subscriptions.forEach((item) => {
        item.serverState = "absent";
        item.activeIntervals = [];
        item.options.onClose?.(event, item.controller);
        this.scheduleRetry(item);
      });
    };
  }

  private isOpen(): boolean {
    const socket = this.socket;
    return socket !== null && socket.readyState === (socket.OPEN ?? SOCKET_OPEN);
  }

  private sendRaw(payload: string): boolean {
    if (!this.isOpen() || !this.socket) return false;
    this.socket.send(payload);
    return true;
  }

  private sendCommand(
    action: "subscribe" | "update" | "unsubscribe",
    subscriptions: LogicalBatchSubscription[],
  ): void {
    if (!this.isOpen() || subscriptions.length === 0) return;
    subscriptions = subscriptions.filter(item => action === "unsubscribe"
      || item.intervals.some(interval => !item.rejectedIntervals.has(interval)));
    if (!subscriptions.length) return;
    if (action === "subscribe") {
      subscriptions.forEach((item) => { item.serverState = "subscribing"; });
    }
    const sent = this.sendRaw(JSON.stringify({
      action,
      request_id: `kline-batch-${++this.requestSequence}`,
      items: subscriptions.map((item) => ({
        clientId: item.clientId,
        exchange: item.series.exchange,
        market_type: item.series.marketType,
        symbol: item.series.symbol,
        ...item.wireIdentity,
        // Closing drops the whole logical client. The server may still hold an
        // interval asked for before the latest change was acknowledged, so an
        // interval list here could leave that stream leased with no consumer.
        ...(action === "unsubscribe" ? {} : {
          intervals: item.intervals.filter(interval => !item.rejectedIntervals.has(interval)),
        }),
      })),
    }));
    if (!sent && action === "subscribe") {
      subscriptions.forEach((item) => { item.serverState = "absent"; });
    }
  }

  private closeSubscription(subscription: LogicalBatchSubscription): void {
    if (subscription.closed) return;
    this.sendCommand("unsubscribe", [subscription]);
    subscription.closed = true;
    this.clearRetry(subscription);
    this.subscriptions.delete(subscription.clientId);
    if (this.subscriptions.size === 0) {
      const socket = this.socket;
      this.socket = null;
      try { socket?.close(); } catch { /* best effort */ }
    }
  }

  private handleMessage(event: MessageEvent<string>): void {
    if (event.data === "pong") return;
    this.counts.messages += 1;
    let record: JsonRecord = {};
    try {
      const parsed: unknown = JSON.parse(event.data);
      if (!isJsonRecord(parsed)) throw new TypeError("batch K-line message must be an object");
      record = parsed;
      if (record.type === "connected") {
        this.subscriptions.forEach((item) => item.options.onControlMessage?.(
          { ...record, type: "connected" },
          item.controller,
        ));
        return;
      }
      if (record.type === "subscription_ack") {
        this.handleAcknowledgement(record);
        return;
      }
      const clientId = text(record.client_id);
      const subscription = this.subscriptions.get(clientId);
      if (!subscription || subscription.closed) return;
      if (Object.entries(subscription.wireIdentity)
        .some(([name, value]) => record[name] !== value)) return;
      const result = parseKlineStreamMessage(record);
      if (result.kind === "status") {
        subscription.options.onStreamStatus?.(result.message, subscription.controller);
      } else if (result.kind === "control") {
        subscription.options.onControlMessage?.(result.message, subscription.controller);
      } else if (result.kind === "backfill") {
        subscription.options.onBackfillCompleted?.(result.message, subscription.controller);
      } else if (result.kind === "kline") {
        this.counts.klines += 1;
        if (result.message.data.is_closed === true) {
          if (record.event_type === "bar.amended") this.counts.amended += 1;
          else this.counts.closed += 1;
        }
        subscription.options.onKline?.({
          interval: result.message.interval,
          tick: result.message.data,
          message: result.message,
        }, subscription.controller);
      }
    } catch (error) {
      this.counts.parseErrors += 1;
      const clientId = text(record?.client_id);
      const subscription = this.subscriptions.get(clientId);
      if (subscription) subscription.options.onParseError?.(error, event, subscription.controller);
      else this.subscriptions.forEach((item) => (
        item.options.onParseError?.(error, event, item.controller)
      ));
    }
  }

  private handleAcknowledgement(record: JsonRecord): void {
    const clientId = text(record.client_id);
    const subscription = this.subscriptions.get(clientId);
    if (!subscription || subscription.closed) return;
    const action = text(record.action);
    const active = stringList(record.active_intervals);
    const failures = (Array.isArray(record.failed) ? record.failed : [])
      .filter(isJsonRecord).map(failure => ({ ...failure,
        interval: canonicalizeIntervalValue(text(failure.interval)) || text(failure.interval),
      })).filter(failure => Boolean(failure.interval));
    for (const failure of failures) {
      if (isPermanentSubscriptionFailure(failure)) subscription.rejectedIntervals.add(failure.interval);
    }
    if (isPermanentSubscriptionFailure({ interval: "", code: text(record.code) })) {
      for (const interval of subscription.intervals) if (!active.includes(interval)) subscription.rejectedIntervals.add(interval);
    }
    for (const interval of active) subscription.rejectedIntervals.delete(interval);
    const type: KlineStreamControlMessage["type"] = (
      record.ok === false && record.status !== "partial"
    )
      ? "error"
      : action === "unsubscribe" ? "unsubscribed" : "subscribed";
    if (action === "subscribe") {
      subscription.serverState = type === "error" || active.length === 0
        ? "absent"
        : "subscribed";
      subscription.activeIntervals = active;
    } else if (action === "update" && type !== "error") {
      subscription.serverState = "subscribed";
      subscription.activeIntervals = active;
    } else if (action === "unsubscribe") {
      subscription.serverState = "absent";
      subscription.activeIntervals = [];
    }
    const message: KlineStreamControlMessage = {
      ...record,
      type,
      requested_intervals: [...subscription.intervals],
      intervals: active,
      active_intervals: active,
      failed: failures,
    };
    subscription.options.onControlMessage?.(message, subscription.controller);
    if (action === "subscribe" && failures.length === 0 && subscription.serverState === "subscribed"
      && JSON.stringify(subscription.activeIntervals) !== JSON.stringify(subscription.intervals)) {
      // Demand changed while subscribe was in flight. Reconcile immediately;
      // an actual server rejection below uses cooldown instead of an ACK loop.
      this.sendCommand("update", [subscription]);
    } else if (action !== "unsubscribe" && subscription.intervals.some(interval => !subscription.activeIntervals.includes(interval)
      && !subscription.rejectedIntervals.has(interval))) {
      this.scheduleRetry(subscription);
    } else {
      subscription.retryAttempt = 0;
      this.clearRetry(subscription);
    }
  }

  private clearRetry(subscription: LogicalBatchSubscription): void {
    if (subscription.retryTimer !== null) clearTimeout(subscription.retryTimer);
    subscription.retryTimer = null;
  }

  private scheduleRetry(subscription: LogicalBatchSubscription): void {
    if (subscription.closed || subscription.intervals.length === 0 || subscription.retryTimer !== null) return;
    const delayMs = Math.min(5_000, 250 * (2 ** Math.min(5, subscription.retryAttempt)));
    subscription.retryAttempt += 1;
    this.counts.retriesScheduled += 1;
    subscription.retryTimer = setTimeout(() => {
      subscription.retryTimer = null;
      if (subscription.closed || !subscription.intervals.some(interval => !subscription.activeIntervals.includes(interval)
        && !subscription.rejectedIntervals.has(interval))) return;
      if (!this.isOpen()) {
        this.ensureSocket();
        return;
      }
      this.counts.retriesSent += 1;
      this.sendCommand(subscription.serverState === "subscribed" ? "update" : "subscribe", [subscription]);
    }, delayMs);
  }
}
