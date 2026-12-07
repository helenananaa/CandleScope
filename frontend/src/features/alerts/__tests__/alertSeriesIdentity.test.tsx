import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import AlertsPanel from "../../../components/alerts/AlertsPanel.js";
import { t } from "../../../i18n/index.js";
import { parseAlertNotificationMessage, parseAlertRule, parseAlertRules } from "../alertTypes.js";
import { alertRuleProduct, alertTargetForSave, alertTargetLabel, buildAlertPayloadFromDraft, createDefaultAlertDraft } from "../alertRuleModel.js";

// Gate's BTC-settled perpetual: its 5m candles exist only as contract counts.
const GATE_INVERSE = { volumeSemantics: "contract_count" } as const;
const GATE_INVERSE_WIRE = {
  provider_id: "gate", venue: "gate", asset_class: "crypto", series_variant: "native",
  price_adjustment: "raw", session_variant: "continuous", volume_semantics: "contract_count",
};
const gateProduct = { symbol: "BTC_USD", marketType: "swap.inverse", exchange: "gate" };

function storedRule(target: Record<string, unknown>, id = "alert-1") {
  return {
    schemaVersion: 1, id, name: "Gate", description: "", enabled: true, target,
    triggerOn: "bar_close", expression: { left: "close", comparator: ">", right: { type: "number", value: 1 } },
    actions: [{ type: "in_app", enabled: true, config: {} }], cooldownMs: 0, expiresAt: null, maxTriggers: 1,
    afterTrigger: "auto_disable", tags: [], triggerCount: 0, lastTriggeredAt: null, createdAt: 1, updatedAt: 1,
  };
}

test("an alert on a product sends that product's series; the exchange's own series sends none", () => {
  const draft = createDefaultAlertDraft({ symbol: "BTC_USD", interval: "5m" });

  const gate = buildAlertPayloadFromDraft({ draft, product: { ...gateProduct, ...GATE_INVERSE }, interval: "5m" });
  const own = buildAlertPayloadFromDraft({ draft, product: gateProduct, interval: "1h" });

  assert.deepEqual(gate.target, { ...gateProduct, interval: "5m", identity: GATE_INVERSE_WIRE });
  assert.deepEqual(own.target, { ...gateProduct, interval: "1h" });
});

test("the chart's series goes only with the chart's own symbol", () => {
  const draft = createDefaultAlertDraft({ symbol: "BTC_USD", interval: "5m" });

  const fallback = buildAlertPayloadFromDraft({ draft, fallbackSymbol: "BTC_USD", fallbackMarketType: "swap.inverse",
    fallbackExchange: "gate", fallbackSeriesIdentity: GATE_INVERSE, interval: "5m" });
  const otherProduct = buildAlertPayloadFromDraft({ draft, product: { symbol: "BTCUSDT", marketType: "spot", exchange: "binance" },
    fallbackExchange: "gate", fallbackSeriesIdentity: GATE_INVERSE, interval: "5m" });

  assert.deepEqual(fallback.target.identity, GATE_INVERSE_WIRE);
  assert.equal("identity" in otherProduct.target, false);
});

test("a stored target keeps its series; an older rule has none", () => {
  const rule = parseAlertRule(storedRule({ ...gateProduct, interval: "5m", identity: GATE_INVERSE_WIRE }));
  assert.deepEqual(rule.target.identity, GATE_INVERSE_WIRE);
  assert.equal(alertTargetLabel(rule.target), `BTC_USD · ${t("account.contracts")}`);

  const legacy = parseAlertRule(storedRule({ ...gateProduct, interval: "1h" }));
  assert.equal("identity" in legacy.target, false);
  assert.equal(alertTargetLabel(legacy.target), "BTC_USD");
});

test("a series the client cannot read keeps the other rules listed and is never saved as the default", () => {
  const raw = { volume: "contracts" };
  const [bad, good] = parseAlertRules([
    storedRule({ ...gateProduct, interval: "5m", identity: raw }, "alert-bad"),
    storedRule({ ...gateProduct, interval: "5m", identity: GATE_INVERSE_WIRE }, "alert-good"),
  ]);

  assert.deepEqual(bad?.target.unreadableIdentity, raw);
  assert.equal(bad?.target.identity, undefined);
  assert.equal(alertTargetLabel(bad?.target ?? {}), "BTC_USD · ?");
  assert.deepEqual(good?.target.identity, GATE_INVERSE_WIRE);
  // Saved again (duplicate, edit), it goes back as received for the server to refuse.
  assert.deepEqual(alertTargetForSave(bad?.target ?? { ...gateProduct, interval: "5m" }),
    { ...gateProduct, interval: "5m", identity: raw });
});

test("editing a rule whose series the client cannot read keeps that series until another product is picked", () => {
  const raw = { volume: "contracts" };
  const [bad, good, legacy] = parseAlertRules([
    storedRule({ ...gateProduct, interval: "5m", identity: raw }, "alert-bad"),
    storedRule({ ...gateProduct, interval: "5m", identity: GATE_INVERSE_WIRE }, "alert-good"),
    storedRule({ ...gateProduct, interval: "1h" }, "alert-legacy"),
  ]);
  assert.ok(bad && good && legacy);
  const unreadable = alertRuleProduct(bad);
  const contracts = alertRuleProduct(good);
  const own = alertRuleProduct(legacy);

  // The unreadable rule is its own product: neither the contract-count series nor the exchange's own.
  assert.equal(contracts?.key, "gate:swap.inverse:BTC_USD|gate:gate:crypto:native:raw:continuous:contract_count");
  assert.equal(own?.key, "gate:swap.inverse:BTC_USD");
  assert.equal(unreadable?.key, "gate:swap.inverse:BTC_USD|unreadable:alert-bad");

  // Saving it (a rename, say) sends the series back as received, for the server to refuse.
  const draft = createDefaultAlertDraft({ symbol: "BTC_USD", interval: "5m" });
  const saved = buildAlertPayloadFromDraft({ draft, product: unreadable, fallbackExchange: "binance",
    fallbackSeriesIdentity: GATE_INVERSE, interval: "5m" });
  assert.deepEqual(saved.target, { ...gateProduct, interval: "5m", identity: raw });
  // Picking another product is the explicit replacement.
  assert.deepEqual(buildAlertPayloadFromDraft({ draft, product: own, interval: "5m" }).target, { ...gateProduct, interval: "5m" });
});

test("a notification names the series it fired on", () => {
  const notification = parseAlertNotificationMessage({
    schemaVersion: 1, dispatchId: "d-1", eventId: "e-1", ruleId: "alert-1", action: { type: "in_app", config: {} },
    target: { ...gateProduct, interval: "5m", identity: GATE_INVERSE_WIRE }, message: "", values: {}, createdAt: 1,
  });
  assert.equal(alertTargetLabel(notification.target), `BTC_USD · ${t("account.contracts")}`);
});

test("the alert drawer offers the chart's series and the watchlist's saved series as their own products", () => {
  const html = renderToStaticMarkup(<AlertsPanel isOpen onClose={() => undefined}
    currentSymbol="BTC_USD" currentMarketType="swap.inverse" currentExchange="gate" currentInterval="5m"
    currentSeriesIdentity={GATE_INVERSE}
    watchlists={[{ id: "main", name: "Main", color: "#3b82f6", symbols: ["gate:swap.inverse:BTC_USD"] }]}
    watchlistSeriesIdentities={{}} />);

  const contracts = t("account.contracts");
  // The chart is on the contract-count series; the watchlist entry predates identities.
  const options = [...html.matchAll(/<option value="([^"]*)"[^>]*>([^<]*)</g)].filter(([, value]) => value?.startsWith("gate:"));
  assert.deepEqual(options.map(([, value]) => value), [
    "gate:swap.inverse:BTC_USD|gate:gate:crypto:native:raw:continuous:contract_count",
    "gate:swap.inverse:BTC_USD",
  ]);
  assert.ok(options[0]?.[2]?.includes(contracts));
  assert.ok(!options[1]?.[2]?.includes(contracts));
});
