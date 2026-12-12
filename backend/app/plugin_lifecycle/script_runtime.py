"""Typed indicator calculations through lifecycle-owned script sidecars."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path

from candlescope_plugin_sdk import AnalyzeResult, ExecuteBatchResult, RuntimeDescriptor

from app.core.executors import run_indicator
from app.core.runtime_output import RuntimeOutputReference, RuntimeOutputSnapshot
from app.plugin_security_v2.storage import atomic_write_json, read_json

from .bundle import verify_package
from .paths import is_link
from .script_bundle import PINE_ID, PYTHON_ID, SCRIPT_BUNDLES
from .store import LifecycleError

MAX_BYTES = 64 * 1024 * 1024
# Retained chart outputs; the oldest stream is dropped first.
MAX_OUTPUT_STREAMS = 64


def bundled_scripts(environ):
    return {
        plugin_id: path
        for plugin_id, spec in SCRIPT_BUNDLES.items()
        if (path := environ.get(spec.environment)) is not None
    }


SEED_RECEIPT_SCHEMA = "candlescope.bundled-script-seed/2"
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


# Archives the 1.0.0, 1.0.1 and 1.1.0 desktop packages bundled, read from their
# release zips (1.0.0 Windows: from its installer, which is the only asset).
SHIPPED_BEFORE_SEED_RECEIPT_V2 = {
    PINE_ID: frozenset(
        {
            # 1.0.0 macOS arm64, x64, Windows x64
            "sha256:5299690c01a59d16a00a9f8a54a573b206c3bc9eddeeb3120238602a2ee281cc",
            "sha256:f7414dbdf7918e8a36bf12624e0a7488b20795bc88b51e6e949f24ed01d81fbd",
            "sha256:96b3242e46a23416df34245bb2f790de288faba90e2b5956b2f13fd08e9bd489",
            # 1.0.1 macOS arm64, x64, Windows x64
            "sha256:6f860fe286332cf3fc7447c782158e42bdf7aff6546a24ed7281663979c8d3f2",
            "sha256:b97e88066376f978b9e8f43304f3fd0a0274299746e107b3ab0b769c77413149",
            "sha256:932fcc6a92727c79e901ec82f5c1c0294305f49844ffe742540516bdf4877ea0",
            # 1.1.0 macOS arm64, x64, Windows x64
            "sha256:e4496bfaa34980efaa801d8c3e80e827f1fd1fa6a8fb30853d309698adabb6fd",
            "sha256:7799c59f5a243743b718a4d6373dee2270c4b769152ae91c86aa97775adf0d92",
            "sha256:ba99453a567ddca9e3f7ad1ab433ca3a3217f27decb331b3b912f1b9a3472d2d",
        }
    ),
    PYTHON_ID: frozenset(
        {
            # 1.0.0 and 1.0.1 macOS arm64 and x64
            "sha256:81dc8a579a8c426b782c7441a55ea2921e496772a35c2bdbac026dfeb2b35883",
            # 1.0.0 and 1.0.1 Windows x64
            "sha256:7a19f0e20430392038871e54edc5bf51ba68404e30c201d2d979c8c4b326b87c",
            # 1.1.0 macOS arm64 and x64, Windows x64
            "sha256:be5622d5c91578b77bd878e76a339f7328efd33c23b1410bf378402c0de8bfb8",
            "sha256:e56d9c9263439a61a0ee611534ccbf8904aa884e2bad8c1f12bb60ebe8d9b9b2",
        }
    ),
}


def _digest(value):
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _seed_receipt(marker):
    """Read `bundled-<exchange>.json` and whether 1.1.0 or earlier wrote it.

    `sha256` is the bundled archive last staged. `selected` is the activation the
    app chose and still follows, or None once the user chose another one;
    `pinned` is then that selection as the last start found it. `switch`
    describes a switch in progress: its target and whether it ends disabled.
    Receipts from 1.1.0 and earlier hold only `sha256`, the default the app
    followed.
    """
    if not marker.exists():
        return None, False
    value = read_json(marker, "bundled script runtime seed receipt")
    legacy = isinstance(value, dict) and set(value) == {"sha256"}
    if legacy:
        value = _seed_record(value["sha256"], value["sha256"])
    switch = value.get("switch") if isinstance(value, dict) else None
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "sha256", "selected", "pinned", "switch"}
        or value["schema"] != SEED_RECEIPT_SCHEMA
        or not _digest(value["sha256"])
        or not all(
            value[key] is None or _digest(value[key]) for key in ("selected", "pinned")
        )
        or not (
            switch is None
            or isinstance(switch, dict)
            and set(switch) == {"sha256", "keepDisabled"}
            and _digest(switch["sha256"])
            and type(switch["keepDisabled"]) is bool
        )
    ):
        raise LifecycleError("invalid bundled script runtime seed receipt")
    return value, legacy


def _seed_record(bundled, selected, pinned=None, switch=None):
    return {
        "schema": SEED_RECEIPT_SCHEMA,
        "sha256": bundled,
        "selected": selected,
        "pinned": pinned,
        "switch": switch,
    }


def _hold_if_enabled(runtime, plugin_id):
    """After a failed write meant to keep a runtime disabled, keep it stopped
    for this session if the registry shows it enabled or cannot be read."""
    try:
        enabled = runtime.store.snapshot()["plugins"][plugin_id]["enabled"]
    except Exception:  # noqa: BLE001 -- the registry may be what failed
        enabled = True
    if enabled:
        runtime.quarantined.add(plugin_id)


def stage_bundled_script(runtime, plugin_id, descriptor):
    """Seed a first-party default and keep the app's own selection on it.

    An app update moves the activation the app selected to the bundled archive,
    still disabled if the user disabled it. Removal and any other selection, such
    as a rollback or an upload, are the user's: the app stops following until the
    user selects the bundled archive of a running app again.
    """
    spec = SCRIPT_BUNDLES[plugin_id]
    store = runtime.store
    marker = store.root / f"bundled-{spec.exchange}.json"
    store._check_path(marker)
    receipt, legacy = _seed_receipt(marker)
    pending = receipt and receipt["switch"]
    snapshot = store.snapshot()
    existing = snapshot["plugins"].get(plugin_id)
    if (
        pending
        and pending["keepDisabled"]
        and existing is not None
        and existing["enabled"]
        and existing["packageSha256"] == pending["sha256"]
    ):
        # The process died between switching a disabled runtime and disabling
        # it again. Restore the user's disable before any other check can fail.
        try:
            snapshot = store.disable(
                plugin_id, expected_revision=snapshot["revision"]
            )
        except BaseException:
            # Startup goes on after this error.
            _hold_if_enabled(runtime, plugin_id)
            raise
        existing = snapshot["plugins"][plugin_id]
    path = Path(descriptor)
    data = read_json(path, "bundled script runtime descriptor")
    if (
        not isinstance(data, dict)
        or set(data) != {"schema", "filename", "sha256", "size"}
        or data["schema"] != f"candlescope.bundled-unified-{spec.exchange}/1"
        or not isinstance(data["filename"], str)
        or not re.fullmatch(r"[a-zA-Z0-9_.-]+[.]cspkg", data["filename"])
    ):
        raise LifecycleError("invalid bundled script runtime descriptor")
    archive = path.parent / data["filename"]
    verified = verify_package(archive)
    manifest = verified.manifest
    if (
        verified.sha256 != data["sha256"]
        or verified.size != data["size"]
        or manifest.id != plugin_id
        or manifest.trust != "full-trust"
        or len(manifest.entries) != 1
        or manifest.entries[0].id != spec.entry
        or manifest.entries[0].runtime != "python-module"
        or manifest.dependencies
        or manifest.permissions
    ):
        raise LifecycleError(
            "bundled script runtime archive does not match its selected contract"
        )
    bundled = verified.sha256
    current = existing["packageSha256"] if existing else None
    # The app's own: its selection, the target of a switch in progress, and the
    # archive the last start bundled if the user has selected it since.
    owned = (
        ()
        if receipt is None
        else (
            receipt["selected"],
            pending and pending["sha256"],
            receipt["sha256"] if current != receipt["pinned"] else None,
        )
    )
    switching = False
    if existing is None:
        # Seed once; a removal is the user's. A receipt that names only a first
        # seed in progress means that seed has not finished: it is retried.
        switching = receipt is None or (
            receipt["selected"] is None and pending is not None
        )
        selected = bundled if switching else None
    elif current == bundled and (receipt is None or current in owned):
        # Also finishes a switch that died after its activation committed. A
        # user's pin that a new bundle only now matches stays the user's.
        selected = bundled
    elif current in owned or (
        legacy
        and not existing["history"]
        and current in SHIPPED_BEFORE_SEED_RECEIPT_V2[plugin_id]
    ):
        # 1.1.0 and earlier lost their own default after a disabled update or a
        # kill. A record that has only ever held one archive CandleScope shipped
        # was never switched by the user, so the app takes it back.
        switching = True
        selected = bundled
    else:
        selected = None
    # Every start: this also restores a store copy that went missing or was
    # damaged. An intact copy is only verified, not copied again.
    package = store.stage(archive)
    if package.sha256 != bundled:
        raise LifecycleError("bundled script runtime bytes changed during staging")
    if switching:
        keep_disabled = existing is not None and not existing["enabled"]
        # Record the target first: if the process dies during the switch, the
        # next start still treats both the old and the new one as the app's.
        atomic_write_json(
            marker,
            _seed_record(
                bundled,
                current,
                switch={"sha256": bundled, "keepDisabled": keep_disabled},
            ),
        )
        try:
            state = store.activate(
                bundled,
                expected_revision=snapshot["revision"],
                acknowledgement=f"full-trust:{bundled}",
            )
            if keep_disabled:
                store.disable(plugin_id, expected_revision=state["revision"])
        except BaseException:
            if keep_disabled:
                # Startup goes on after this error; a later start disables the
                # runtime again.
                _hold_if_enabled(runtime, plugin_id)
            raise
    final = _seed_record(bundled, selected, None if selected else current)
    if final != receipt:
        atomic_write_json(marker, final)


def pin_script(runtime, runtime_id):
    spec = SCRIPT_BUNDLES.get(runtime_id)
    if spec is None:
        raise LifecycleError("This script runtime package needs a unified update")
    run = runtime.running.get((runtime_id, spec.entry)) if runtime is not None else None
    if (
        run is None
        or run.entry.kind != "sidecar"
        or run.entry.runtime != "python-module"
        or run.executor.context.trust != "full-trust"
        or not runtime.packages.get(runtime_id, {}).get("coreReady")
        or not runtime._current(run)
    ):
        raise LifecycleError(f"Enable or restore the unified {spec.label} package")
    return run


def _write(path, value):
    encoder = json.JSONEncoder(
        ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    size = 0
    with path.open("xb") as output:
        for chunk in encoder.iterencode(value):
            block = chunk.encode()
            size += len(block)
            if size > MAX_BYTES:
                raise LifecycleError("script input exceeds 64 MiB")
            output.write(block)


def _read(path, expected_size):
    if is_link(path) or not path.is_file() or not 0 < expected_size <= MAX_BYTES:
        raise LifecycleError("script output is not a bounded regular file")
    with path.open("rb") as source:
        value = source.read(MAX_BYTES + 1)
    if len(value) != expected_size:
        raise LifecycleError("script output does not match its receipt")
    return json.loads(value)


class ScriptRuntimeHost:
    """Indicator host interface backed by a unified sidecar and activation lease."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.locks = {runtime_id: asyncio.Lock() for runtime_id in SCRIPT_BUNDLES}
        self.outputs = OrderedDict()

    async def _exchange(self, run, operation, payload):
        # A cancelled browser waiter does not kill the shared Pine worker.
        # Serialization and cleanup remain owned by the operation task.
        runtime_id = run.identity.plugin_id
        spec = SCRIPT_BUNDLES[runtime_id]
        async with self.locks[runtime_id]:
            if pin_script(self.runtime, runtime_id) is not run:
                raise LifecycleError("Script activation changed before execution")
            root = run.executor.context.root / f".{spec.exchange}-exchange"
            root.mkdir(exist_ok=True)
            if is_link(root):
                raise LifecycleError("invalid script exchange directory")
            exchange = uuid.uuid4().hex
            request = root / f"{exchange}.input"
            output = root / f"{exchange}.output"
            try:
                await run_indicator(
                    _write, request, {"operation": operation, "payload": payload}
                )
                receipt = await run.executor.transport.request(
                    f"{spec.exchange}.exchange",
                    {"exchangeId": exchange},
                    generation=run.identity.generation,
                    timeout=30,
                    send_cancel_on_cancel=False,
                )
                if (
                    receipt.get("exchangeId") != exchange
                    or type(receipt.get("size")) is not int
                ):
                    raise LifecycleError("script exchange acknowledgement is invalid")
                result = await run_indicator(_read, output, receipt["size"])
                if pin_script(self.runtime, runtime_id) is not run:
                    raise LifecycleError("Script activation changed during execution")
                return result
            finally:
                for file in (request, output):
                    file.unlink(missing_ok=True)
                try:
                    root.rmdir()
                except OSError:
                    pass

    async def _call(self, run, operation, payload):
        task = asyncio.create_task(self._exchange(run, operation, payload))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(
                lambda done: None if done.cancelled() else done.exception()
            )
            raise

    async def descriptor(self, runtime_id):
        return RuntimeDescriptor.from_wire(
            await self._call(pin_script(self.runtime, runtime_id), "describe", {})
        )

    async def analyze(self, runtime_id, request):
        return AnalyzeResult.from_wire(
            await self._call(
                pin_script(self.runtime, runtime_id), "analyze", request.to_wire()
            )
        )

    async def execute_batch(self, runtime_id, request):
        run = pin_script(self.runtime, runtime_id)
        if request.output_stream:
            self.outputs.pop((runtime_id, request.output_stream), None)
        # An explicit full-window request preserves the engine's typed Render IR
        # and its durable Pine session while keeping wire-patch state private.
        wire = await run_indicator(
            replace(request, bars_stream=None, bars_base=None, output_base=None).to_wire
        )
        result = ExecuteBatchResult.from_wire(await self._call(run, "calculate", wire))
        if request.output_stream and result.ok and result.output is not None:
            ref = RuntimeOutputReference(
                run.instance,
                run.identity.generation,
                request.output_stream,
                uuid.uuid4().hex,
            )
            self.outputs[(runtime_id, request.output_stream)] = RuntimeOutputSnapshot(
                ref, result.output
            )
            while len(self.outputs) > MAX_OUTPUT_STREAMS:
                self.outputs.popitem(last=False)
        return replace(result, output_revision=None, bars_revision=None)

    async def read_output(self, runtime_id, stream, *, expected=None):
        result = self.outputs.get((runtime_id, stream))
        if result is None:
            return None
        try:
            run = pin_script(self.runtime, runtime_id)
        except LifecycleError:
            return None
        return (
            result
            if result.reference.owner_epoch == run.instance
            and (expected is None or expected == result.reference)
            else None
        )

    async def release_stream(self, runtime_id, stream):
        self.outputs.pop((runtime_id, stream), None)
        await self._call(
            pin_script(self.runtime, runtime_id), "release", {"stream": stream}
        )
