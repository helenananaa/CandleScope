from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.plugin_lab import Session, _environment, source_stamp
from scripts.plugin_lab_scenario import DataClock, LabError, check, scenario, wire
from scripts.plugin_lab_worker import Fixtures

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples" / "unified-plugins"
CASES = ROOT / "examples" / "plugin-lab"


def test_scenario_validation_bounded_clock_and_strict_assertions():
    doc = scenario((CASES / "pages.json").read_bytes())
    clock = DataClock(doc["nowMs"])
    clock.advance(1500)
    assert clock.now_ms() == doc["nowMs"] + 1500
    assert clock.seconds() == doc["nowMs"] / 1000 + 1.5
    assert check({"expect": {"/items/#": 1, "/items/0/a~1b": None}}, {"items": [{"a/b": None}]})
    assert check({"error": "RATE_LIMITED"}, None, "RATE_LIMITED") == {"expectedError": "RATE_LIMITED"}
    with pytest.raises(LabError, match="UNEXPECTED_VALUE"):
        check({"expect": {"/close": 0}}, {"close": False})
    for change in [
        {"nowMs": True}, {"steps": []}, {"steps": doc["steps"] * 40}, {"apiKey": "real"},
        {"steps": [{"op": "read", "id": "x", "input": {"mode": "backtest"}}]},
        {"steps": [{"op": "advance", "ms": -1}]},
        {"http": [{"url": "http://localhost", "status": 200, "body": {}}]},
        {"http": [{"url": "https://user:pass@example.com", "status": 200, "body": {}}]},
        {"mockCredentials": {"secret": "x"}},
    ]:
        with pytest.raises(LabError, match="INVALID_SCENARIO"):
            scenario(wire({**doc, **change}))
    with pytest.raises(LabError):
        scenario(b'{"schema":1,"schema":2}')


def test_save_rejects_drift_preserves_last_good_and_rotates_on_success(tmp_path):
    source, fixture = tmp_path / "src", tmp_path / "steps.json"
    shutil.copytree(EXAMPLES / "range-channel", source)
    shutil.copyfile(CASES / "channel.json", fixture)
    attempts = []

    def execute(path, digest, doc):
        attempts.append((path, digest, doc))
        assert path.is_file()
        return {"status": "failed" if len(attempts) == 2 else "passed"}

    session = Session(tmp_path, source, fixture, execute=execute)
    try:
        assert session.apply(replay=True)["error"] == "NO_PASSING_VERSION"
        initial = session.apply()
        assert initial["status"] == "passed" and initial["generation"] == 1
        code = source / "channel.py"
        code.write_bytes(code.read_bytes() + b"\n# save\n")
        failed = session.apply()
        assert failed["status"] == "failed" and failed["generation"] == 1
        assert failed["lastPassing"] == initial["content"] != failed["content"]
        assert attempts[0][0].is_file() and not attempts[1][0].exists()
        manifest = source / "manifest.json"
        original = manifest.read_bytes()
        manifest.write_bytes(b"{")
        assert session.apply()["status"] == "failed"
        manifest.write_bytes(original.replace(b"512", b"384"))
        assert session.apply()["error"] == "REVIEW_REQUIRED"
        fixture.write_bytes(b"not json")
        assert session.apply()["error"] == "INVALID_SCENARIO"
        assert session.apply(replay=True)["content"] == initial["content"]
        assert len(attempts) == 3 and attempts[0] == attempts[-1]
        manifest.write_bytes(original)
        shutil.copyfile(CASES / "channel.json", fixture)
        updated = session.apply()
        assert updated["generation"] == 2 and updated["content"] == failed["content"]
        assert not attempts[0][0].exists()
    finally:
        session.close()
    assert all(not p.exists() for p, _, _ in attempts)


def test_no_profile_or_transport_fallback(tmp_path, monkeypatch):
    for name in ("DATA_DIR", "NODE_OPTIONS", "SOME_API_KEY", "PYTHONPATH", "HTTP_PROXY", "CANDLESCOPE_PLUGIN_DEVELOPMENT"):
        monkeypatch.setenv(name, "production")
    env = _environment(tmp_path)
    assert "production" not in env.values() and "PYTHONPATH" not in env
    assert Path(env["CANDLE_DATA_DIR"]).is_relative_to(tmp_path)
    fixtures = Fixtures([])
    with pytest.raises(ConnectionError):
        fixtures.request(object(), max_response_bytes=100)
    assert fixtures.miss == "HTTP_MOCK_MISS"
    with pytest.raises(LabError):
        source_stamp(EXAMPLES / "range-channel", EXAMPLES / "range-channel" / "manifest.json")


@pytest.mark.skipif(os.environ.get("CANDLESCOPE_TEST_PLUGIN_LAB") != "1", reason="opt-in real restricted workers")
@pytest.mark.parametrize(("case", "source"), [
    ("channel", "range-channel"), ("pages", "paged-activity"), ("http", "social-data"),
    ("denied", "social-data"), ("feed", "live-feed"),
])
def test_lab_cli_real_host(case, source, tmp_path):
    output = subprocess.run([
        sys.executable, str(ROOT / "backend/scripts/unified_plugin.py"), "lab", str(EXAMPLES / source),
        "--scenario", str(CASES / (case + ".json")),
    ], capture_output=True, cwd=tmp_path, timeout=280, check=False)
    assert output.returncode == 0, output.stdout[-1500:]
    result = json.loads(output.stdout)
    assert result["status"] == "passed" and result["generation"] == 1 and result["trace"]
    assert b"SYNTHETIC_LAB_PLACEHOLDER" not in output.stdout and b"https://" not in output.stdout

@pytest.mark.skipif(os.environ.get("CANDLESCOPE_TEST_PLUGIN_LAB") != "1", reason="opt-in isolated watcher")
@pytest.mark.anyio
async def test_watch_saves_preserve_immutable_pass_then_reload(tmp_path):
    import asyncio

    source = tmp_path / "channel"
    shutil.copytree(EXAMPLES / "range-channel", source)
    code = source / "channel.py"
    original = code.read_bytes()
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(ROOT / "backend/scripts/unified_plugin.py"), "lab", str(source),
        "--scenario", str(CASES / "channel.json"), "--watch", cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )

    async def receipt():
        line = await asyncio.wait_for(process.stdout.readline(), 275)
        assert line and b"LAB_LITERAL" not in line
        return json.loads(line)

    try:
        first = await receipt()
        assert first["generation"] == 1 and first["status"] == "passed"
        code.write_bytes(b"LAB_LITERAL = (\n")
        failed = await receipt()
        assert failed["error"] == "SYNTAX_ERROR" and failed["line"] == 1
        assert failed["lastPassing"] == first["content"] and failed["generation"] == 1
        process.stdin.write(b"r\n")
        await process.stdin.drain()
        replay = await receipt()
        assert replay["replay"] and replay["generation"] == 1
        assert replay["trace"][0]["sha256"] == first["trace"][0]["sha256"]
        code.write_bytes(original + b"\n# alternative\n")
        code.write_bytes(original + b"\n# final save\n")
        updated = await receipt()
        assert updated["generation"] == 2 and updated["content"] != first["content"]
        manifest = source / "manifest.json"
        manifest.write_bytes(manifest.read_bytes().replace(b"512", b"400"))
        refused = await receipt()
        assert refused["error"] == "REVIEW_REQUIRED" and refused["lastPassing"] == updated["content"]
    finally:
        if process.returncode is None:
            process.stdin.write(b"q\n")
            await process.stdin.drain()
            await asyncio.wait_for(process.wait(), 280)
    assert process.returncode == 0


@pytest.mark.skipif(sys.platform != "win32", reason="pinned Python is Windows only")
def test_python_copy_is_scoped_to_a_single_scratch_root(tmp_path):
    from app.plugins.lifecycle.restricted_python import _provision, verify_host
    from app.plugins.lifecycle.store import LifecycleError
    from app.plugins.lifecycle.executors import restricted_policy
    from types import SimpleNamespace

    verify_host(sys.executable)
    rogue = tmp_path / "rogue.exe"
    rogue.write_bytes(b"unknown")
    with pytest.raises(LifecycleError):
        verify_host(rogue)
    target = tmp_path / "bin"
    _provision(target)
    with pytest.raises(LifecycleError):
        _provision(target)
    ctx = SimpleNamespace(id="sample.demo", root=tmp_path / "plugin", storage=tmp_path / "data",
                          entry=SimpleNamespace(runtime="python-module"),
                          identity=SimpleNamespace(package_sha256="a" * 64, plugin_version="1.0.0"))
    policy = restricted_policy(ctx, target / "python.exe", tmp_path / "control")
    assert policy.additional_read_only_paths == (target.resolve(),)
    assert not (target / "Lib/site-packages").exists()
    with pytest.raises(LifecycleError):
        restricted_policy(ctx, Path(sys.executable), tmp_path / "control")
