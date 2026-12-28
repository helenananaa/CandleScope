"""Bundled Pine and Python indicator runtimes follow app updates (#809)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from tests.plugin_signing_testkit import sign_fixture

from app.plugins.lifecycle import LifecycleError, PackageStore, build_package
from app.plugins.lifecycle import script_runtime
from app.plugins.lifecycle.script_bundle import PINE_ID, PYTHON_ID, SCRIPT_BUNDLES
from app.plugins.lifecycle.script_runtime import SEED_RECEIPT_SCHEMA, stage_bundled_script

pytestmark = pytest.mark.usefixtures("signed_plugin_host")


class Killed(BaseException):
    """The desktop process stops at this point."""


class App:
    """One profile on disk; every start opens the store again, like a new process."""

    def __init__(self, tmp_path, plugin_id):
        self.tmp_path = tmp_path
        self.plugin_id = plugin_id
        self.spec = SCRIPT_BUNDLES[plugin_id]
        self.root = tmp_path / "profile" / "unified"
        self.marker = self.root / f"bundled-{self.spec.exchange}.json"
        self.descriptors = {}
        self.digests = {}

    def ship(self, version, **manifest_changes):
        exchange = self.spec.exchange
        source = self.tmp_path / f"source-{version}"
        source.mkdir()
        manifest = {
            "schema": "candlescope.unified-plugin/1",
            "id": self.plugin_id,
            "name": self.spec.label,
            "version": version,
            "hostApiVersion": 1,
            "trust": "full-trust",
            "entries": [
                {
                    "id": self.spec.entry,
                    "kind": "sidecar",
                    "path": "entry.py",
                    "runtime": "python-module",
                }
            ],
        }
        manifest.update(manifest_changes)
        (source / "manifest.json").write_text(json.dumps(manifest))
        (source / "entry.py").write_text(f"# {version}\n")
        resources = self.tmp_path / f"app-{version}"
        package = build_package(source, resources / f"{exchange}.cspkg", signer=sign_fixture)
        descriptor = resources / f"unified-{exchange}.json"
        descriptor.write_text(
            json.dumps(
                {
                    "schema": f"candlescope.bundled-unified-{exchange}/1",
                    "filename": f"{exchange}.cspkg",
                    "sha256": package.sha256,
                    "size": package.size,
                }
            )
        )
        self.descriptors[version] = descriptor
        self.digests[version] = package.sha256

    def store(self):
        return PackageStore(self.root)

    def start(self, version, store=None):
        if version not in self.descriptors:
            self.ship(version)
        self.runtime = SimpleNamespace(store=store or self.store(), quarantined=set())
        stage_bundled_script(self.runtime, self.plugin_id, self.descriptors[version])

    def record(self):
        return self.store().snapshot()["plugins"].get(self.plugin_id)

    def state(self):
        record = self.record()
        return record and (
            record["version"],
            "enabled" if record["enabled"] else "disabled",
        )

    def receipt(self):
        return json.loads(self.marker.read_text())

    def _activate(self, digest):
        store = self.store()
        revision = store.review(digest)["registryRevision"]
        store.activate(
            digest, expected_revision=revision, acknowledgement=f"full-trust:{digest}"
        )

    def disable(self):
        store = self.store()
        store.disable(self.plugin_id, expected_revision=store.snapshot()["revision"])

    def uninstall(self):
        store = self.store()
        store.uninstall(self.plugin_id, expected_revision=store.snapshot()["revision"])

    def enable(self):
        # Plugin center "Enable" approves the selection it shows again.
        record = self.record()
        assert not record["enabled"]
        self._activate(record["packageSha256"])

    def pick(self, version):
        # Plugin center "Review previous" activates one history entry.
        digest = self.digests[version]
        assert digest in self.record()["history"]
        self._activate(digest)


def killing_store(app, method="activate", *, after_commit, error=Killed):
    store = app.store()
    real = getattr(store, method)

    def killed(*args, **kwargs):
        if after_commit:
            real(*args, **kwargs)
        raise error

    setattr(store, method, killed)
    return store


@pytest.fixture(params=sorted(SCRIPT_BUNDLES))
def app(request, tmp_path):
    return App(tmp_path, request.param)


def test_never_disabled_follows_every_update(app):
    app.start("1.0.0")
    assert app.state() == ("1.0.0", "enabled")
    assert app.receipt() == {
        "schema": SEED_RECEIPT_SCHEMA,
        "sha256": app.digests["1.0.0"],
        "selected": app.digests["1.0.0"],
        "pinned": None,
        "switch": None,
    }
    for version in ("1.1.0", "1.2.0"):
        app.start(version)
        assert app.state() == (version, "enabled")
        app.start(version)
        assert app.state() == (version, "enabled")


def test_disabled_runtime_moves_to_each_update_and_stays_disabled(app):
    app.start("1.0.0")
    app.disable()
    app.start("1.1.0")
    # The user's disable is never undone by an update.
    assert app.state() == ("1.1.0", "disabled")
    assert app.store().identity(app.plugin_id) is None
    app.start("1.2.0")
    assert app.state() == ("1.2.0", "disabled")
    # Enable approves what the plugin center shows: the current bundled version.
    app.enable()
    assert app.state() == ("1.2.0", "enabled")
    app.start("1.3.0")
    assert app.state() == ("1.3.0", "enabled")
    assert app.record()["history"][:3] == [
        app.digests[version] for version in ("1.2.0", "1.1.0", "1.0.0")
    ]


@pytest.mark.parametrize("restart", ["1.1.0", "1.2.0"])
def test_kill_after_activation_commit_finishes_at_next_start(app, restart):
    app.start("1.0.0")
    app.ship("1.1.0")
    with pytest.raises(Killed):
        app.start("1.1.0", store=killing_store(app, after_commit=True))
    assert app.state() == ("1.1.0", "enabled")
    assert app.receipt()["switch"]["sha256"] == app.digests["1.1.0"]
    # The next start may already be a newer app version.
    app.start(restart)
    assert app.state() == (restart, "enabled")
    assert app.receipt()["selected"] == app.digests[restart]
    assert app.receipt()["switch"] is None
    app.start("1.3.0")
    assert app.state() == ("1.3.0", "enabled")


@pytest.mark.parametrize("restart", ["1.1.0", "1.2.0"])
def test_kill_before_activation_commit_retries_at_next_start(app, restart):
    app.start("1.0.0")
    app.ship("1.1.0")
    with pytest.raises(Killed):
        app.start("1.1.0", store=killing_store(app, after_commit=False))
    assert app.state() == ("1.0.0", "enabled")
    app.start(restart)
    assert app.state() == (restart, "enabled")


def test_kill_while_recording_the_target_retries_at_next_start(app, monkeypatch):
    app.start("1.0.0")

    def killed(*args, **kwargs):
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(script_runtime, "atomic_write_json", killed)
        with pytest.raises(Killed):
            app.start("1.1.0")
    assert app.state() == ("1.0.0", "enabled")
    app.start("1.1.0")
    assert app.state() == ("1.1.0", "enabled")


@pytest.mark.parametrize(
    "method,after_commit",
    [("activate", False), ("activate", True), ("disable", True)],
)
@pytest.mark.parametrize("restart", ["1.1.0", "1.2.0"])
def test_killed_switch_of_a_disabled_runtime_ends_disabled(
    app, method, after_commit, restart
):
    app.start("1.0.0")
    app.disable()
    app.ship("1.1.0")
    with pytest.raises(Killed):
        app.start("1.1.0", store=killing_store(app, method, after_commit=after_commit))
    app.start(restart)
    assert app.state() == (restart, "disabled")
    assert app.store().identity(app.plugin_id) is None
    assert app.receipt()["switch"] is None
    app.enable()
    assert app.state() == (restart, "enabled")


@pytest.mark.parametrize(
    "method,after_commit,left_enabled",
    [
        ("disable", False, True),
        ("disable", True, False),
        # The registry write landed, then the journal cleanup failed.
        ("activate", True, True),
        ("activate", False, False),
    ],
)
def test_failed_switch_of_a_disabled_runtime_keeps_it_stopped(
    app, method, after_commit, left_enabled
):
    app.start("1.0.0")
    app.disable()
    app.ship("1.1.0")
    store = killing_store(app, method, after_commit=after_commit, error=OSError("disk"))
    with pytest.raises(OSError):
        app.start("1.1.0", store=store)
    # Startup goes on after a staging error; the quarantine keeps this one stopped.
    assert app.state()[1] == ("enabled" if left_enabled else "disabled")
    assert app.runtime.quarantined == ({app.plugin_id} if left_enabled else set())
    app.start("1.1.0")
    assert app.state() == ("1.1.0", "disabled")


@pytest.mark.parametrize("after_commit", [False, True])
def test_failed_disable_recovery_keeps_the_runtime_stopped(app, after_commit):
    app.start("1.0.0")
    app.disable()
    app.ship("1.1.0")
    with pytest.raises(Killed):
        app.start("1.1.0", store=killing_store(app, after_commit=True))
    store = killing_store(
        app, "disable", after_commit=after_commit, error=OSError("locked")
    )
    with pytest.raises(OSError):
        app.start("1.1.0", store=store)
    # A disable that committed before the error needs no quarantine.
    assert app.state() == ("1.1.0", "disabled" if after_commit else "enabled")
    assert app.runtime.quarantined == (set() if after_commit else {app.plugin_id})
    app.start("1.1.0")
    assert app.state() == ("1.1.0", "disabled")


def test_disable_is_restored_even_when_the_next_bundle_is_broken(app):
    app.start("1.0.0")
    app.disable()
    app.ship("1.1.0")
    with pytest.raises(Killed):
        app.start("1.1.0", store=killing_store(app, after_commit=True))
    assert app.state() == ("1.1.0", "enabled")
    app.ship("1.2.0")
    app.descriptors["1.2.0"].write_text("{}")
    with pytest.raises(LifecycleError, match="descriptor"):
        app.start("1.2.0")
    assert app.state() == ("1.1.0", "disabled")


@pytest.mark.parametrize("after_commit", [False, True])
def test_killed_first_seed_completes_at_next_start(app, after_commit):
    app.ship("1.0.0")
    with pytest.raises(Killed):
        app.start("1.0.0", store=killing_store(app, after_commit=after_commit))
    assert (app.state() is not None) is after_commit
    app.start("1.1.0")
    assert app.state() == ("1.1.0", "enabled")


def test_killed_first_seed_survives_the_other_runtimes_writes(app):
    (other_id,) = set(SCRIPT_BUNDLES) - {app.plugin_id}
    other = App(app.tmp_path, other_id)
    app.ship("1.0.0")
    with pytest.raises(Killed):
        app.start("1.0.0", store=killing_store(app, after_commit=False))
    # The other runtime is seeded first at the next start and moves the registry.
    other.start("9.0.0")
    app.start("1.0.0")
    assert app.state() == ("1.0.0", "enabled")


def test_removal_after_a_finished_seed_is_final(app):
    app.ship("1.0.0")
    with pytest.raises(Killed):
        app.start("1.0.0", store=killing_store(app, after_commit=True))
    # Removed before any start finished the seed (safe mode): seeded again,
    # because the store keeps nothing that tells this apart from a lost seed.
    app.uninstall()
    app.start("1.0.0")
    assert app.state() == ("1.0.0", "enabled")
    app.uninstall()
    app.start("1.0.0")
    app.start("1.1.0")
    assert app.state() is None


def test_history_pick_is_never_replaced(app):
    app.start("1.0.0")
    app.start("1.1.0")
    app.pick("1.0.0")
    app.start("1.1.0")
    assert app.state() == ("1.0.0", "enabled")
    assert app.receipt()["selected"] is None
    app.start("1.2.0")
    assert app.state() == ("1.0.0", "enabled")
    # A later pick of an old default is still the user's.
    app.pick("1.1.0")
    app.start("1.2.0")
    app.start("1.3.0")
    assert app.state() == ("1.1.0", "enabled")
    # A disabled pick stays disabled and selected.
    app.disable()
    app.start("1.4.0")
    assert app.state() == ("1.1.0", "disabled")
    app.enable()
    app.start("1.4.0")
    assert app.state() == ("1.1.0", "enabled")


def test_history_pick_after_a_disabled_update_is_kept(app):
    app.start("1.0.0")
    app.start("1.1.0")
    app.disable()
    app.start("1.2.0")
    # The previous default is now a history entry; picking it is the user's choice.
    app.pick("1.0.0")
    app.pick("1.1.0")
    app.start("1.2.0")
    app.start("1.3.0")
    assert app.state() == ("1.1.0", "enabled")


@pytest.mark.parametrize("restart_first", [True, False])
def test_selecting_the_bundled_version_again_follows_updates(app, restart_first):
    app.start("1.0.0")
    app.start("1.1.0")
    app.pick("1.0.0")
    app.start("1.1.0")
    assert app.receipt()["selected"] is None
    app.pick("1.1.0")
    if restart_first:
        app.start("1.1.0")
    # Also when the next start is already a newer app version.
    app.start("1.2.0")
    assert app.state() == ("1.2.0", "enabled")


@pytest.mark.parametrize("restart_first", [True, False])
def test_pin_that_a_later_bundle_matches_stays_the_users(app, restart_first):
    app.start("1.0.0")
    app.start("1.1.0")
    app.pick("1.0.0")
    if restart_first:
        app.start("1.1.0")
    # An app that bundles the pinned archive again (a downgrade) does not take it over.
    app.start("1.0.0")
    assert app.receipt()["selected"] is None
    app.start("1.2.0")
    assert app.state() == ("1.0.0", "enabled")


@pytest.mark.parametrize("restart_between", [True, False])
def test_disabled_history_pick_is_never_moved(app, restart_between):
    app.start("1.0.0")
    app.start("1.1.0")
    app.pick("1.0.0")
    if restart_between:
        app.start("1.1.0")
    app.disable()
    app.start("1.2.0")
    assert app.state() == ("1.0.0", "disabled")
    app.start("1.3.0")
    app.enable()
    app.start("1.3.0")
    assert app.state() == ("1.0.0", "enabled")


def test_removal_is_never_seeded_again(app):
    app.start("1.0.0")
    app.uninstall()
    app.start("1.0.0")
    app.start("1.1.0")
    assert app.state() is None
    assert app.receipt()["selected"] is None


def test_record_without_receipt_stays_as_found(app):
    app.start("1.0.0")
    app.marker.unlink()
    app.start("1.1.0")
    app.start("1.2.0")
    assert app.state() == ("1.0.0", "enabled")


def test_receipt_from_1_1_0_is_read(app):
    app.start("1.0.0")
    app.marker.write_text(json.dumps({"sha256": app.digests["1.0.0"]}))
    app.start("1.0.0")
    # Nothing changed, so the old receipt is left as it was.
    assert app.receipt() == {"sha256": app.digests["1.0.0"]}
    app.start("1.1.0")
    assert app.state() == ("1.1.0", "enabled")
    assert app.receipt()["schema"] == SEED_RECEIPT_SCHEMA

    (app.tmp_path / "disabled").mkdir()
    disabled = App(app.tmp_path / "disabled", app.plugin_id)
    disabled.start("1.0.0")
    disabled.disable()
    disabled.marker.write_text(json.dumps({"sha256": disabled.digests["1.0.0"]}))
    disabled.start("1.1.0")
    assert disabled.state() == ("1.1.0", "disabled")


def stored_copy(app, version):
    return app.root / "packages" / (app.digests[version].removeprefix("sha256:") + ".cspkg")


@pytest.mark.parametrize("state", ["following", "disabled", "pinned"])
def test_restart_without_update_writes_nothing(app, monkeypatch, state):
    app.start("1.0.0")
    if state == "disabled":
        app.disable()
    elif state == "pinned":
        app.start("1.1.0")
        app.pick("1.0.0")
        app.start("1.1.0")
    version = "1.1.0" if state == "pinned" else "1.0.0"
    revision = app.store().snapshot()["revision"]
    before = app.marker.stat().st_mtime_ns
    copy = stored_copy(app, version).stat()

    def refused(*args, **kwargs):
        raise AssertionError("unchanged start wrote its receipt")

    monkeypatch.setattr(script_runtime, "atomic_write_json", refused)
    app.start(version)
    assert app.marker.stat().st_mtime_ns == before
    assert app.store().snapshot()["revision"] == revision
    # The intact store copy is verified, not copied again.
    after = stored_copy(app, version).stat()
    assert (after.st_ino, after.st_mtime_ns) == (copy.st_ino, copy.st_mtime_ns)


def test_missing_store_copy_is_restored_at_the_next_start(app):
    app.start("1.0.0")
    stored_copy(app, "1.0.0").unlink()
    app.start("1.0.0")
    assert stored_copy(app, "1.0.0").is_file()
    assert app.store().identity(app.plugin_id).package_sha256 == app.digests["1.0.0"]


def receipt_with(**fields):
    return {
        "schema": SEED_RECEIPT_SCHEMA,
        "sha256": "sha256:" + "0" * 64,
        "selected": None,
        "pinned": None,
        "switch": None,
        **fields,
    }


def switch_with(**fields):
    return {"sha256": "sha256:" + "0" * 64, "keepDisabled": False, **fields}


@pytest.mark.parametrize(
    "receipt",
    [
        [],
        {},
        {"sha256": "1.0.0"},
        {"schema": SEED_RECEIPT_SCHEMA, "sha256": "sha256:" + "0" * 64},
        receipt_with(schema="candlescope.bundled-script-seed/3"),
        receipt_with(selected="1.0.0"),
        receipt_with(switch="sha256:" + "0" * 64),
        receipt_with(switch={"sha256": "sha256:" + "0" * 64}),
        receipt_with(switch=switch_with(keepDisabled=1)),
        receipt_with(switch=switch_with(revision=1)),
    ],
)
def test_invalid_receipt_is_refused(app, receipt):
    app.start("1.0.0")
    app.marker.write_text(json.dumps(receipt))
    with pytest.raises(LifecycleError, match="seed receipt"):
        app.start("1.1.0")
    assert app.state() == ("1.0.0", "enabled")


def test_bundled_runtime_must_be_a_version_1_package(app):
    # ADR-PLUGIN-001 P3a: this build cannot activate version 2, so a bundled
    # archive that declares it is refused before anything is kept.
    app.start("1.0.0")
    app.ship("2.0.0", hostApiVersion=2)
    with pytest.raises(LifecycleError, match="selected contract"):
        app.start("2.0.0")
    assert app.state() == ("1.0.0", "enabled")
    kept = {path.stem for path in (app.root / "packages").iterdir()}
    assert app.digests["2.0.0"].removeprefix("sha256:") not in kept


def stuck_under_1_1_0(app, *, enabled):
    """The state 1.1.0 left: disabled during the update to 1.1.0, receipt moved on."""
    app.start("1.0.0")
    app.disable()
    app.ship("1.1.0")
    store = app.store()
    store.stage(app.descriptors["1.1.0"].parent / f"{app.spec.exchange}.cspkg")
    app.marker.write_text(json.dumps({"sha256": app.digests["1.1.0"]}))
    if enabled:
        app.enable()


@pytest.mark.parametrize("enabled", [True, False])
def test_shipped_default_left_by_1_1_0_follows_again(app, monkeypatch, enabled):
    stuck_under_1_1_0(app, enabled=enabled)
    monkeypatch.setitem(
        script_runtime.SHIPPED_BEFORE_SEED_RECEIPT_V2,
        app.plugin_id,
        frozenset({app.digests["1.0.0"]}),
    )
    app.start("1.2.0")
    assert app.state() == ("1.2.0", "enabled" if enabled else "disabled")
    app.start("1.3.0")
    assert app.state()[0] == "1.3.0"


def test_unshipped_archive_left_by_1_1_0_stays(app, monkeypatch):
    # The same state with an archive CandleScope never shipped (a user's own build).
    stuck_under_1_1_0(app, enabled=True)
    monkeypatch.setitem(
        script_runtime.SHIPPED_BEFORE_SEED_RECEIPT_V2, app.plugin_id, frozenset()
    )
    app.start("1.2.0")
    assert app.state() == ("1.0.0", "enabled")


def test_shipped_history_pick_left_by_1_1_0_stays(app, monkeypatch):
    app.start("1.0.0")
    app.start("1.1.0")
    app.pick("1.0.0")
    app.marker.write_text(json.dumps({"sha256": app.digests["1.1.0"]}))
    monkeypatch.setitem(
        script_runtime.SHIPPED_BEFORE_SEED_RECEIPT_V2,
        app.plugin_id,
        frozenset(app.digests.values()),
    )
    app.start("1.2.0")
    assert app.state() == ("1.0.0", "enabled")


def test_shipped_pin_under_a_current_receipt_stays(app, monkeypatch):
    stuck_under_1_1_0(app, enabled=True)
    app.start("1.2.0")
    assert app.state() == ("1.0.0", "enabled")
    # Once a fixed start recorded the pin, the repair no longer applies.
    monkeypatch.setitem(
        script_runtime.SHIPPED_BEFORE_SEED_RECEIPT_V2,
        app.plugin_id,
        frozenset({app.digests["1.0.0"]}),
    )
    app.start("1.3.0")
    assert app.state() == ("1.0.0", "enabled")


def test_shipped_digest_table_is_well_formed():
    shipped = script_runtime.SHIPPED_BEFORE_SEED_RECEIPT_V2
    assert set(shipped) == set(SCRIPT_BUNDLES)
    for digests in shipped.values():
        assert all(script_runtime._digest(item) for item in digests)
    # Pine: 3 releases x 3 platforms. Python archives repeat across some releases.
    assert len(shipped[PINE_ID]) == 9
    assert len(shipped[PYTHON_ID]) == 4
