from decimal import Decimal, localcontext
import json
import sqlite3

import pytest

from app.replay.training.persistence.ledger import contract_ledger_summary


def add(db, seq, kind, delta, track="a", side="LONG", *, run="run"):
    metadata = {} if side is None else {"position_side": side}
    db.execute("INSERT INTO replay_training_contract_ledger VALUES(?,?,?,?,?,?,?,?)",
               (run, seq, track, kind, delta, json.dumps(metadata), f"hash-{seq}", "unused"))


@pytest.fixture
def ledger_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("""
        CREATE TABLE replay_training_contract_ledger(
            run_id TEXT, ledger_sequence INTEGER, track_id TEXT, kind TEXT,
            cash_delta TEXT, metadata_json TEXT, entry_hash TEXT, extra TEXT,
            PRIMARY KEY(run_id, ledger_sequence)
        )
    """)
    try:
        yield db
    finally:
        db.close()


def test_ledger_summary_counts_per_leg_and_adds_all_amounts_in_order(ledger_db):
    db = ledger_db
    add(db, 8, "LIQUIDATION_FEE", "-0.000000000000000001", "b", "SHORT")
    add(db, 1, "INITIAL_CAPITAL", "1000.000000000000000001", None, None)
    add(db, 3, "MARGIN_MUTATION", "0")
    add(db, 2, "TRADING_FEE", "-0.003456789012345678")
    add(db, 5, "FUNDING_SETTLEMENT", "-0.005", "a", "SHORT")
    add(db, 4, "POSITION_MUTATION", "0", "b", "SHORT")
    add(db, 6, "POSITION_ACCOUNTING_MUTATION", "0")
    add(db, 7, "FUNDING_SETTLEMENT", "0.006", "a", "LONG")
    add(db, 9, "TRANSFER", "5.50", "b", None)
    add(db, 10, "TRANSFER", "-3", None, "LONG")
    add(db, 11, "TRANSFER", "7", "b", 1)
    add(db, 1, "INITIAL_CAPITAL", "1000000", run="other")
    columns = set()

    def check(action, table, field, *_):
        if action == sqlite3.SQLITE_READ and table == "replay_training_contract_ledger":
            columns.add(field)
        return sqlite3.SQLITE_OK

    db.set_authorizer(check)
    summary = contract_ledger_summary(db, "run")
    assert "extra" not in columns
    assert summary.entries == 11
    assert summary.cash == Decimal("1009.497543210987654322")
    assert summary.funding == Decimal("0.001")
    assert summary.liquidation_fees == Decimal("0.000000000000000001")
    assert set(summary.by_leg) == {("a", "LONG"), ("a", "SHORT"), ("b", "SHORT")}
    a = summary.by_leg[("a", "LONG")]
    assert (a.entries, a.fees, a.mutations, a.last_sequence, a.last_hash) == (4, 1, 2, 7, "hash-7")
    b = summary.by_leg[("b", "SHORT")]
    assert (b.entries, b.fees, b.mutations, b.last_sequence, b.last_hash) == (2, 0, 1, 8, "hash-8")


def test_ledger_summary_is_transaction_local_and_preserves_decimal_order(ledger_db):
    db = ledger_db
    assert not contract_ledger_summary(db, "run").by_leg
    add(db, 1, "INITIAL_CAPITAL", "1e20")
    add(db, 3, "TRADING_FEE", "0.01")
    add(db, 2, "TRANSFER", "-1e20")
    db.commit()
    with localcontext() as context:
        context.prec = 12
        assert contract_ledger_summary(db, "run").cash == Decimal("0.01")
    add(db, 4, "FUNDING_SETTLEMENT", "-0.02")
    assert contract_ledger_summary(db, "run").by_leg[("a", "LONG")].last_sequence == 4
    db.rollback()
    assert contract_ledger_summary(db, "run").by_leg[("a", "LONG")].last_sequence == 3


@pytest.mark.parametrize("metadata", ["null", "1", "[]", '"LONG"'])
def test_ledger_summary_validates_metadata_even_without_a_leg(ledger_db, metadata):
    add(ledger_db, 1, "INITIAL_CAPITAL", "100", None, None)
    ledger_db.execute("UPDATE replay_training_contract_ledger SET metadata_json=?", (metadata,))
    with pytest.raises(TypeError, match="metadata is invalid"):
        contract_ledger_summary(ledger_db, "run")
