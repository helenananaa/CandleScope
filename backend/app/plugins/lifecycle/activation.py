"""One activation path for the managed desktop and the disposable author lab."""
import asyncio


async def activate_observed(runtime, body, cutover):
    """Commit under the same observation fence used by marketplace activations."""
    from candlescope_plugin_sdk.unified import Manifest

    async with cutover:
        review = await asyncio.to_thread(runtime.store.review, body["digest"])
        manifest = Manifest.from_wire(review["manifest"])
        pid = manifest.id
        await asyncio.to_thread(runtime.validate_activation, manifest)
        result = await asyncio.to_thread(
            runtime.store.activate, body["digest"], expected_revision=body["revision"],
            acknowledgement=body["acknowledgement"], local_decision=body.get("decision"),
            fingerprint=body.get("fingerprint"), preflight_data=True,
            observe_local=runtime.ready and not runtime.safe_mode,
        )
        trial = result.get("localTrial")
        failure = None
        healthy = False
        try:
            await runtime.reconcile()
            if trial and any(e.kind == "sidecar" for e in manifest.entries):
                await asyncio.sleep(0.5)
                await runtime.reconcile()
            package = runtime.packages.get(pid)
            healthy = bool(package and package["coreReady"] and pid not in runtime.errors
                           and package["identity"].generation == result["generation"])
            failure = runtime.errors.get(pid)
        finally:
            if trial:
                result = await asyncio.to_thread(
                    runtime.store.finish_local, pid, result["generation"], healthy=healthy
                )
                if not healthy:
                    await runtime.reconcile()
        async with runtime.lock:
            catalog = await asyncio.to_thread(runtime.catalog)
            current = runtime.packages.get(pid)
            if trial and not healthy:
                restored = bool(current and current["coreReady"] and pid not in runtime.errors
                                and current["identity"].package_sha256 == trial["previous"]["packageSha256"])
                status = "restored" if restored else "failed"
            elif healthy:
                status = "pending" if any(e.kind in ("frontend", "desktop", "sandbox-view")
                                          for e in manifest.entries) else "active"
            elif runtime.safe_mode or not runtime.ready or "restart required" in (failure or ""):
                status = "pending-restart"
            else:
                status = "failed"
        return {"revision": result["revision"], "catalog": catalog,
                "activation": {"status": status, "error": failure}}
