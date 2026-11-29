// Snapshot of what most tasks change in main-window: every chart cell (with its
// latest raw bars and their times, for price and drawing checks), drawings,
// watchlists, alerts and settings. BARS sets how many bars per chart (default 60).
const limit = Number(process.env.BARS ?? 60);
const groups = await c.groups();
const ids = groups.map((g) => g.id);
const pick = (prefix) => ids.filter((id) => id === prefix || id.startsWith(prefix + ':'));
const read = async (id, command = 'inspect', args = {}) => {
  try { return await c.query(id, command, args); } catch (error) { return { error: String(error.message ?? error) }; }
};
const out = { groups: ids };
for (const id of pick('chart')) out[id] = { inspect: await read(id), bars: await read(id, 'bars', { limit }) };
for (const id of [...pick('drawings'), ...pick('watchlist'), ...pick('alerts'), ...pick('settings')]) out[id] = await read(id);
return out;
