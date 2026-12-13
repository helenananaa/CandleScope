"""Display-bar steps must follow the source calendar even on a blind clock."""
from datetime import datetime

import pytest

from app.replay.training.control import aligned_step_target_ms, source_aligned_step_target_ms


@pytest.mark.parametrize("midnight,hours", [
    ("2024-03-10T05:00:00Z", 23),
    ("2024-11-03T04:00:00Z", 25),
])
@pytest.mark.parametrize("blind", [False, True])
def test_display_step_across_new_york_clock_change(midnight, hours, blind):
    start = int(datetime.fromisoformat(midnight).timestamp()) * 1000
    hour = 3_600_000
    offset = -1000 * 24 * hour if blind else 0

    def advance(cursor, count):
        options = dict(
            current_virtual_time_ms=cursor + offset,
            base_interval="1h", step_interval="1d~c1~America/New_York", count=count,
        )
        if not blind:
            return aligned_step_target_ms(**options)
        return source_aligned_step_target_ms(
            **options,
            actual_replay_start_ms=start - 48 * hour,
            public_replay_start_ms=start - 48 * hour + offset,
            source_bucket_anchor_ms=None,
        )

    close = start + hours * hour - 1
    assert advance(start - 1, 1) == close + offset
    assert advance(start + hour, 1) == close + offset
    assert advance(start - 1, 2) == close + 24 * hour + offset
    assert advance(close, 1) == close + 24 * hour + offset
