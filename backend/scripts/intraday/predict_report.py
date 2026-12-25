"""Signal-level distributions in basis points. Monthly clusters include all symbols."""

import json
import sys
from pathlib import Path

import polars as pl

from .history import universe
from .prediction import HORIZONS

C = pl.col
KEY = ["市场", "版本", "策略", "方向", "分钟"]
METRICS = {"gross": "毛", "edge": "超额", "net": "净"}


def data(root):
    assets = universe()
    if {p.stem for p in root.glob("*.parquet")} != set(assets):
        raise ValueError("标的未齐")
    frames = []
    for s, (sector, name, _) in assets.items():
        t = pl.read_parquet(root / (s + ".parquet"))
        if set(t["h"]) != set(HORIZONS):
            raise ValueError(s)
        frames.append(
            t.with_columns(
                pl.lit(s).alias("代码"),
                pl.lit(name).alias("名称"),
                pl.lit("ETF" if sector == "ETF" else "股票").alias("市场"),
            )
        )
    return (
        pl.concat(frames)
        .with_columns(
            C("mode").replace({"both": "原版", "combined": "优化"}).alias("版本"),
            C("kind").replace({"vwap_z": "回归", "vwap_pullback": "回踩"}).alias("策略"),
            C("side").replace({"buy": "B", "sell": "S"}).alias("方向"),
            C("h").alias("分钟"),
            C("date").dt.year().alias("年份"),
            C("date").dt.truncate("1mo").alias("month"),
        )
        .drop("mode", "kind", "side", "h", "qty")
    )


def dist(t, keys):
    return (
        t.group_by(keys)
        .agg(
            pl.len().alias("总点数"),
            C("net").count().alias("有效"),
            C("gross").mean().alias("毛均"),
            C("edge").mean().alias("超额均"),
            C("net").mean().alias("净均"),
            ((C("gross") > 0).mean() * 100).alias("方向胜率%"),
            ((C("net") > 0).mean() * 100).alias("净胜率%"),
            *[
                C("net").quantile(q / 100, interpolation="linear").alias(f"P{q}")
                for q in (5, 25, 50, 75, 95)
            ],
            C("filled").sum().alias("可成交"),
            C("net").filter(C("filled")).mean().alias("可成交净均"),
            C("edge").count().alias("对照数"),
        )
        .sort(keys)
    )


def inference(t, keys=KEY, threshold=3.7):
    summary = dist(t, keys)
    for col, title in METRICS.items():
        monthly = (
            t.filter(C(col).is_not_null())
            .group_by([*keys, "month"])
            .agg(C(col).sum().alias("total"), pl.len().alias("n"))
        )
        # Ratio estimator with calendar month as the independent unit.
        monthly = monthly.with_columns(
            (C("total").sum().over(keys) / C("n").sum().over(keys)).alias("mean")
        )
        se = monthly.group_by(keys).agg(
            (
                (C("total") - C("mean") * C("n")).pow(2).sum()
                * pl.len()
                / (pl.len() - 1).replace(0, None)
            )
            .sqrt()
            .truediv(C("n").cast(pl.Float64).sum())
            .alias("se"),
            pl.len().alias("months"),
        )
        summary = (
            summary.join(se, on=keys, how="left")
            .with_columns(
                (C(title + "均") - 1.96 * C("se")).alias(title + "下限"),
                (C(title + "均") + 1.96 * C("se")).alias(title + "上限"),
                ((C("months") >= 30) & (C(title + "均") > threshold * C("se"))).alias(
                    title + "稳健正"
                ),
            )
            .drop("months", "se")
        )
    return summary.sort(keys)


def main(root):
    t = data(root)
    signal = t.filter(C("scope") == "signal")
    tables = {
        "signals": inference(signal),
        "annual": dist(signal, [*KEY, "年份"]),
        "symbols": inference(signal, [*KEY, "代码", "名称"], 4.6),
        "overall": dist(signal, ["市场", "版本", "分钟"]),
        "orders": dist(t.filter(C("scope") != "signal"), ["scope", *KEY]),
        "same": dist(
            signal.filter(C("net").is_not_null().all().over("代码", "date", "版本", "start")), KEY
        ),
    }
    etf = signal.filter(
        (C("市场") == "ETF") & (C("版本") == "优化") & (C("策略") == "回踩") & (C("方向") == "B")
    )
    tables["etf_year"] = dist(etf, [*KEY, "代码", "名称", "年份"])
    tables["recent"] = inference(signal.filter(C("年份") >= 2022))
    tables["exclude"] = pl.concat(
        [
            dist(etf.filter(C("代码") != s), KEY).with_columns(pl.lit(s).alias("剔除"))
            for s in sorted(etf["代码"].unique())
        ]
    )
    tables["symbol_recent"] = dist(signal.filter(C("年份") >= 2022), [*KEY, "代码", "名称"])
    payload = {}
    for name, table in tables.items():
        table = table.with_columns(pl.selectors.float().round(4))
        table.write_csv(root / (name + ".csv"), include_bom=True)
        payload[name] = table.to_dicts()
    template = Path(__file__).with_name("prediction.html")
    if template.exists():
        (root / "index.html").write_text(
            template.read_text().replace(
                "__DATA__", json.dumps(payload, ensure_ascii=False, allow_nan=False)
            )
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
