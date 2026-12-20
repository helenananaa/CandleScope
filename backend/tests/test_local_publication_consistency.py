"""Keep user-selected dataset identities and exported projects consistent during writes."""
from dataclasses import replace
import json
import zipfile

import pytest

from app.local_data.service import LocalDatasetError, LocalDatasetService, LocalImportOptions
from app.local_data.user_market_trades import UserMarketTradeOptions
from tests.test_user_market_trades import START, END, fixture


def candles(tmp_path):
    path = tmp_path / "bars.csv"
    path.write_text("time,open,high,low,close,volume\n1704067200000,100,102,99,101,10\n")
    options = LocalImportOptions(name="bars", symbol="TEST", interval="1m")
    service = LocalDatasetService(tmp_path / "local")
    original = service.import_csv(path, options)
    path.write_text(path.read_text().replace(",101,", ",102,"))
    return service, original, path, replace(options, dataset_id=original["dataset_id"])


def test_queued_revision_cannot_reuse_an_id_moved_to_trash_before_parsing(tmp_path):
    service, original, path, options = candles(tmp_path)
    entry = service.trash_dataset(original["dataset_id"])
    with pytest.raises(LocalDatasetError) as exc:
        service.import_csv(path, options)
    assert exc.value.code == "dataset_not_found"
    assert service.restore_trash(entry["trash_id"])["data_epoch"] == original["data_epoch"]


def test_market_trade_revision_never_resurrects_a_trashed_dataset(tmp_path, monkeypatch):
    service = LocalDatasetService(tmp_path / "local")
    path = tmp_path / "trades.csv"
    options = UserMarketTradeOptions("fixture", "ETHUSDC", "ETH", "USDC", "ms", START, END, "MARKET_AGG_TRADE")
    path.write_text(fixture())
    original = service.import_user_market_trades(path, options)
    dataset_id = original["dataset_id"]
    path.write_text(fixture(1100))
    publish = service._publish

    def trash_before_publish(*args, **kwargs):
        service.trash_dataset(dataset_id)
        return publish(*args, **kwargs)

    monkeypatch.setattr(service, "_publish", trash_before_publish)
    with pytest.raises(LocalDatasetError) as exc:
        service.import_user_market_trades(path, replace(options, dataset_id=dataset_id))
    assert exc.value.code == "dataset_not_found"
    reopened = LocalDatasetService(service.root)
    assert reopened.list_datasets() == []
    entry, = reopened.list_trash()
    assert reopened.restore_trash(entry["trash_id"])["data_epoch"] == original["data_epoch"]


def test_export_pins_current_and_library_before_new_revision_is_published(tmp_path, monkeypatch):
    service, original, path, options = candles(tmp_path)
    dataset_id = original["dataset_id"]
    open_archive = zipfile.ZipFile.__init__

    def publish_before_archive(self, file, mode="r", *args, **kwargs):
        if mode == "w":
            service.import_csv(path, options)
            service.update_library_metadata(dataset_id, name="renamed")
        open_archive(self, file, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "__init__", publish_before_archive)
    package = service.export_project_package(dataset_id, data_epoch=original["data_epoch"], client_state={"test": 1})
    assert service.get_manifest(dataset_id)["data_epoch"] != original["data_epoch"]
    restored = LocalDatasetService(tmp_path / "out")
    restored.import_project_package(package)
    actual = restored.get_manifest(dataset_id)
    assert actual["data_epoch"] == original["data_epoch"]
    assert actual["name"] == original["name"]
    with zipfile.ZipFile(package) as archive:
        assert json.loads(archive.read("dataset/current.json"))["data_epoch"] == original["data_epoch"]


@pytest.mark.parametrize("kind", ["contract", "host"])
def test_other_revision_writers_respect_trash_at_commit(tmp_path, monkeypatch, kind):
    if kind == "contract":
        from tests.test_backtest_contract_history_m3 import _bundle, _dataset, _write_json
        service, original = _dataset(tmp_path)
        bundle = _write_json(tmp_path / "contract.json", _bundle())

        def revise():
            service.import_contract_history(bundle, dataset_id=original["dataset_id"], data_epoch=original["data_epoch"])
    else:
        service = LocalDatasetService(tmp_path / "local")
        args = dict(dataset_id="local-" + "1" * 32, name="sample", exchange="binance", market_type="spot",
                    symbol="TEST", interval="1m", chart_context_hash="sha256:fixture")
        row = dict(open_time_ms=START, open="1", high="2", low="1", close="1", volume="1")
        original = service.freeze_host_bars([row], **args)

        def revise():
            service.freeze_host_bars([{**row, "close": "2"}], **args)

    publish = service._publish

    def move_before_commit(*args, **kwargs):
        service.trash_dataset(original["dataset_id"])
        return publish(*args, **kwargs)

    monkeypatch.setattr(service, "_publish", move_before_commit)
    with pytest.raises(LocalDatasetError) as exc:
        revise()
    assert exc.value.code == "dataset_not_found"
    entry, = service.list_trash()
    assert service.restore_trash(entry["trash_id"])["data_epoch"] == original["data_epoch"]


def test_export_removed_revision_leaves_no_partial_package(tmp_path, monkeypatch):
    service, original, _, _ = candles(tmp_path)
    open_archive = zipfile.ZipFile.__init__

    def move_before_archive(self, *args, **kwargs):
        service.trash_dataset(original["dataset_id"])
        open_archive(self, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "__init__", move_before_archive)
    with pytest.raises(LocalDatasetError) as exc:
        service.export_project_package(original["dataset_id"], data_epoch=original["data_epoch"], client_state={})
    assert exc.value.code == "dataset_not_found"
    assert not list((service.root / ".exports").iterdir())
