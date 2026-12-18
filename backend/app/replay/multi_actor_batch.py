"""Build several real command checkpoints without publishing before group commit."""

from .actor import ActorMutation
from .checkpoints import CHECKPOINT_SCHEMA_VERSION, CheckpointCodec, plan_checkpoint
from .commands import parse_command
from .errors import ReplayDomainError, ReplayErrorCode
from .timing import timed_to_thread


_TAPE_RESULT_CACHE_SIZE = 64
_PARALLEL_CHECKPOINT_BYTES = 64 * 1024
# Plan every tape checkpoint the writer may store as a delta (the same bound
# as checkpoint_delta.MIN_BYTES). An eager encode compresses the whole
# envelope on the event loop, and that wire is discarded whenever a delta is
# stored, which is 15 phases of every 16.
_MIN_PLAN_BYTES = 8 * 1024
_MAX_PLAN_BYTES = 2 * 1024 * 1024


async def handle_batch(actor, request):
    rollback = None
    staged = []
    checkpoints = []
    committed = False
    try:
        rollback = actor._capture_rollback()
        history = actor._command_history
        if actor._durable_command_lookup is not None:
            # Internal fast-forward commands almost never replay from memory.
            # SQLite remains authoritative for an evicted ID, including errors.
            limit = history._max_records
            if getattr(request.group, "terminal_only", False):
                limit = min(limit, _TAPE_RESULT_CACHE_SIZE)
            while history._records and len(history._records) + len(request.group.phases) > limit:
                history._records.pop(next(iter(history._records)))
        if len(history._records) + len(request.group.phases) > history._max_records:
            raise ReplayDomainError(ReplayErrorCode.SCAN_LIMIT_EXCEEDED, "batch exceeds command history capacity")
        if getattr(request.group, "prepared_tape", None):
            from .tape_acceleration import prepare_lane
            await prepare_lane(actor, request.group.phases)
        for phase in request.group.phases:
            endpoint = phase is request.group.phases[-1] or phase.tape_endpoint
            command = phase.commands[actor.session_id]
            if command.expected_revision != actor._revision:
                raise ReplayDomainError(ReplayErrorCode.REVISION_CONFLICT, "batch candidate revision changed")
            actor._command_history.ensure_capacity()
            previous = actor._component_state()
            previous_journal = list(actor._journal_entries)
            actor._begin_candidate(capture_source_events=False)
            projection_sequence = actor._sequence
            result = await actor._execute_command(command, parse_command(command), _group=phase)
            if getattr(request.group, "terminal_only", False):
                # Candidate-only market projections have no public sequence.
                # Source/event-chain positions remain exact in each checkpoint.
                actor._sequence = projection_sequence
                actor._pending_events.clear()
                if endpoint:
                    actor._emit_reset_snapshot("tape_cohort_batch_complete", mandatory=True,
                                               pending_checkpoints=len(checkpoints))
                result = actor._command_result(command.command_id, result.data)
            actor._command_log_offset += 1
            components = actor._component_state()
            payload = actor._checkpoint_payload(component_state=components, state_hash=result.state_hash)
            codec = actor._checkpoint_codec
            # The actor owns this phase and has not yielded since fetching
            # components. Reuse the exact bytes used to hash this revision.
            encoded = actor._component_state_encoding_cache
            keep_checkpoint = endpoint and actor._checkpoint_due(
                previous_cursor=checkpoints[-1][1].cursor if checkpoints else None
            )
            if phase.tape_summary and encoded is not None and type(codec) is CheckpointCodec:
                if (not keep_checkpoint and codec.schema_version == CHECKPOINT_SCHEMA_VERSION
                        and _MIN_PLAN_BYTES <= len(encoded) <= _MAX_PLAN_BYTES
                        and not actor._pending_history_frames):
                    checkpoint = plan_checkpoint(payload, encoded)
                elif len(phase.commands) > 1 and len(encoded) >= _PARALLEL_CHECKPOINT_BYTES:
                    # Only the detached envelope and immutable components
                    # cross threads. Compression can run alongside other lanes.
                    checkpoint = await timed_to_thread(
                        "tape_checkpoint", codec._encode, payload,
                        compress_small=True, component_bytes=encoded,
                    )
                else:
                    checkpoint = codec._encode(payload, compress_small=True, component_bytes=encoded)
            else:
                checkpoint = codec.encode(payload, compress_small=True)
            mutation = ActorMutation(
                kind="command", session_id=actor.session_id, command=command,
                result=result, error=None, checkpoint=checkpoint,
                session_state=actor._durable_state(component_state=components, state_hash=result.state_hash),
                events=tuple(e for e, _ in actor._pending_events), source_events=(),
                component_state={**components, "journal": list(actor._journal_entries)},
                previous_component_state={**previous, "journal": previous_journal},
                history_frames=tuple(actor._pending_history_frames),
            )
            staged.append((command, result, checkpoint, tuple(actor._pending_events)))
            if keep_checkpoint:
                checkpoints.append((checkpoint, result))
            # A prefix barrier permits more candidate construction only. Neither
            # stream events, command history nor checkpoint rings publish here.
            await phase.stage(mutation)
            actor._pending_events = None
            actor._pending_source_events = None
            actor._pending_history_frames = []
        # The last barrier is released only after all phases have committed.
        committed = True
        for command, result, checkpoint, events in staged:
            actor._command_history.record_success(command, result)
            # Prefix events were cleared above. Publish every original tape
            # endpoint in order, only once the entire transaction committed.
            for event, mandatory in events:
                actor._publish_event(event, mandatory=mandatory)
        actor._metrics["commands_accepted"] += len(staged)
        for checkpoint, result in checkpoints:
            actor._record_checkpoint(checkpoint, initial=False, committed_result=result)
        if not request.future.done():
            # The queued request is the prefix command. Its ACK must equal its
            # durable idempotency record; the coordinator owns the final reply.
            request.future.set_result(staged[0][1])
    except BaseException as error:
        try:
            if not committed and rollback is not None:
                actor._restore_rollback(rollback, force_paused=False)
        finally:
            if not request.future.done():
                request.future.set_exception(error)
    finally:
        staged.clear()
        actor._command_ack_latency.add(
            max(0.0, (actor._read_wall() - request.enqueued_wall) * 1000)
        )
