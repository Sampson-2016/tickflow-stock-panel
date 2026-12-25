"""Fetch the CSI 300 daily close series for the offline trend filter."""

import json
import subprocess
import sys
from pathlib import Path

import polars as pl


def download(dest):
    closes = {}
    for year in range(2009, 2027, 2):
        url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh000300,day,{year}-01-01,{year + 1}-12-31,640,qfq"
        payload = json.loads(
            subprocess.check_output(["curl", "-fsSL", "--retry", "2", "--max-time", "25", url])
        )
        rows = payload["data"]["sh000300"]["day"]
        if not rows or rows[0][0][:4] != str(year):
            raise ValueError(year)
        for day, _, close, *_ in rows:
            if day <= "2026-08-06":
                closes[day] = float(close)
    dest.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"date": list(closes), "close": list(closes.values())}).sort("date").write_csv(
        dest
    )
    print(len(closes), min(closes), max(closes))


if __name__ == "__main__":
    download(Path(sys.argv[1]))
