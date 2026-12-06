import { tradingApi } from "./tradingApi.js";
import { tradingErrorMessage } from "./tradingErrors.js";
import type { AccountSummary, JournalEntry, Trade } from "./tradingTypes.js";

type ReadApi = Pick<typeof tradingApi, "summary" | "trades" | "journal"> & Partial<Pick<typeof tradingApi, "stateStream">>;
export interface TradingAccountDataState {
  accountId: string;
  summary: AccountSummary | null;
  trades: Trade[];
  /** Read on demand while a journal consumer is retained (retainJournal). */
  entries: JournalEntry[];
  /** True once `entries` hold a completed journal read. */
  journalLoaded: boolean;
  /** Opaque; changes whenever the journal may read differently. Null without a live stream. */
  journalRevision: string | null;
  loading: boolean;
  error: string | null;
}

/** A failed journal read is retried this long after, unless the journal changes first. */
const JOURNAL_RETRY_MS = 10_000;

export function emptyTradingAccountData(accountId: string): TradingAccountDataState {
  return { accountId, summary: null, trades: [], entries: [], journalLoaded: false, journalRevision: null, loading: false, error: null };
}
const empty = emptyTradingAccountData;

/**
 * One read owner for each account, shared by the panel and pinned chart views.
 * The live stream carries financial state and a journal revision; the journal
 * itself is read over HTTP for journal consumers, again when the revision moves.
 */
export class TradingAccountData {
  private state: TradingAccountDataState;
  private readonly listeners = new Set<() => void>();
  private consumers = 0;
  private generation = 0;
  private controller: AbortController | null = null;
  private pending: Promise<void> | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private finishFirst: (() => void) | null = null;
  /** Account read/stream error, and the separate journal read error. */
  private readError: string | null = null;
  private journalError: string | null = null;
  private journalConsumers = 0;
  private journalGeneration = 0;
  /** Revision the latest stream view reported, and the one the last journal read started at. */
  private journalWanted: string | null = null;
  private journalRead: string | null = null;
  private journalController: AbortController | null = null;
  private journalTimer: ReturnType<typeof setTimeout> | null = null;

  constructor(readonly accountId: string, private readonly api: ReadApi) {
    this.state = empty(accountId);
  }

  getSnapshot = (): TradingAccountDataState => this.state;
  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  retain(): () => void {
    this.consumers++;
    if (this.consumers === 1) void this.refresh();
    let released = false;
    return () => {
      if (released) return;
      released = true;
      if (--this.consumers !== 0) return;
      this.generation++;
      this.finishFirst?.();
      this.controller?.abort();
      this.controller = null;
      this.pending = null;
      if (this.timer !== null) clearTimeout(this.timer);
      this.timer = null;
      this.resetJournal();
      this.journalWanted = null;
      this.readError = null;
      // Retain the small observer identity, not unbounded inactive trade data.
      this.publish(empty(this.accountId));
    };
  }

  /** Retains the account and also keeps its journal entries loaded and current. */
  retainJournal(): () => void {
    const release = this.retain();
    this.journalConsumers++;
    if (this.journalConsumers === 1) {
      if (this.api.stateStream) this.syncJournal();
      else if (this.consumers > 1) void this.refresh();
    }
    let released = false;
    return () => {
      if (released) return;
      released = true;
      if (--this.journalConsumers === 0) {
        this.resetJournal();
        this.publish({ ...this.state, entries: [], journalLoaded: false, error: this.errorText() });
      }
      release();
    };
  }

  clearError(): void {
    this.readError = null;
    this.journalError = null;
    this.publish({ ...this.state, error: null });
  }

  /** A completed write must be followed by a read started after that write. */
  async refreshAfterPending(): Promise<void> {
    const generation = this.generation;
    if (this.pending !== null) {
      await this.pending;
      if (this.consumers === 0) return;
      if (generation !== this.generation) {
        await this.pending;
        return;
      }
    }
    await this.refresh();
  }

  refresh(): Promise<void> {
    if (this.api.stateStream) return this.refreshStream();
    if (this.pending !== null) return this.pending;
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = null;
    const generation = ++this.generation;
    const controller = new AbortController();
    this.controller = controller;
    this.readError = null;
    this.publish({ ...this.state, loading: true, error: this.errorText() });
    // Defer API calls so a synchronously throwing transport is also contained.
    const pending = Promise.resolve().then(async () => {
      if (controller.signal.aborted) return;
      try {
        const current = () => generation === this.generation && !controller.signal.aborted;
        // A journal outage must not block current positions/fills in the panel.
        // Both read groups still share this owner's cancellation and poll cycle.
        const readTrading = async () => {
          const [summary, trades] = await Promise.all([
            this.api.summary(this.accountId, controller.signal),
            this.api.trades(this.accountId, controller.signal),
          ]);
          if (!current()) return;
          if (summary.account.id !== this.accountId
            || summary.positions.some(position => position.accountId !== this.accountId)
            || summary.workingOrders.some(order => order.accountId !== this.accountId)
            || trades.trades.some(trade => trade.accountId !== this.accountId)) {
            throw new Error("Trading account response does not match its read owner");
          }
          this.publish({ ...this.state, summary, trades: trades.trades });
        };
        const readJournal = async () => {
          // Only journal consumers pay for the journal read.
          if (this.journalConsumers === 0) return;
          const journal = await this.api.journal(this.accountId, controller.signal);
          if (!current() || this.journalConsumers === 0) return;
          this.checkJournalOwner(journal.entries);
          this.publish({ ...this.state, entries: journal.entries, journalLoaded: true });
        };
        const results = await Promise.allSettled([readTrading(), readJournal()]);
        if (generation !== this.generation || controller.signal.aborted) return;
        const failures = results.filter(result => result.status === "rejected")
          .map(result => tradingErrorMessage(result.reason));
        this.readError = [...new Set(failures)].join("; ") || null;
        this.publish({ ...this.state, loading: false, error: this.errorText() });
      } catch (error) {
        if (generation !== this.generation || controller.signal.aborted) return;
        this.readError = tradingErrorMessage(error);
        this.publish({ ...this.state, loading: false, error: this.errorText() });
      } finally {
        if (generation === this.generation) {
          this.pending = null;
          this.controller = null;
          this.schedulePoll();
        }
      }
    });
    this.pending = pending;
    return pending;
  }

  private refreshStream(): Promise<void> {
    if (this.consumers === 0) return Promise.resolve();
    this.finishFirst?.();
    this.controller?.abort();
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = null;
    const generation = ++this.generation;
    const controller = new AbortController(); this.controller = controller;
    const current = () => generation === this.generation && !controller.signal.aborted;
    this.readError = null;
    this.publish({ ...this.state, loading: true, error: this.errorText() });
    let resolve!: () => void;
    const first = new Promise<void>(done => { resolve = done; });
    const finish = () => {
      resolve();
      if (this.finishFirst === finish) this.finishFirst = null;
      if (this.pending === first) this.pending = null;
    };
    this.pending = first; this.finishFirst = finish;
    void Promise.resolve().then(() => this.api.stateStream!(this.accountId, controller.signal, value => {
      if (!current()) return;
      // journalError here: trades arrived without their journal links.
      this.readError = value.journalError ?? null;
      this.journalWanted = value.journalRevision;
      this.publish({ ...this.state, summary: value.summary, trades: value.trades,
        journalRevision: value.journalRevision, loading: false, error: this.errorText() });
      this.syncJournal();
      // Manual accounts do not own practice market leases. Preserve their
      // existing quote revalidation until they have a live valuation source.
      if (value.summary.account.kind === "manual" && this.timer === null) {
        this.timer = setTimeout(() => { this.timer = null; void this.refresh(); }, 15_000);
      }
      finish();
    })).catch((error: unknown) => {
      if (!current()) return;
      this.readError = tradingErrorMessage(error);
      this.publish({ ...this.state, loading: false, error: this.errorText() });
    }).finally(() => {
      finish();
      if (generation === this.generation) {
        this.controller = null;
        this.schedulePoll();
      }
    });
    return first;
  }

  /** Reads the journal when a consumer wants it and the stream reported a newer revision. */
  private syncJournal(): void {
    if (this.journalConsumers === 0 || this.consumers === 0 || this.journalController !== null) return;
    const revision = this.journalWanted;
    if (revision === null || revision === this.journalRead) return;
    if (this.journalTimer !== null) clearTimeout(this.journalTimer);
    this.journalTimer = null;
    const generation = this.journalGeneration;
    const controller = new AbortController();
    this.journalController = controller;
    const current = () => generation === this.journalGeneration && !controller.signal.aborted;
    // Defer the call so a synchronously throwing transport is also contained.
    void Promise.resolve().then(() => this.api.journal(this.accountId, controller.signal)).then(journal => {
      if (!current()) return;
      this.checkJournalOwner(journal.entries);
      this.journalError = null;
      this.publish({ ...this.state, entries: journal.entries, journalLoaded: true, error: this.errorText() });
    }).catch((error: unknown) => {
      if (!current()) return;
      // Earlier entries stay visible beside the error, as before the split.
      this.journalError = tradingErrorMessage(error);
      this.publish({ ...this.state, error: this.errorText() });
      this.journalTimer = setTimeout(() => {
        this.journalTimer = null;
        this.journalRead = null;
        this.syncJournal();
      }, JOURNAL_RETRY_MS);
    }).finally(() => {
      if (!current()) return;
      // The read started after this revision was committed, so it covers it.
      this.journalRead = revision;
      this.journalController = null;
      this.syncJournal();
    });
  }

  private resetJournal(): void {
    this.journalGeneration++;
    this.journalController?.abort();
    this.journalController = null;
    if (this.journalTimer !== null) clearTimeout(this.journalTimer);
    this.journalTimer = null;
    this.journalRead = null;
    this.journalError = null;
  }

  private checkJournalOwner(entries: readonly JournalEntry[]): void {
    if (entries.some(entry => entry.accountId !== this.accountId)) {
      throw new Error("Trading journal response does not match its read owner");
    }
  }

  private errorText(): string | null {
    const errors = [this.readError, this.journalError].filter((error): error is string => !!error);
    return [...new Set(errors)].join("; ") || null;
  }

  private publish(state: TradingAccountDataState): void {
    this.state = state;
    for (const listener of this.listeners) {
      try { listener(); } catch { console.error("Trading account observer failed"); }
    }
  }

  private schedulePoll(): void {
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = null;
    if (this.consumers === 0) return;
    if (this.api.stateStream) {
      this.timer = setTimeout(() => { this.timer = null; void this.refresh(); }, 2_000);
      return;
    }
    const summary = this.state.summary;
    const active = summary?.account.kind === "practice"
      && (summary.positions.length > 0 || summary.workingOrders.length > 0);
    this.timer = setTimeout(() => { this.timer = null; void this.refresh(); }, active ? 2_000 : 15_000);
  }
}

export class TradingAccountDataPool {
  private readonly accounts = new Map<string, TradingAccountData>();
  constructor(private readonly api: ReadApi = tradingApi) {}
  account(accountId: string): TradingAccountData {
    let data = this.accounts.get(accountId);
    if (!data) {
      data = new TradingAccountData(accountId, this.api);
      this.accounts.set(accountId, data);
    }
    return data;
  }
}

export const tradingAccountDataPool = new TradingAccountDataPool();
