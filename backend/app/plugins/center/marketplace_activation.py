"""Single observed activation and compensation path for marketplace clients."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from app.plugins.legacy_v2.errors import PlatformInstallerBaseError
from app.plugins.lifecycle.predecessor import PredecessorError
from app.plugins.marketplace import MarketplaceError

from .marketplace_migration import export_marketplace_data


async def restore_marketplace_predecessor(
    platform, plugin_id, generation, revision
):
    marketplace = platform.marketplace
    runtime = marketplace.unified
    if plugin_id in runtime.packages or plugin_id in runtime.quarantined:
        raise MarketplaceError(
            "PLUGIN_MARKETPLACE_MIGRATION_STOP_REQUIRED",
            "unified runtime cleanup must complete before restoring the previous owner",
        )
    record = await asyncio.to_thread(
        marketplace.release_migration,
        plugin_id,
        generation,
        expected_revision=revision,
    )
    await platform.reconcile_plugin(plugin_id)
    # The restored v2 predecessor is listed again but never runs.
    return {"restoredVersion": record.version, "runtimeReady": False}


@asynccontextmanager
async def _cutover(marketplace, plugin_id):
    async with marketplace.cutover_lock:
        try:
            yield
        finally:
            await asyncio.to_thread(marketplace.auto.retire_stale, plugin_id)


async def observe_unified_release(platform, plugin_id, approval, *, automatic=None, automatic_version=None):
    marketplace = platform.marketplace
    async with _cutover(marketplace, plugin_id):
        if automatic is not None:
            await marketplace.auto.check_impact(plugin_id, automatic_version)
            await asyncio.to_thread(marketplace.auto.stage, plugin_id, automatic, approval)
        runtime = marketplace.unified
        # Staging verifies and copies an archive on a worker. A rule, view
        # or service may have been saved in the meantime. Commit under the
        # same owner lock as new references, without any download inside it.
        async with runtime.lock:
            if automatic is not None:
                await marketplace.auto.check_impact(plugin_id, automatic_version)
                await asyncio.to_thread(marketplace.auto.check_grant, plugin_id, automatic)
            activation = await asyncio.to_thread(
                marketplace.begin_unified_activation, plugin_id, approval
            )
        generation = activation["generation"]
        digest = approval["packageSha256"]
        migration = activation["migration"]
        health_error = None
        try:
            if migration is not None:
                await platform.reconcile_plugin(plugin_id)
                await asyncio.to_thread(
                    export_marketplace_data, marketplace, plugin_id, migration
                )
                marketplace.migration_ready.add(
                    (plugin_id, migration["generation"])
                )
            evidence = await runtime.observe_marketplace(
                plugin_id, digest, generation
            )
            detail = f"Host runtime health passed for {len(evidence)} entrypoint(s)"
        except Exception as exc:  # noqa: BLE001 -- any executor failure requires compensation
            health_error = exc
            evidence = []
            detail = str(exc) or type(exc).__name__
        observation = await asyncio.to_thread(
            marketplace.finish_unified_activation,
            plugin_id,
            generation,
            healthy=health_error is None,
            detail=detail,
        )
        if not observation["healthy"]:
            await runtime.reconcile()
            restored = runtime.packages.get(plugin_id)
            rollback = {
                "restoredVersion": observation["restoredVersion"],
                "runtimeReady": bool(
                    restored
                    and restored["coreReady"]
                    and restored["identity"].plugin_version
                    == observation["restoredVersion"]
                ),
            }
            if migration is not None:
                marketplace.migration_ready.discard(
                    (plugin_id, migration["generation"])
                )
                try:
                    rollback = await restore_marketplace_predecessor(
                        platform,
                        plugin_id,
                        migration["generation"],
                        (await asyncio.to_thread(runtime.store.snapshot))[
                            "revision"
                        ],
                    )
                except (
                    MarketplaceError,
                    PlatformInstallerBaseError,
                    PredecessorError,
                    OSError,
                ) as rollback_error:
                    rollback["recoveryBlocked"] = str(rollback_error)
            raise MarketplaceError(
                "PLUGIN_MARKETPLACE_HEALTH_ROLLBACK",
                "unified marketplace activation was rolled back",
                details={**rollback, "healthError": observation["detail"]},
                status_code=409,
            ) from health_error
        if automatic is not None:
            await asyncio.to_thread(marketplace.auto.advance, plugin_id, automatic, generation)
        return {
            "activation": activation,
            "observation": observation,
            "health": evidence,
        }
