"""Actual SDK/Pine IPC and durable journal lifecycle for explicitly owned ids.

Pine runs from the bundled unified package through ScriptRuntimeHost, as in the app.
"""
import sqlite3

import pytest

from app.plugins.host.errors import PlatformHostRemoteError
from app.plugins.lifecycle.pine import PINE_ID
from tests.test_runtime_owned_output import bars, request, counter
from tests.unified_pine_owner import UnifiedPine


def journal(path):
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
        return (db.execute('SELECT id FROM journal_sessions ORDER BY id').fetchall(),
                db.execute('SELECT sessions, bytes FROM journal_budget').fetchone(),
                db.execute('SELECT COUNT(*) FROM journal_operations').fetchone()[0])


@pytest.mark.anyio
async def test_release_deletes_one_owned_journal_and_bases_without_touching_another_chart(tmp_path):
    async with UnifiedPine(tmp_path/'released') as pine:
        host, path = pine.host, pine.journal
        await host.execute_batch(PINE_ID, request(bars(500), 'chart-a'))
        await host.execute_batch(PINE_ID, request(bars(50), 'chart-b'))
        old = await host.read_output(PINE_ID, 'chart-a')
        before = journal(path)
        assert before[1][0] == 2
        await host.release_stream(PINE_ID, 'chart-a')
        remaining = journal(path)
        assert remaining[0] == [('chart-b',)] and remaining[1][0] == 1
        assert 0 < remaining[1][1] < before[1][1]
        assert await host.read_output(PINE_ID, 'chart-a', expected=old.reference) is None
        assert counter((await host.read_output(PINE_ID, 'chart-b')).output) == 50
        await host.release_stream(PINE_ID, 'chart-a')
        assert journal(path) == remaining and pine.starts == 1
        result = await host.execute_batch(PINE_ID, request(bars(20), 'chart-a'))
        assert result.meta['sessionReset'] is True and result.meta['sessionRecovered'] is False
        assert counter(result.output) == 20
        await host.release_stream(PINE_ID, 'chart-a')
        await host.release_stream(PINE_ID, 'chart-b')
        assert journal(path) == ([], (0, 0), 0)


@pytest.mark.anyio
async def test_release_after_a_sidecar_replacement_removes_the_durable_orphan_without_executing(tmp_path):
    async with UnifiedPine(tmp_path/'orphan') as pine:
        host, path = pine.host, pine.journal
        await host.execute_batch(PINE_ID, request(bars(20), 'orphan'))
        await pine.reactivate()
        assert journal(path)[1][0] == 1
        assert await host.read_output(PINE_ID, 'orphan') is None
        calculations = host.exchanges['calculate']
        await host.release_stream(PINE_ID, 'orphan')
        assert host.exchanges['calculate'] == calculations and pine.starts == 2
        assert await host.read_output(PINE_ID, 'orphan') is None
        assert journal(path) == ([], (0, 0), 0)


@pytest.mark.anyio
async def test_durable_release_failure_preserves_the_journal_and_budget_until_exact_retry(tmp_path):
    async with UnifiedPine(tmp_path/'retry') as pine:
        host, path = pine.host, pine.journal
        await host.execute_batch(PINE_ID, request(bars(30), 'owned'))
        before = journal(path)
        with sqlite3.connect(path) as db:
            db.execute("CREATE TRIGGER block_release BEFORE DELETE ON journal_sessions BEGIN SELECT RAISE(ABORT, 'release blocked'); END")
        with pytest.raises(PlatformHostRemoteError, match='release blocked'):
            await host.release_stream(PINE_ID, 'owned')
        assert journal(path) == before
        with sqlite3.connect(path) as db:
            db.execute('DROP TRIGGER block_release')
        await host.release_stream(PINE_ID, 'owned')
        assert journal(path) == ([], (0, 0), 0)
        assert await host.read_output(PINE_ID, 'owned') is None
