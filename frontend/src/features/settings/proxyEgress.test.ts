import assert from "node:assert/strict";
import test from "node:test";
import { assignEgressGroups, newProxyRoute } from "./proxyEgress.js";
import { mergeSubscriptionRoutes } from "./proxySettingsRuntime.js";

function route(id: string, group = "exit_" + id) {
  return { ...newProxyRoute(), id, url: "http://" + id + ".invalid:8080", egress_group: group };
}

test("manual additions have distinct valid fallback groups", () => {
  const a = newProxyRoute(), b = newProxyRoute();
  assert.notEqual(a.egress_group, b.egress_group);
  assert.match(a.egress_group, /^exit_[a-f0-9]{12}$/);
});

test("equal exits reuse an existing group or the first new group, unmatched routes stay independent", () => {
  const routes = [route("old", "custom"), route("a"), route("b"), route("c"), route("d"), route("e")];
  const probe = { routes, targets: ["a", "b", "c", "d", "e"] };
  const result = assignEgressGroups(routes, probe, [["old", "a"], ["b", "c"], ["d"]], new Set());
  assert.deepEqual(result.routes.map(r => r.egress_group), ["custom", "custom", "exit_b", "exit_b", "exit_d", "exit_e"]);
  assert.deepEqual(result.failed, ["e"]);
});

test("late probes respect manual edits, removals, changed addresses and disabled routes", () => {
  const routes = ["a", "b", "c", "d", "e"].map(id => route(id));
  const probe = { routes, targets: routes.map(r => r.id) };
  const current = [route("a", "custom"), { ...route("b"), name: "Keep" }, { ...route("c"), url: "http://new.invalid:80" },
    { ...route("d"), enabled: false }];
  const result = assignEgressGroups(current, probe, [probe.targets], new Set(["a"]));
  assert.deepEqual(result.routes, [current[0], { ...current[1], egress_group: "custom" }, current[2], current[3]]);
  assert.deepEqual(result.failed, []);
});

test("conflicting manual groups stay intact and flag the new route", () => {
  const routes = [route("x", "first"), route("y", "second"), route("z")];
  const result = assignEgressGroups(routes, { routes, targets: ["z"] }, [["x", "y", "z"]], new Set());
  assert.deepEqual(result.routes, routes);
  assert.deepEqual(result.failed, ["z"]);
});

test("refresh keeps the user's group including a previously shared group", () => {
  const old = { ...route("sub_a1", "shared"), url: "mihomo://before" };
  const next = { ...route("sub_a1"), url: "mihomo://after" };
  assert.deepEqual(mergeSubscriptionRoutes([old], [next], "a"), [{ ...old, url: next.url }]);
});
