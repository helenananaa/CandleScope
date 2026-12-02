import assert from "node:assert/strict";
import test from "node:test";

import { LocalDataApiError } from "../../local-data/localDataApi.js";
import {
  batchPollFailedBriefly, batchTimeSpan, formatBatchBytes, matchBatchSymbols, parquetBatchFiles, revisedByBatch,
} from "../researchParquetBatchModel.js";

function file(name: string, path = ""): File {
  const item = new File(["x"], name);
  if (path) Object.defineProperty(item, "webkitRelativePath", { value: path });
  return item;
}

test("a folder pick keeps only .parquet files, by path", () => {
  const picked = parquetBatchFiles([
    file("part-000.parquet", "daily/year=2001/part-000.parquet"),
    file("README.md", "daily/README.md"),
    file("part-000.parquet", "daily/year=1999/part-000.parquet"),
    file("PART.PARQUET"),
  ]);
  assert.deepEqual(picked.map((item) => item.name), [
    "daily/year=1999/part-000.parquet", "daily/year=2001/part-000.parquet", "PART.PARQUET",
  ]);
});

test("a pasted list matches scanned symbols the way event files do", () => {
  const symbols = ["sh600519", "sz000001", "BTCUSDT"].map((symbol) => ({ symbol, rows: 1, first: null, last: null }));
  const matched = matchBatchSymbols("600519.SH, SZ000001；sz000001\nbtcusdt BTC-USDT 300750.SZ", symbols);
  assert.deepEqual(matched.symbols, ["BTCUSDT", "sh600519", "sz000001"]);
  assert.deepEqual(matched.unknown, ["BTC-USDT", "300750.SZ"]);
  assert.deepEqual(matchBatchSymbols("  ", symbols), { symbols: [], unknown: [] });
});

test("an exact scanned name wins, and an alias that fits two symbols is not guessed", () => {
  const symbols = ["600519.SH", "SH600519"].map((symbol) => ({ symbol, rows: 1, first: null, last: null }));
  assert.deepEqual(matchBatchSymbols("600519.sh", symbols), { symbols: ["600519.SH"], unknown: [] });
  assert.deepEqual(matchBatchSymbols("sh600519", symbols), { symbols: ["SH600519"], unknown: [] });
  assert.deepEqual(matchBatchSymbols("600519_SH", symbols), { symbols: [], unknown: ["600519_SH"] });
});

test("a scanned name with spaces is found whole; other spaces separate names", () => {
  const symbols = ["S&P 500", "AAPL", "MSFT"].map((symbol) => ({ symbol, rows: 1, first: null, last: null }));
  assert.deepEqual(matchBatchSymbols("s&p 500, AAPL MSFT\n", symbols), { symbols: ["AAPL", "MSFT", "S&P 500"], unknown: [] });
});

test("only a page on the newest revision follows a batch to the next one", () => {
  const at = (dataset_id: string, data_epoch: string) => ({ dataset_id, data_epoch });
  const before = [at("a", "a2"), at("b", "b1")];
  const after = [at("a", "a3"), at("b", "b1"), at("c", "c1")];
  assert.deepEqual(revisedByBatch({ datasetId: "a", dataEpoch: "a2" }, before, after), at("a", "a3"));
  assert.equal(revisedByBatch({ datasetId: "a", dataEpoch: "a1" }, before, after), null);
  assert.equal(revisedByBatch({ datasetId: "b", dataEpoch: "b1" }, before, after), null);
  assert.equal(revisedByBatch({ datasetId: "a", dataEpoch: "a2" }, before, []), null);
});

test("the time span covers every symbol and skips missing times", () => {
  assert.deepEqual(batchTimeSpan([
    { symbol: "a", rows: 1, first: "2001-01-02", last: "2020-12-31" },
    { symbol: "b", rows: 0, first: null, last: null },
    { symbol: "c", rows: 1, first: "1993-05-03", last: "2026-11-20" },
  ]), { first: "1993-05-03", last: "2026-11-20" });
  assert.deepEqual(batchTimeSpan([
    { symbol: "a", rows: 1, first: "999993600", last: "999993600" },
    { symbol: "b", rows: 1, first: "1000080000", last: "1000080000" },
  ]), { first: "999993600", last: "1000080000" });
  assert.deepEqual(batchTimeSpan([]), { first: null, last: null });
});

test("a dropped or failing status request is repeated, a refused one is not", () => {
  assert.equal(batchPollFailedBriefly(new TypeError("Failed to fetch")), true);
  assert.equal(batchPollFailedBriefly(new LocalDataApiError("down", 503, null)), true);
  assert.equal(batchPollFailedBriefly(new LocalDataApiError("gone", 404, "job_not_found")), false);
});

test("batch sizes read in KB, MB and GB", () => {
  assert.equal(formatBatchBytes(10), "1 KB");
  assert.equal(formatBatchBytes(440 * 1024), "440 KB");
  assert.equal(formatBatchBytes(1.5 * 1024 * 1024), "1.5 MB");
  assert.equal(formatBatchBytes(2.25 * 1024 ** 3), "2.25 GB");
});
