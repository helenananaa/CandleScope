"""Exercise new author commands as an external project, without a user profile."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys

import pytest
from scripts.plugin_workflow import PreviewSession

from tests.test_plugin_lab import CASES, EXAMPLES, ROOT, _cli


def cli(folder, *args, ok=True):
    result = subprocess.run(
        [sys.executable, "-B", str(ROOT / "backend/scripts/unified_plugin.py"), *args],
        capture_output=True, cwd=folder, timeout=90, check=False,
    )
    assert result.returncode == (0 if ok else 2), (result.stdout[-600:], result.stderr[-600:])
    row = json.loads(result.stdout or result.stderr)
    return row.get("result", row)


def test_cli_study_preview_reference_and_failures(tmp_path):
    def command(*args, **kw):
        return cli(tmp_path, *args, **kw)

    project = command("create", "Price Study")
    assert project["id"] == "local.price-study" and project["hasInventory"]
    assert command("create", "Price Study", ok=False)["status"] == "rejected"
    first = command("dev", "Price Study", "--once")
    second = command("test", "Price Study", "--report", "study.html")
    assert first["status"] == "passed" and not first["executorsAttached"]
    assert len(first["studies"]) == 3 and first["studies"] == second["studies"]
    assert all(row["restores"] == 3 and row["gaps"] for row in first["studies"])
    html = (tmp_path / "study.html").read_text(encoding="utf8")
    assert html.count("<svg") == 3 and "<script" not in html and "default-src 'none'" in html
    command("test", "Price Study", "--report", "study.html", ok=False)
    command("test", "Price Study", "--report", "Price Study/test.html", ok=False)
    command("test", "Price Study", "--commands", ok=False)
    assert command("reference", "Isolated")["matches"] >= 2
    assert command("reference", "--output", "api.html")["guides"] >= 5
    docs = (tmp_path / "api.html").read_text(encoding="utf8")
    assert "isolated-views" in docs and "research-board" in docs and "<script" not in docs
    command("reference", "--output", "api.html", ok=False)


def test_study_replay_and_changed_recipe(tmp_path):
    folder = tmp_path / "study"
    cli(tmp_path, "create", folder)
    src = folder / "manifest.json"
    spec = json.loads(src.read_bytes())
    session = PreviewSession(tmp_path, [folder], False)
    try:
        previous = session.apply()
        assert previous["generation"] == 1
        src.write_bytes(b"{")
        bad = session.apply()
        assert bad["status"] == "failed" and bad["lastPassing"] == previous["lastPassing"]
        assert session.apply(replay=True)["studies"] == previous["studies"]
        spec["contributions"][0]["configuration"]["input"]["field"] = "low"
        src.write_text(json.dumps(spec), encoding="utf8")
        new = session.apply()
        assert new["generation"] == 2
        assert new["studies"][0]["output"] != previous["studies"][0]["output"]
        assert session.apply(replay=True)["studies"] == new["studies"]
    finally:
        session.close()


def test_local_submission_requires_matching_keys_inventory_and_curator(tmp_path):
    def command(*args, **kw):
        return cli(tmp_path, *args, **kw)

    command("create", "smooth")
    for name in ("author", "curator"):
        command("keygen", "--key", name + ".key", "--public", name + ".pub")
    signed = ("--publisher", "studio", "--key", "author.key")
    command("build", "smooth", "smooth.cspkg", *signed)
    publish = ("--display-name", "Studio", "--key")
    command("publish", "smooth.cspkg", "no", *publish, "curator.key", ok=False)
    assert not (tmp_path / "no").exists()
    result = command("publish", "smooth.cspkg", "review", *publish, "author.key")
    assert result["localOnly"] and not any(result[k] for k in ("approved", "submitted", "trustGranted"))
    target = tmp_path / "review"
    assert sorted(f.name for f in target.iterdir()) == ["proposal.json", "review.json", "smooth.cspkg"]
    assert result["packageSha256"] == "sha256:" + hashlib.sha256((target / "smooth.cspkg").read_bytes()).hexdigest()
    command("publish", "smooth.cspkg", "review", *publish, "author.key", ok=False)
    command("publish", "smooth.cspkg", "stale", *publish, "author.key", "--previous", "smooth.cspkg", ok=False)
    assert not (tmp_path / "stale").exists()
    command("market-root", "--market-id", "example.test", "--index-url", "https://plugins.example.test/index.json",
            "--public", "curator.pub", "--output", "roots.json", "--offline-only")
    market = ("--market-id", "example.test", "--roots", "roots.json")
    entry = ("--add", "review/proposal.json", result["pluginId"], result["publisherId"], result["fingerprint"])
    command("market-index", *market, *entry, "--key", "author.key", "--output", "index.json", ok=False)
    command("market-index", *market, *entry, "--key", "curator.key", "--output", "index.json")
    assert command("market-verify", "index.json", *market)["releases"] == 1
    for name in ("manifest.json", "sbom/cyclonedx.json"):
        path = tmp_path / "smooth" / name
        value = json.loads(path.read_bytes())
        (value if name == "manifest.json" else value["metadata"]["component"])["version"] = "0.2.0"
        path.write_text(json.dumps(value), encoding="utf8")
    command("build", "smooth", "update.cspkg", *signed)
    upgrade = command("publish", "update.cspkg", "update", *publish, "author.key", "--previous", "smooth.cspkg")
    assert not upgrade["upgrade"]["scopeChanged"]
    assert upgrade["upgrade"]["previousSha256"] == result["packageSha256"]
    (tmp_path / "smooth/sbom/cyclonedx.json").unlink()
    command("build", "smooth", "missing.cspkg", *signed)
    command("publish", "missing.cspkg", "missing", *publish, "author.key", ok=False)
    assert not (tmp_path / "missing").exists()


@pytest.mark.skipif(os.environ.get("CANDLESCOPE_TEST_PLUGIN_LAB") != "1", reason="opt-in restricted workers")
def test_scenario_and_composed_projects(tmp_path):
    result = _cli(tmp_path, "test", EXAMPLES / "range-channel", "--scenario", CASES / "channel.json",
                  "--report", "sidecar.html")
    assert result["status"] == "passed" and result["trace"]
    for name, peer in (("source", "board"), ("board", "source")):
        cli(tmp_path, "create", name, "--template", "research-" + name, "--peer-id", "local." + peer)
    report = _cli(tmp_path, "test", "board", "source", "--commands", "--report", "graph.html")
    assert report["status"] == "passed" and not report["remainingReceipts"] and not report["running"]
    assert report["activationOrder"] == ["local.source", "local.board"]
    assert {r["mode"] for r in report["calls"]} == {"query", "command", "subscription"}
    assert "local.board" in (tmp_path / "graph.html").read_text(encoding="utf8")


@pytest.mark.anyio
async def test_dev_terminal_retains_a_passing_study(tmp_path):
    import asyncio

    cli(tmp_path, "create", "signal")
    manifest = tmp_path / "signal/manifest.json"
    saved = json.loads(manifest.read_bytes())
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-B", str(ROOT / "backend/scripts/unified_plugin.py"), "dev", "signal", cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )

    async def receipt():
        line = await asyncio.wait_for(process.stdout.readline(), 45)
        assert line and b"PRIVATE_LITERAL" not in line
        return json.loads(line)

    try:
        first = await receipt()
        assert first["generation"] == 1
        manifest.write_bytes(b'{"PRIVATE_LITERAL":')
        failed = await receipt()
        assert failed["lastPassing"] == first["lastPassing"] and failed.get("hint")
        process.stdin.write(b"r\n")
        await process.stdin.drain()
        replay = await receipt()
        assert replay["replay"] and replay["studies"] == first["studies"]
        saved["contributions"][0]["configuration"]["input"]["field"] = "open"
        manifest.write_text(json.dumps(saved), encoding="utf8")
        assert (await receipt())["generation"] == 2
        process.stdin.write(b"q\n")
        await process.stdin.drain()
        assert await asyncio.wait_for(process.wait(), 20) == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows x64 runtime storage")
def test_managed_runtime_selection_pinning_and_atomic_install(tmp_path, monkeypatch):
    from app.plugins.lifecycle import LifecycleError, node_preparation, restricted_node
    from scripts.plugin_lab import _environment

    if not restricted_node.windows_x64():
        pytest.skip("x64 only")
    monkeypatch.delenv(restricted_node.NODE_ENV, raising=False)
    monkeypatch.delenv(restricted_node.BUNDLED_ENV, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "system"))
    fixture = b"test fixture only"
    monkeypatch.setattr(restricted_node, "NODE_SHA256", hashlib.sha256(fixture).hexdigest())
    monkeypatch.setattr(restricted_node, "NODE_SIZE", len(fixture))
    target = restricted_node.user_target()
    binary = tmp_path / "node.exe"
    binary.write_bytes(b"x" * len(fixture))
    assert restricted_node.resolve_host()[0] == "system"
    with pytest.raises(LifecycleError, match=restricted_node.UNQUALIFIED):
        node_preparation.prepare(binary)
    assert not target.exists()
    binary.write_bytes(fixture)
    assert node_preparation.prepare(binary)["installed"]
    assert not node_preparation.prepare(binary)["installed"]
    assert restricted_node.resolve_host() == ("managed", target / "node.exe")
    (tmp_path / "worker").mkdir()
    assert _environment(tmp_path / "worker")[restricted_node.NODE_ENV] == str(target / "node.exe")
    bundle, notice = tmp_path / "bundle", tmp_path / "LICENSE"
    notice.write_bytes(b"other")
    with pytest.raises(LifecycleError):
        node_preparation.prepare(binary, output=bundle, license_file=notice)
    assert not bundle.exists()
    notice.write_bytes(b"fixture\r\n")
    monkeypatch.setattr(node_preparation, "NOTICE_SHA256", hashlib.sha256(b"fixture\n").hexdigest())
    node_preparation.prepare(binary, output=bundle, license_file=notice)
    assert sorted(x.name for x in bundle.iterdir()) == ["LICENSE", "node.exe"]
    assert (bundle / "LICENSE").read_bytes() == b"fixture\n"
    monkeypatch.setenv(restricted_node.BUNDLED_ENV, str(bundle / "node.exe"))
    assert restricted_node.resolve_host()[0] == "bundled"
    restricted_node.verify_executable()
    monkeypatch.setenv(restricted_node.NODE_ENV, "node.exe")
    with pytest.raises(LifecycleError, match=restricted_node.UNAVAILABLE):
        restricted_node.verify_executable()
    monkeypatch.delenv(restricted_node.NODE_ENV)
    (bundle / "node.exe").write_bytes(b"modified")
    with pytest.raises(LifecycleError, match=restricted_node.UNQUALIFIED):
        restricted_node.verify_executable()
