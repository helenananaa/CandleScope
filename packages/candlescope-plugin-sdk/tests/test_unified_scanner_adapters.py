"""Wire examples for CI. Only repository-owned SDK fixtures run here.

The separate Windows installed-package tests cover host isolation, binary
qualification, trust and cache behavior.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from candlescope_plugin_sdk.unified import Manifest
from candlescope_plugin_sdk.unified.platform import PROTOCOL

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT.parents[1] / "examples" / "unified-plugins" / "activity-scan"
DAY = 86_400_000


def node_command():
    node = shutil.which("node")
    if not node or int(subprocess.check_output(
        [node, "-p", "process.versions.node.split('.')[0]"], timeout=10
    )) < 24:
        pytest.skip("TypeScript adapter contract needs Node.js 24+")
    return [node, "--no-addons", "--no-global-search-paths", "source.mts"]


def frame(ident, method, params, generation=3):
    return {"jsonrpc": "2.0", "id": ident, "method": method, "generation": generation, "params": params}


def read(ident, asset, generation=3, **extra):
    return frame(ident, "invoke", {
        "contributionId": "scores",
        "input": {"operation": "series.read", "asset": asset, **extra},
        "requestContext": {"contributionId": "scores", "userAction": False,
                           "generation": generation, "traceId": f"trace-{ident}"},
    }, generation)


def entry(directory, typescript):
    directory.mkdir()
    manifest = json.loads((EXAMPLE / "manifest.json").read_bytes())
    if typescript:
        command = node_command()
        manifest["entries"][1].update(runtime="node-module", path="source.mts")
        shutil.copyfile(ROOT / "typescript" / "series.mts", directory / "candlescope.mts")
    else:
        command = [sys.executable, "-B", "source.py"]
    for filename in (command[-1], "activity.json", "releases.json"):
        shutil.copyfile(EXAMPLE / filename, directory / filename)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    validated = Manifest.from_wire(manifest)
    activate = {
        "protocol": PROTOCOL, "storage": str(directory / "private"), "capabilities": [],
        "identity": {
            "pluginId": validated.id, "version": validated.version, "entryId": "source",
            "packageSha256": "sha256:" + "a" * 64, "instanceId": "b" * 32, "generation": 3,
        },
    }
    return command, activate


def exchange(directory, command, messages):
    data = "".join(json.dumps(m) + "\n" for m in messages)
    result = subprocess.run(command, cwd=directory, capture_output=True, text=True, encoding="utf8",
                            input=data, timeout=15, env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    assert result.returncode == 0, result.stderr
    replies = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(replies) == len(messages)
    index = {reply["id"]: reply for reply in replies}
    for message in messages:
        reply = index[message["id"]]
        assert reply["jsonrpc"] == "2.0" and reply["generation"] == message["generation"]
        assert ("result" in reply) != ("error" in reply)
    return index


@pytest.mark.parametrize("language", ["python", "typescript"])
def test_repository_examples_serve_the_same_unified_frames(tmp_path, language):
    directory = tmp_path / language
    command, activate = entry(directory, language == "typescript")
    inputs = json.loads((EXAMPLE / "activity.json").read_bytes())
    messages = [
        frame(1, "activate", {**activate, "protocol": "obsolete"}),
        frame(2, "activate", activate),
        frame(3, "activate", activate),
        read(4, "BTC", generation=2),
        *[read(10 + n, asset) for n, asset in enumerate(inputs)],
        frame(20, "deactivate", {"reason": "done"}),
        frame(21, "shutdown", {}, generation=0),
    ]
    results = exchange(directory, command, messages)
    assert all("error" in results[i] for i in (1, 3, 4))
    assert results[2]["result"] == {"protocol": PROTOCOL, "identity": activate["identity"]}
    for n, expected in enumerate(inputs.values()):
        batch = results[10 + n]["result"]["observations"]
        assert [row["values"]["score"] for row in batch] == expected
        start = batch[0]["eventTimeMs"]
        assert start % DAY == 0
        for i, row in enumerate(batch):
            assert row["eventTimeMs"] == row["availableAtMs"] == start + i * DAY
            assert row["revision"] == 1
    assert results[20]["result"]["ok"] and results[21]["result"]["ok"]


def test_typescript_rejects_unbound_assets_and_stops_pending_calls(tmp_path):
    directory = tmp_path / "adapter"
    command, activate = entry(directory, True)
    (directory / "source.mts").write_text("""
import { serveSeries } from './candlescope.mts';
await serveSeries('source', (_source, _asset, signal) =>
  new Promise(resolve => signal.addEventListener('abort', () => resolve([]), { once: true })));
""", encoding="utf8")
    results = exchange(directory, command, [
        frame(1, "activate", {**activate, "capabilities": ["network.connect/1"]}),
        frame(2, "activate", activate),
        read(3, "unbound"),
        read(4, "BTC", credentials=["secret"]),
        *[read(i, "ETH") for i in range(5, 10)],
        frame(10, "cancel", {"requestId": 6}),
        frame(11, "cancel", {"requestId": 6}),
        read(12, "BTC"),
        frame(20, "deactivate", {"reason": "done"}),
        frame(21, "shutdown", {}, generation=0),
    ])
    assert all("error" in results[i] for i in (1, 3, 4))
    assert results[9]["result"] == {"error": "BUSY"}
    assert results[10]["result"]["cancelled"] and not results[11]["result"]["cancelled"]
    assert all(results[i]["error"]["data"]["code"] == "REQUEST_CANCELLED" for i in (5, 6, 7, 8, 12))
    assert results[20]["result"]["ok"] and results[21]["result"]["ok"]
