// Screenshot every window that holds one of the PROBE_GROUPS prefixes (e.g. host-strategy), so a
// grader can see what the app showed, independently of the model's own captures. Files go to
// <run folder>/captures/. A capture shows open dialogs too, and Settings → AI MCP can show the
// connection token, so this refuses while a window's Settings dialog is open (its
// `settings-panel:<id>` group is registered only then).
const prefixes = (process.env.PROBE_GROUPS ?? '').split(',').map((s) => s.trim()).filter(Boolean);
if (!prefixes.length) throw new Error('set PROBE_GROUPS, e.g. PROBE_GROUPS=host-strategy');
const fs = await import('node:fs/promises');
const path = await import('node:path');
const dir = path.join(c.run, 'captures');
await fs.mkdir(dir, { recursive: true });
const { windows } = await c.call('app.capabilities');
const saved = [];
for (const { windowId, ready } of windows) {
  if (!ready) continue;
  const groups = await c.groups(windowId);
  if (!groups.some((g) => prefixes.some((p) => g.id === p || g.id.startsWith(p + ':')))) continue;
  if (groups.some((g) => g.id.startsWith('settings-panel:'))) {
    throw new Error(`Settings is open in ${windowId}; close it before capturing (it can show the connection token)`);
  }
  const shot = await c.call('chart.capture', { windowId, maxSide: 1600 });
  // Settings may have opened between the check and the capture: keep the image only if it is still closed.
  if ((await c.groups(windowId)).some((g) => g.id.startsWith('settings-panel:'))) {
    throw new Error(`Settings opened in ${windowId} during the capture; image discarded`);
  }
  const file = path.join(dir, `${windowId}-${Date.now()}.png`);
  await fs.writeFile(file, Buffer.from(shot.data, 'base64'));
  saved.push(path.relative(c.run, file));
}
if (!saved.length) throw new Error(`no ready window holds ${prefixes.join(', ')}`);
return { saved };
