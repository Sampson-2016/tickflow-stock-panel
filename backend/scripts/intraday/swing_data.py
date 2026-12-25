"""Public corporate action snapshots and local CN minute bars for offline research."""

import argparse
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .history import universe


def download(root, symbol):
    code, ex = symbol.lower().split(".")
    key = ex + code
    dest = root / (symbol + ".json")
    if dest.exists():
        return
    url = f"https://finance.sina.com.cn/realstock/company/{key}/qfq.js"
    for attempt in range(3):
        r = subprocess.run(["curl", "-fsSL", "--max-time", "18", url], capture_output=True)
        match = re.search(rb"var\s+" + key.encode() + rb"qfq\s*=\s*(\{[^\r\n]*?\]\})", r.stdout)
        if match:
            data = json.loads(match[1])
            if data["total"] == len(data["data"]) and data["data"]:
                dest.write_text(json.dumps(data["data"], indent=1))
                return
        time.sleep(attempt + 1)
    print("missing", symbol, r.returncode, flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("out", type=Path)
    args = p.parse_args()
    args.out.mkdir(exist_ok=True, parents=True)
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(lambda s: download(args.out, s), universe()))
    missing = [s for s in universe() if not (args.out / (s + ".json")).exists()]
    if missing:
        raise RuntimeError(missing)
    print(len(universe()))


if __name__ == "__main__":
    main()
