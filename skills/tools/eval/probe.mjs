// Independent check of app state after a task, through the same control
// connection the harness opened (not through the model under test).
// Usage: node skills/tools/eval/probe.mjs <probe.js>   (RUN_NAME, SKILL_EVAL_DIR as for the harness)
// The probe body receives `c` (helpers below) and returns JSON-serializable data,
// printed in full. A probe that throws exits nonzero.
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const EVAL = path.resolve(process.env.SKILL_EVAL_DIR ?? path.join(REPO, 'output/skill-eval'));
const RUN = path.join(EVAL, 'runs', process.env.RUN_NAME ?? 'main');
const { ControlClient } = await import(pathToFileURL(path.join(REPO, 'packages/candlescope-control/client.mjs')).href);
const client = new ControlClient(path.join(RUN, 'profile/control/connection.json'));
await client.connect();
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const c = {
  client, delay, run: RUN,
  call: (method, params) => client.call(method, params),
  groups: async (windowId = 'main-window') => (await client.call('app.commands', { windowId })).groups,
  group: async (id, windowId = 'main-window') => (await c.groups(windowId)).find((g) => g.id === id || g.id.startsWith(id)),
  query: (groupId, command = 'inspect', args = {}, windowId = 'main-window') => client.call('app.query', { windowId, groupId, command, args }),
  exec: async (groupId, command, args = {}, windowId = 'main-window') => {
    const g = await c.group(groupId, windowId);
    if (!g) throw new Error('no group ' + groupId);
    const requestId = 'probe-' + crypto.randomUUID();
    let receipt = await client.call('app.execute', { windowId, groupId: g.id, command, args, requestId, expectedContext: g.contextToken });
    for (let i = 0; i < 120 && !receipt.final; i++) { await delay(500); receipt = await client.call('request.get', { requestId }); }
    return receipt;
  },
};
const body = await fs.readFile(process.argv[2], 'utf8');
const out = await new Function('c', `return (async () => { ${body} })();`)(c);
process.stdout.write(JSON.stringify(out, null, 1) + '\n');
