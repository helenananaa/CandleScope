"""Isolated research boards never grant page code command or service authority."""
import json
import shutil

import pytest
from candlescope_plugin_sdk.unified import Manifest
from candlescope_plugin_sdk.unified.manifest import ManifestError

from app.plugins.capabilities.series.methods import call
from app.plugins.lifecycle import build_package
from app.plugins.lifecycle.preflight import validate_data
from scripts.plugin_signing import SigningKey
from tests.test_extension_services import decision
from tests.test_unified_extensions import windows
from tests.test_unified_providers import EXAMPLES
from tests.test_workspace_methods import catalog, invoke, session

BOARD = "research-board"
SOURCE = "research-source"


@pytest.mark.parametrize("case", [
    "missing", "version", "extra", "command", "column", "duplicate", "name", "same", "overrun",
    "foreign", "hidden", "permission", "trust", "none", "unbound", "action",
])
def test_workspace_contract(case):
    manifest = json.loads((EXAMPLES / BOARD / "manifest.json").read_bytes())
    assert Manifest.from_wire(manifest).id == "example." + BOARD
    summary, button, compare, pulse = manifest["contributions"][-1]["configuration"]["widgets"]
    surface = compare["surface"]
    if case == "missing":
        del manifest["requires"]["isolated-views"]
    if case == "version":
        manifest["requires"]["workspace"] = "1"
    if case == "extra":
        surface["script"] = "a"
    if case == "command":
        button.update(view="surface", surface=surface)
    if case == "column":
        surface["focusColumn"] = "score"
    if case == "duplicate":
        surface["markets"].append(surface["markets"][0])
    if case == "name":
        surface["markets"][0]["symbol"] = "/foreign"
    if case == "same":
        surface["entryId"] = pulse["surface"]["entryId"]
    if case == "overrun":
        surface["height"] = 541
    if case == "foreign":
        surface["entryId"] = "other"
    if case == "hidden":
        compare["columns"].remove("asset")
    if case == "permission":
        manifest["permissions"].append("storage")
    if case == "trust":
        manifest["trust"] = "full-trust"
    if case == "none":
        summary["surface"] = None
    if case == "unbound":
        manifest["entries"].append({"id": "also", "path": "more.html", "kind": "sandbox-view"})
    if case == "action":
        compare["view"] = "table"
    with pytest.raises(ManifestError):
        Manifest.from_wire(manifest)


def test_page_preflight_and_sdk(tmp_path):
    source = shutil.copytree(EXAMPLES / BOARD, tmp_path / BOARD)
    sdk = EXAMPLES.parents[1] / "packages/candlescope-plugin-sdk/typescript/workspace-view.js"
    for suffix in (".js", ".d.ts"):
        assert (source / ("bridge" + suffix)).read_bytes().replace(b"\r\n", b"\n") == (
            sdk.with_suffix(suffix).read_bytes().replace(b"\r\n", b"\n")
        )
    key = SigningKey.generate()
    archive = tmp_path / "board.cspkg"
    (source / "ranking.html").write_bytes(b"\x80")
    package = build_package(source, archive, signer=key.bundle_signer("author.board"))
    with pytest.raises(ValueError):
        validate_data(archive, package)


@pytest.mark.anyio
@windows
async def test_discovery_and_dataset(tmp_path):
    async with session(tmp_path, pair=(BOARD, SOURCE)) as (_, host):
        view, links = await catalog(host)
        assert view["identity"]["pluginId"] == "example." + BOARD
        assert view["identity"]["packageSha256"].startswith("sha256:")
        assert not any(v["approved"] for v in links.values())
        await host.services.review(decision(links["compare"]))
        view, links = await catalog(host)
        req = invoke(view, links["compare"])
        req["pluginId"] = "example." + BOARD
        result = await call(host.services, req)
        assert result["rows"] == [
            {"asset": asset, "score": score, "sample": 7}
            for asset, score in (("BTC", 46), ("SOL", 31), ("ETH", 60))
        ]
        await host.services.review(decision(links["compare"], False))
        assert not any(v["approved"] for v in (await catalog(host))[1].values())
