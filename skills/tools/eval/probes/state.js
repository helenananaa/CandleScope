// Snapshot of what most tasks change: every chart cell, drawings, watchlists, alerts and settings.
const groups = await c.groups();
const ids = groups.map((g) => g.id);
const pick = (prefix) => ids.filter((id) => id === prefix || id.startsWith(prefix + ':'));
const read = async (id) => { try { return await c.query(id); } catch (error) { return { error: String(error.message ?? error) }; } };
const out = { groups: ids };
for (const id of [...pick('chart'), ...pick('drawings'), ...pick('watchlist'), ...pick('alerts'), ...pick('settings')]) out[id] = await read(id);
return out;
