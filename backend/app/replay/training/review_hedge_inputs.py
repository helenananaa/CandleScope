"""Prepare selected review inputs outside connection-local persistence work."""

from __future__ import annotations

import json

from app.replay.canonical import canonical_json, canonical_sha256

from .errors import TrainingRunError
from .persistence.hedge_review_fork import input_snapshot, selected_inputs


async def _prepare_selected_inputs(manager, run_binding, event_id):
    """Rebuild legacy prefixes outside the writer, using committed receipts only."""
    from .control_rules import actual_event_time_ms, virtual_event_time_ms
    from .hedge_inputs import _projection

    run_id = run_binding["run_id"]

    def read(connection):
        frozen = selected_inputs(connection, run_id, event_id)
        if frozen is not None:
            return frozen, None
        event = connection.execute(
            "SELECT * FROM replay_review_timeline_event WHERE run_id=? AND event_id=?",
            (run_id, event_id),
        ).fetchone()
        from .review import ReviewRecorder
        historical = ReviewRecorder.decode_event_projection(connection, event=event)
        rows = {name: [dict(r) for r in connection.execute(
            f"SELECT * FROM {name} WHERE run_id=?", (run_id,),
        )] for name in (
            "replay_hedge_input_applied_event", "replay_hedge_track_public_applied_event",
            "replay_hedge_mark_span", "replay_hedge_track_input_admission",
        )}
        return input_snapshot(connection, run_id), (historical, rows)

    frozen, legacy = await manager.store.run_extension_read(read)
    if legacy is None:
        return frozen
    historical, rows = legacy
    virtual = historical["cursor"]["virtual_time_ms"]
    actual = actual_event_time_ms(run_binding, virtual)
    public, simulation = await manager.runtime_snapshot(run_id)
    def rebuild():
        selected_ids = {t["track_id"] for t in historical["tracks"] if t["state_hash"] is not None}
        frozen["track_bindings"] = [b for b in frozen["track_bindings"] if b["track_id"] in selected_ids]

        def reconstruct(old, events, initial, applied, track_id=None):
            events = tuple(events)
            spans = [s for s in rows["replay_hedge_mark_span"]
                     if old.get("source_kind") != "SIMULATION" and s["track_id"] == (track_id or "track-1")]
            later_admissions = [a for a in rows["replay_hedge_track_input_admission"]
                                if a["track_id"] == (track_id or "track-1") and a["admitted_virtual_time_ms"] > virtual]
            committed = {r["event_sequence"] for r in applied if r["applied_virtual_time_ms"] <= virtual}
            for e in events:
                if (e.event_time_ms <= actual and e.event_sequence <= old["last_event_sequence"]
                        and any(s["first_sequence"] <= e.event_sequence <= s["last_sequence"] for s in spans)
                        and not any(a["first_sequence"] <= e.event_sequence <= a["last_sequence"] for a in later_admissions)):
                    committed.add(e.event_sequence)
            last = max(committed, default=initial)
            last = max(initial, last)
            prefix = [e for e in events if e.event_sequence <= last]
            if not prefix or prefix[-1].event_time_ms > actual:
                raise TrainingRunError("REVIEW_HEDGE_INPUT_SNAPSHOT_UNAVAILABLE",
                                       "legacy review input prefix is unavailable", status_code=409)
            as_of = max(frozen["binding"]["bound_range_start_ms"], prefix[-1].event_time_ms)
            rebuilt = _projection(prefix, source_kind=old.get("source_kind", "PUBLIC"),
                                  actual_time_ms=as_of, virtual_time_ms=virtual_event_time_ms(run_binding, as_of))
            payload = {"schema_version": "replay.hedge-input-projection.v1" if track_id is None else "replay.hedge-track-public-projection.v1",
                       "last_event_sequence": rebuilt.last_event_sequence,
                       "as_of_actual_time_ms": rebuilt.as_of_actual_time_ms,
                       "as_of_virtual_time_ms": rebuilt.as_of_virtual_time_ms,
                       "state": dict(rebuilt.state), "input_chain_hash": rebuilt.input_chain_hash}
            if track_id is None:
                payload["source_kind"] = old["source_kind"]
            else:
                payload.update(run_id=run_id, track_id=track_id)
            return {**old, **{k: v for k, v in payload.items() if k not in {"schema_version", "state"}},
                    "state_json": canonical_json(payload["state"]), "component_hash": canonical_sha256(payload)}

        for index, old in enumerate(frozen["projections"]):
            kind = old["source_kind"]
            events = [e for e in public if e.track_id == "track-1"] if kind == "PUBLIC" else simulation
            initial = max((e.event_sequence for e in events if e.event_time_ms <= frozen["binding"]["bound_range_start_ms"]), default=0)
            applied = [r for r in rows["replay_hedge_input_applied_event"] if r["source_kind"] == kind]
            frozen["projections"][index] = reconstruct(old, events, initial, applied)
        projections = {p["track_id"]: p for p in frozen["track_projections"]}
        frozen["track_projections"] = [reconstruct(
            projections[b["track_id"]], [e for e in public if e.track_id == b["track_id"]],
            b["initial_event_sequence"] if b["initial_event_sequence"] is not None else max(
                (e.event_sequence for e in public if e.track_id == b["track_id"]
                 and e.event_time_ms <= b["bound_range_start_ms"]), default=0,
            ),
            [r for r in rows["replay_hedge_track_public_applied_event"] if r["track_id"] == b["track_id"]], b["track_id"],
        ) for b in frozen["track_bindings"]]
        return frozen

    return await manager.store.run_worker("review_fork_inputs", rebuild)


async def prepare_selected_inputs(manager, run_binding, event_id):
    from .control_rules import virtual_event_time_ms
    from .persistence.review_insurance import rebuild_funds
    from .review import ReviewRecorder

    frozen = await _prepare_selected_inputs(manager, run_binding, event_id)
    if frozen is None:
        return None
    run_id = run_binding["run_id"]

    def read(connection):
        event = connection.execute(
            "SELECT * FROM replay_review_timeline_event WHERE run_id=? AND event_id=?", (run_id, event_id),
        ).fetchone()
        historical = ReviewRecorder.decode_event_projection(connection, event=event)
        definitions = [dict(row) for row in connection.execute(
            "SELECT * FROM replay_training_insurance_fund WHERE run_id=? ORDER BY asset", (run_id,),
        )]
        if not definitions:
            # Old flat review forks omitted the untouched insurance wallet.
            # Its initial definition remains pinned by the simulation input.
            definitions = [dict(row) for row in connection.execute(
                "SELECT model_version,settlement_asset AS asset FROM replay_hedge_simulation_manifest "
                "WHERE manifest_id=?", (frozen["binding"]["simulation_manifest_id"],),
            )]
        postings = [dict(row) for row in connection.execute(
            "SELECT p.*,c.trigger_virtual_time_ms FROM replay_training_insurance_posting p "
            "JOIN replay_training_liquidation_case c USING(run_id,case_id) "
            "WHERE p.run_id=? ORDER BY p.asset,p.posting_sequence", (run_id,),
        )]
        live_inputs = {
            (row["track_id"], row["public_archive_id"]) for row in connection.execute(
                "SELECT track_id, public_archive_id FROM replay_hedge_track_public_binding WHERE run_id=?",
                (run_id,),
            )
        }
        detached = []
        for binding in frozen["track_bindings"]:
            track_id, archive_id = binding["track_id"], binding["public_archive_id"]
            if (track_id, archive_id) in live_inputs:
                continue
            archive = connection.execute(
                "SELECT * FROM replay_hedge_public_archive WHERE archive_id=? AND generation=? AND checksum_sha256=?",
                (archive_id, binding["public_generation"], binding["public_checksum_sha256"]),
            ).fetchone()
            if archive is None:
                raise TrainingRunError("REVIEW_HEDGE_INPUT_SNAPSHOT_UNAVAILABLE",
                                       "detached review track's pinned public archive is unavailable", status_code=409)
            spans = connection.execute(
                "SELECT first_sequence, last_sequence FROM replay_hedge_mark_span "
                "WHERE run_id=? AND track_id=? AND archive_id=? ORDER BY first_sequence", (run_id, track_id, archive_id),
            ).fetchall()
            detached.append((binding, archive, spans))
        return historical, definitions, postings, detached

    historical, definitions, postings, detached = await manager.store.run_extension_read(read)
    if detached:
        simulation_projection = next(row for row in frozen["projections"] if row["source_kind"] == "SIMULATION")
        adl_snapshots = json.loads(simulation_projection["state_json"])["adl_snapshots"]
        # The old detach cascaded the receipts, but the frame still pins the exact input prefix.
        projections = {row["track_id"]: row for row in frozen["track_projections"]}
        receipts = {}

        def rebuild_receipts(binding, events, spans, last):
            first = binding["initial_event_sequence"]
            if first is None:
                first = max((event.event_sequence for event in events
                             if event.event_time_ms <= binding["bound_range_start_ms"]), default=0)
            retained = iter(spans)
            span = next(retained, None)
            rebuilt = []
            for event in events[first:last]:
                sequence = event.event_sequence
                while span is not None and span["last_sequence"] < sequence:
                    span = next(retained, None)
                if span is not None and span["first_sequence"] <= sequence:
                    continue
                rebuilt.append({
                    "event_sequence": sequence, "event_time_ms": event.event_time_ms,
                    "event_phase": event.event_phase, "event_kind": event.event_kind,
                    "component_sequence": event.component_sequence, "source_event_hash": event.event_hash,
                    "applied_virtual_time_ms": virtual_event_time_ms(run_binding, event.event_time_ms),
                    "payload_json": canonical_json(event.payload),
                })
            return rebuilt

        for binding, archive, spans in detached:
            track_id = binding["track_id"]
            # The public prefix does not pin the supplemental cohort's admission time.
            if archive["symbol"] not in adl_snapshots:
                raise TrainingRunError("REVIEW_HEDGE_INPUT_SNAPSHOT_UNAVAILABLE",
                                       f"detached review track {track_id} has no recoverable ADL cohort", status_code=409)
            path = await manager._guard_catalog_row(archive, source_kind="PUBLIC")
            events = await manager._cached_verified_events(
                source_kind="PUBLIC", path=path, checksum_sha256=binding["public_checksum_sha256"], track_id=track_id,
            )
            receipts[track_id] = await manager.store.run_worker(
                "review_fork_detached_receipts", rebuild_receipts,
                binding, events, spans, projections[track_id]["last_event_sequence"],
            )
        frozen["detached_track_receipts"] = receipts
    _, simulation = await manager.runtime_snapshot(run_id)
    frozen["insurance_funds"] = await manager.store.run_worker("review_fork_insurance", lambda: rebuild_funds(
        run_binding=run_binding, frozen=frozen, projection=historical,
        definitions=definitions, postings=postings, simulation=simulation,
    ))
    return frozen
