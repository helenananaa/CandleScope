"""examples/indicators/assetfeed, run through the real runtime with a mocked API."""

import importlib.util
import io
import json
import sys
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "packages/candlescope-plugin-sdk/src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from candlescope_plugin_python_indicator.runtime import PythonIndicatorRuntime
from candlescope_plugin_sdk import (
    AnalyzeRequest,
    Bar,
    ExecuteBatchRequest,
    MarketContext,
)

_spec = importlib.util.spec_from_file_location(
    "assetfeed_make_indicator", ROOT / "examples/indicators/assetfeed/make_indicator.py"
)
example = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(example)

DAY = 86400
# Seven days ending the day before yesterday; all numbers are invented.
TODAY = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
DATES = [TODAY - timedelta(days=back) for back in range(8, 1, -1)]
STARTS = [int(date.timestamp()) for date in DATES]
MENTIONS = [120, 135, 90, 0, 150, 160, 170]
SENTIMENT = [55, 60, None, 48, 52, 58, None]
CONTEXT = MarketContext(exchange="binance", market_type="spot", symbol="BTCUSDT", interval="1h")


def reply(values):
    series = [{"date": d.strftime("%Y-%m-%d"), "value": v} for d, v in zip(DATES, values)]
    return io.BytesIO(json.dumps({"success": True, "data": {"series": series}}).encode())


def refusal(status, message, code=None):
    error = {"code": code, "message": message}
    body = io.BytesIO(json.dumps({"success": False, "error": error}).encode())
    return urllib.error.HTTPError(example.API_URL, status, "refused", {}, body)


@pytest.fixture
def api(monkeypatch):
    requests, replies = [], {"mentions": MENTIONS, "index": SENTIMENT}

    def fake_open(request):
        requests.append(request)
        answer = replies[parse_qs(urlsplit(request.full_url).query)["kind"][0]]
        if isinstance(answer, Exception):
            raise answer
        return reply(answer)

    monkeypatch.setattr(example, "open_url", fake_open)
    monkeypatch.setenv("ASSETFEED_API_KEY", "test-key")
    return requests, replies


def generate(tmp_path, kind):
    suffix = example.KINDS[kind][0]
    return (tmp_path / f"assetfeed_bitcoin_{suffix}.py").read_text(encoding="utf-8")


def run(source, times):
    runtime = PythonIndicatorRuntime()
    analysis = runtime.analyze(AnalyzeRequest(source=source, context=CONTEXT))
    assert analysis.ok, analysis.diagnostics
    bars = tuple(Bar(t, 1, 2, 1, 2, 10) for t in times)
    result = runtime.execute_batch(
        ExecuteBatchRequest(source=source, context=CONTEXT, bars=bars)
    )
    assert result.ok, result.diagnostics
    series = result.output.series[0]
    assert series.pane != "main"
    return [point.value for point in series.points]


def test_asks_for_seven_days_and_keeps_the_key_out_of_the_files(api, tmp_path):
    requests, _ = api
    assert example.main(["Bitcoin", "--out", str(tmp_path)]) == 0
    assert [parse_qs(urlsplit(r.full_url).query) for r in requests] == [
        {"class": ["crypto"], "identifier": ["bitcoin"], "kind": [kind], "days": ["7"]}
        for kind in ("mentions", "index")
    ]
    assert all(r.get_header("Authorization") == "Bearer test-key" for r in requests)
    assert all(r.full_url.startswith(example.API_URL + "?") for r in requests)
    for kind in example.KINDS:
        assert "test-key" not in generate(tmp_path, kind)


def test_a_bar_shows_the_previous_utc_day(api, tmp_path):
    example.main(["bitcoin", "--out", str(tmp_path)])
    # First and last hour of each of the nine days after the first data day.
    times = [start + offset for start in STARTS + [STARTS[-1] + DAY, STARTS[-1] + 2 * DAY]
             for offset in (0, 23 * 3600)]
    values = run(generate(tmp_path, "mentions"), times)
    expected = [None, *MENTIONS, None]
    assert values == [value for value in expected for _ in range(2)]


def test_a_shorter_prefix_gives_the_same_values_and_no_running_day(api, tmp_path):
    example.main(["bitcoin", "--out", str(tmp_path)])
    source = generate(tmp_path, "mentions")
    times = [STARTS[0] + hour * 3600 for hour in range(8 * 24)]
    full = run(source, times)
    for clock in (1, 24, 25, 100):
        assert run(source, times[:clock]) == full[:clock]
    for opened, value in zip(times, full):
        day = opened - opened % DAY - DAY
        assert value == (MENTIONS[STARTS.index(day)] if day in STARTS else None)


def test_old_days_stay_filled_on_a_chart_longer_than_3000_bars(api, tmp_path):
    example.main(["bitcoin", "--out", str(tmp_path)])
    # 1m candles from the first bar that shows a number: 7200 bars in five days.
    times = [STARTS[0] + DAY + minute * 60 for minute in range(5 * 24 * 60)]
    values = run(generate(tmp_path, "mentions"), times)
    assert values[0] == MENTIONS[0]
    assert None not in values


@pytest.mark.parametrize("status, code", [(429, "credits_exhausted"), (500, "server_error")])
def test_refusal_on_the_second_request_leaves_both_files_as_they_were(api, tmp_path, status, code):
    _, replies = api
    assert example.main(["bitcoin", "--out", str(tmp_path)]) == 0
    before = {kind: generate(tmp_path, kind) for kind in example.KINDS}
    replies["mentions"] = [1] * 7
    replies["index"] = refusal(status, "Request refused", code)
    assert example.main(["bitcoin", "--out", str(tmp_path)]) == 1
    assert {kind: generate(tmp_path, kind) for kind in example.KINDS} == before


def test_null_sentiment_is_a_gap_and_real_zero_stays_zero(api, tmp_path):
    example.main(["bitcoin", "--out", str(tmp_path)])
    daily_bars = [start + DAY for start in STARTS]
    assert run(generate(tmp_path, "index"), daily_bars) == SENTIMENT
    assert run(generate(tmp_path, "mentions"), daily_bars)[3] == 0


def test_kind_without_data_is_skipped(api, tmp_path):
    _, replies = api
    replies["index"] = refusal(422, "No sentiment for this asset")
    assert example.main(["bitcoin", "--out", str(tmp_path)]) == 0
    assert [p.name for p in tmp_path.iterdir()] == ["assetfeed_bitcoin_mentions.py"]


def test_all_null_writes_nothing(api, tmp_path):
    _, replies = api
    replies["mentions"] = replies["index"] = [None] * 7
    assert example.main(["bitcoin", "--out", str(tmp_path)]) == 1
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "status, code, expected",
    [
        (401, "invalid_api_key", "AssetFeed: the API key was not accepted."),
        (403, "tier_restricted", "AssetFeed: this key does not include 7 days. Use 7 or fewer."),
        (429, "credits_exhausted", "AssetFeed: this key has no requests left for now."),
        (500, "server_error", "500: Request refused"),
    ],
)
def test_refusal_stops_with_a_clear_message(api, tmp_path, capsys, status, code, expected):
    requests, replies = api
    replies["mentions"] = refusal(status, "Request refused", code)
    assert example.main(["bitcoin", "--out", str(tmp_path)]) == 1
    assert expected in capsys.readouterr().err
    assert len(requests) == 1 and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "extra, variable, sent", [(["--days", "30"], None, "30"), ([], "14", "14")]
)
def test_days_can_be_raised(api, tmp_path, monkeypatch, extra, variable, sent):
    requests, _ = api
    if variable:
        monkeypatch.setenv("ASSETFEED_DAYS", variable)
    assert example.main(["bitcoin", "--out", str(tmp_path), *extra]) == 0
    assert {parse_qs(urlsplit(r.full_url).query)["days"][0] for r in requests} == {sent}


def test_missing_key_sends_nothing(api, tmp_path, monkeypatch):
    requests, _ = api
    monkeypatch.delenv("ASSETFEED_API_KEY")
    assert example.main(["bitcoin", "--out", str(tmp_path)]) == 1
    assert requests == []
