import assert from "node:assert/strict";
import test from "node:test";
import {
  eventCsvExtra,
  eventResolveBatches,
  eventSymbolKey,
  parseEventCsvText,
  prepareEventCsv,
  suggestEventCsvMapping,
} from "./localAnalysisCsv.js";

test("event CSV parser supports BOM, quoted commas, and quoted newlines", () => {
  const document = parseEventCsvText(
    "\uFEFFtime,title,note\r\n"
    + "1704067200,Entry,\"first line, with comma\nsecond line\"\r\n",
  );

  assert.deepEqual(document.headers, ["time", "title", "note"]);
  assert.equal(document.rowCount, 1);
  assert.equal(document.preview[0]?.cells[2], "first line, with comma\nsecond line");
  assert.deepEqual(suggestEventCsvMapping(document.headers), {
    time: "time",
    symbol: null,
    price: null,
    kind: null,
    label: "title",
    note: "note",
    color: null,
  });
});

test("event CSV parser rejects text after a closing quote", () => {
  assert.throws(
    () => parseEventCsvText("time,title\n1704067200,\"entry\"oops\n"),
    /引号字段/,
  );
});

test("event CSV preparation is generic and retains every unmapped column", () => {
  const document = parseEventCsvText(
    "timestamp,price,type,title,model_score\n"
    + "1704067200,42000,entry,Model entry,0.83\n"
    + "1704067260,42100,rebalance,Custom event,0.51\n",
  );
  const mapping = {
    time: "timestamp",
    symbol: null,
    price: "price",
    kind: "type",
    label: "title",
    note: null,
    color: null,
  };
  const prepared = prepareEventCsv(document, mapping, "auto", "note", "BTCUSDT");

  assert.equal(prepared.rejected.length, 0);
  assert.equal(prepared.accepted[0]?.inputTimeMs, 1_704_067_200_000);
  assert.equal(prepared.accepted[0]?.draft.kind, "entry");
  assert.equal(eventCsvExtra(document, mapping, prepared.accepted[0]!).model_score, "0.83");
  assert.equal(prepared.accepted[1]?.draft.kind, "custom");
  assert.equal(eventCsvExtra(document, mapping, prepared.accepted[1]!).original_kind, "rebalance");
});

test("event CSV preparation rejects timezone guessing and invalid rows separately", () => {
  const document = parseEventCsvText(
    "time,price,color\n"
    + "2026-01-01T12:00:00,42,#22c55e\n"
    + "2026-01-01T12:00:00Z,bad,#22c55e\n"
    + "2026-01-01T12:00:00Z,42,green\n"
    + "2026-01-01T12:00:00+08:00,42,#22c55e\n",
  );
  const prepared = prepareEventCsv(document, {
    time: "time",
    symbol: null,
    price: "price",
    kind: null,
    label: null,
    note: null,
    color: "color",
  }, "iso", "signal", "BTCUSDT");

  assert.equal(prepared.accepted.length, 1);
  assert.equal(prepared.rejected.length, 3);
  assert.match(prepared.rejected[0]?.reason ?? "", /时区/);
  assert.match(prepared.rejected[1]?.reason ?? "", /价格/);
  assert.match(prepared.rejected[2]?.reason ?? "", /#RRGGBB/);
});

test("a symbol column keeps the dataset's rows and counts the others", () => {
  const document = parseEventCsvText(
    "股票代码,交易日期,score\n"
    + "600519.SH,2024-01-02,0.9\n"
    + "sz000858,2024-01-02,0.4\n"
    + "sh600519,2024-01-03,0.8\n"
    + ",2024-01-04,0.7\n"
    + "600519,2024-01-05,0.6\n",
  );
  const mapping = suggestEventCsvMapping(document.headers);
  assert.equal(mapping.symbol, "股票代码");
  assert.equal(mapping.time, "交易日期");
  const prepared = prepareEventCsv(document, mapping, "auto", "signal", "SH600519");
  assert.deepEqual(prepared.accepted.map((row) => row.inputTimeMs), [Date.UTC(2024, 0, 2), Date.UTC(2024, 0, 3)]);
  assert.equal(eventCsvExtra(document, mapping, prepared.accepted[0]!).score, "0.9");
  // Another stock and a bare code are other symbols; an empty symbol is a rejected row.
  assert.equal(prepared.otherSymbols, 2);
  assert.deepEqual(prepared.rejected.map((row) => row.rowNumber), [5]);
});

test("symbol keys ignore case and separators and read A-share exchange suffixes", () => {
  for (const value of ["600519.SH", "sh600519", "SH600519", " 600519.ss ", "ss600519"]) {
    assert.equal(eventSymbolKey(value), "SH600519");
  }
  assert.equal(eventSymbolKey(" btcusdt "), "BTCUSDT");
  // Separators stay for other symbols: these are different pairs.
  assert.notEqual(eventSymbolKey("USDT/USD"), eventSymbolKey("USD/TUSD"));
  assert.equal(eventSymbolKey("600519"), "600519");
});

test("plain dates are UTC dates and impossible dates are rejected", () => {
  const document = parseEventCsvText("time\n2024-01-02\n2024-02-29\n2024-02-30\n20240229\n1970-01-01\n");
  const mapping = { ...suggestEventCsvMapping(document.headers), time: "time" };
  const auto = prepareEventCsv(document, mapping, "auto", "note", "X");
  // Eight digits stay Unix seconds, as before; an impossible date and the epoch itself are rejected rows.
  assert.deepEqual(auto.accepted.map((row) => row.inputTimeMs), [Date.UTC(2024, 0, 2), Date.UTC(2024, 1, 29), 20_240_229_000]);
  assert.deepEqual(auto.rejected.map((row) => row.rowNumber), [4, 6]);
  assert.equal(prepareEventCsv(document, mapping, "iso", "note", "X").accepted.length, 2);
  assert.deepEqual(prepareEventCsv(document, mapping, "s", "note", "X").rejected.map((row) => row.rowNumber), [2, 3, 4, 6]);
});

test("a mapped column must be in the file", () => {
  const document = parseEventCsvText("symbol,time\nA,1704067200\nB,1704067200\n");
  const mapping = { ...suggestEventCsvMapping(document.headers), symbol: "ticker" };
  assert.throws(() => prepareEventCsv(document, mapping, "auto", "note", "A"), /ticker/);
});

test("rows for one dataset are resolved in backend-sized batches, not refused before matching", () => {
  const rows = Array.from({ length: 100_001 }, (_, index) => `A,${1_704_067_200 + index}`);
  const document = parseEventCsvText(`symbol,time\n${rows.join("\n")}\nB,1704067200\n`);
  const prepared = prepareEventCsv(document, suggestEventCsvMapping(document.headers), "auto", "note", "A");
  assert.equal(prepared.accepted.length, 100_001);
  assert.deepEqual(eventResolveBatches(prepared.accepted).map((batch) => batch.length), [50_000, 50_000, 1]);
});

test("a code column is not guessed as the symbol", () => {
  assert.equal(suggestEventCsvMapping(["time", "code"]).symbol, null);
  assert.equal(suggestEventCsvMapping(["time", "ts_code"]).symbol, "ts_code");
  assert.equal(suggestEventCsvMapping(["日期", "代码", "股票代码"]).symbol, "股票代码");
  assert.equal(suggestEventCsvMapping(["日期", "代码"]).symbol, null);
});

test("an event time column wins over a date-only column", () => {
  assert.equal(suggestEventCsvMapping(["trade_date", "event_time"]).time, "event_time");
  assert.equal(suggestEventCsvMapping(["交易日期", "时间"]).time, "时间");
  assert.equal(suggestEventCsvMapping(["trade_date", "score"]).time, "trade_date");
});
