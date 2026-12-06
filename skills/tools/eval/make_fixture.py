"""Write the synthetic CSV used by the import task: 2,000 BTCUSDT 1m bars, millisecond timestamps.

Usage: python3 skills/tools/eval/make_fixture.py [OUT]   (default: the run's work folder,
<SKILL_EVAL_DIR>/runs/<RUN_NAME>/work/fixture.csv, where run_task.py runs the client)
"""
import os
from pathlib import Path
import sys

REPO = Path(__file__).resolve().parents[3]
EVAL = Path(os.environ.get("SKILL_EVAL_DIR", REPO / "output/skill-eval"))
START_MS = 1_700_000_040_000


def rows(count=2000):
    yield "time,open,high,low,close,volume"
    for index in range(count):
        price = 100 + index % 20
        yield f"{START_MS + 60_000 * index},{price},{price + 2},{price - 1},{price + 1},100"


def main():
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else EVAL / "runs" / os.environ.get("RUN_NAME", "main") / "work/fixture.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(rows()) + "\n", encoding="utf-8")
    print(out)


if __name__ == "__main__":
    main()
