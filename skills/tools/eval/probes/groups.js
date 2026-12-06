// Inspect groups in every window, for tasks whose state lives outside main-window
// (local data, strategy research, replay). PROBE_GROUPS is a comma list of
// group-id prefixes, e.g. PROBE_GROUPS=data-library,replay.
const prefixes = (process.env.PROBE_GROUPS ?? '').split(',').map((s) => s.trim()).filter(Boolean);
if (!prefixes.length) throw new Error('set PROBE_GROUPS, e.g. PROBE_GROUPS=data-library');
const { windows } = await c.call('app.capabilities');
const out = {};
for (const { windowId, ready } of windows) {
  if (!ready) { out[windowId] = { ready }; continue; }
  const groups = await c.groups(windowId);
  const matched = groups.filter((g) => prefixes.some((p) => g.id === p || g.id.startsWith(p + ':')));
  out[windowId] = { groups: groups.map((g) => g.id) };
  for (const g of matched) {
    try { out[windowId][g.id] = await c.query(g.id, 'inspect', {}, windowId); }
    catch (error) { out[windowId][g.id] = { error: String(error.message ?? error) }; }
  }
}
return out;
