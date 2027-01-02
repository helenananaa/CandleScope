"""Adapt a revealed training prefix to a bounded, host-only projection."""
from __future__ import annotations

import asyncio

from app.replay.training.errors import TrainingRunError
from app.replay.training.release_window import ReleaseWindow

from .contract import ExtensionError, _clock

MAX_POINTS = 4096


async def released_window(window, training, first_ms: int, last_ms: int):
    try:
        return await window.check(training, first_open_ms=first_ms, last_open_ms=last_ms)
    except TrainingRunError as exc:
        raise ExtensionError("CLOCK_HIDDEN" if exc.code == "HISTORY_CLOCK_HIDDEN"
                             else "REPLAY_CHANGED") from exc


async def replay_values(extensions, training, body: dict) -> dict:
    labels = {"runId", "sessionId", "trackId", "dataEpoch", "snapshotId", "approvalId"}
    if (training is None or set(body) != labels | {"cursorMs", "sourceSequence", "market", "opensMs"}
            or not all(isinstance(body[k], str) and 0 < len(body[k]) <= 160 for k in labels)
            or not _clock(body["cursorMs"]) or not _clock(body["sourceSequence"])):
        raise ExtensionError("INVALID_REPLAY")
    market, opens = body["market"], body["opensMs"]
    if (not isinstance(market, dict) or set(market) != {"exchange", "marketType", "symbol"}
            or not all(isinstance(v, str) and 0 < len(v) <= 80 for v in market.values())
            or not isinstance(opens, list) or not 1 <= len(opens) <= MAX_POINTS
            or not all(_clock(t) for t in opens) or any(x >= y for x, y in zip(opens, opens[1:]))):
        raise ExtensionError("INVALID_REPLAY")
    window = ReleaseWindow(body["runId"], body["sessionId"], body["trackId"], body["dataEpoch"],
                           market["exchange"], market["marketType"], market["symbol"],
                           body["cursorMs"], body["sourceSequence"])

    async def authorize():
        snapshot = await extensions.activation_snapshot()
        revision, offset = await released_window(window, training, opens[0], opens[-1])
        # Authorize the same activation and archive on both sides of the read.
        signal = extensions.prepare(
            body["snapshotId"], market, opens[0] + offset, opens[-1] + offset,
            approval=body["approvalId"], snapshot=snapshot,
        )
        return revision, offset, signal

    revision, offset, signal = await authorize()
    points = []
    for i, timestamp in enumerate(opens):
        if i and i % 512 == 0:
            await asyncio.sleep(0)
        reading = signal.timeline.at(timestamp + offset, window.cursor_ms + offset)
        points.append([reading.state, reading.value])
    # An advancing cursor may keep an already authorized prefix. Rewind,
    # changed track, loss of authorization or a replaced archive cannot.
    latest, new_offset, active = await authorize()
    if latest < revision or active is not signal or new_offset != offset:
        raise ExtensionError("REPLAY_CHANGED")
    return {**{k: body[k] for k in (*labels, "cursorMs", "sourceSequence")},
            "revision": revision, "points": points}
