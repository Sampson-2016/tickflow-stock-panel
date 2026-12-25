"""Reprice frozen VWAP alerts in bp per leg. No production settings are changed."""

import argparse
import json
import os
import tempfile
from pathlib import Path

import numpy as np
import polars as pl

from app.services.free_realtime.vwap_risk import Replay

from .history import load, universe
from .predict_report import KEY, C
from .prediction import returns

GRID = (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0)
FOCUS = "159915.SZ"


def config(symbol, included):
    return Replay(
        asset="etf" if universe()[symbol][0] == "ETF" else "stock",
        qty=100,
        inventory=100,
        all_in=included,
    )


def coefficients(symbol, gross, sign, included):
    """Proportional fees make net return affine in symmetric adverse slippage."""
    cfg = config(symbol, included)
    target = 1 + sign * gross / 10000

    def price(slip):
        return returns(symbol, cfg.model_copy(update={"slippage": slip}), 1.0, target, sign)[1]

    zero = price(0.0)
    return zero, zero - price(1.0)


def read(root):
    items = []
    for s, (sector, name, _) in universe().items():
        t = pl.read_parquet(root / f"{s}.parquet").filter(
            (C("scope") == "signal") & C("gross").is_not_null()
        )
        sign = np.where(t["side"].to_numpy() == "buy", 1, -1)
        old, slope = coefficients(s, t["gross"].to_numpy(), sign, False)
        np.testing.assert_allclose(old - 2 * slope, t["net"].to_numpy(), atol=1e-7, rtol=0)
        zero, slope = coefficients(s, t["gross"].to_numpy(), sign, True)
        items.append(
            t.select(
                "date",
                "mode",
                "kind",
                "side",
                "h",
                "gross",
                pl.Series("zero", zero),
                pl.Series("slope", slope),
                pl.lit(s).alias("代码"),
                pl.lit(name).alias("名称"),
                pl.lit("ETF" if sector == "ETF" else "股票").alias("市场"),
            )
        )
    return (
        pl.concat(items)
        .with_columns(
            C("mode").replace({"both": "原版", "combined": "优化"}).alias("版本"),
            C("kind").replace({"vwap_z": "回归", "vwap_pullback": "回踩"}).alias("策略"),
            C("side").replace({"buy": "B", "sell": "S"}).alias("方向"),
            C("h").alias("分钟"),
        )
        .drop("mode", "kind", "side", "h")
    )


def summary(t, keys):
    a, b = C("zero"), C("slope")
    grouped = t.group_by(keys).agg(
        pl.len().alias("样本"),
        C("gross").mean().alias("毛均"),
        a.mean().alias("零滑点净均"),
        b.mean().alias("斜率"),
        *[((a - slip * b) > 1e-8).mean().mul(100).alias(f"胜{slip:g}") for slip in GRID],
    )
    grouped = grouped.with_columns(
        (C("零滑点净均") / C("斜率")).alias("平衡点"),
        *[(C("零滑点净均") - slip * C("斜率")).alias(f"净{slip:g}") for slip in GRID],
    )
    # Residuals by calendar month are affine too. Keep their covariance.
    monthly = t.group_by(*keys, C("date").dt.truncate("1mo")).agg(
        a.sum().alias("sum_a"), b.sum().alias("sum_b"), pl.len().alias("n")
    )
    monthly = monthly.join(grouped.select(*keys, "零滑点净均", "斜率"), on=keys).with_columns(
        (C("sum_a") - C("n") * C("零滑点净均")).alias("ra"),
        (C("sum_b") - C("n") * C("斜率")).alias("rb"),
    )
    uncertainty = monthly.group_by(keys).agg(
        pl.len().alias("月份"),
        *[(C("ra") - x * C("rb")).pow(2).sum().alias(f"残差{x:g}") for x in GRID],
    )
    joined = grouped.join(uncertainty, on=keys)
    correction = (C("月份") / (C("月份").cast(pl.Float64) - 1).replace(0, None)).sqrt() / C("样本")
    return (
        joined.with_columns(
            *[(C(f"残差{x:g}").sqrt() * correction).alias(f"误差{x:g}") for x in GRID]
        )
        .drop([f"残差{x:g}" for x in GRID])
        .sort(keys)
    )


def breadth(symbols):
    rows = []
    for (market,), t in symbols.partition_by("市场", as_dict=True).items():
        for slip in GRID:
            net = C(f"净{slip:g}")
            pos = t.filter(net > 0)
            robust = t.filter((C("月份") >= 30) & (net > 4.6 * C(f"误差{slip:g}")))
            rows.append(
                {
                    "市场": market,
                    "滑点": slip,
                    "组合数": len(t),
                    "正均值": len(pos),
                    "涉及标的": pos["代码"].n_unique(),
                    "通过严格筛选": len(robust),
                }
            )
    return pl.DataFrame(rows)


def stats(net, dates):
    months = dates.astype("datetime64[M]")
    years = dates.astype("datetime64[Y]")
    mean = net.mean()
    _, ids = np.unique(months, return_inverse=True)
    cluster = np.bincount(ids, weights=net - mean)
    se = np.linalg.norm(cluster) * np.sqrt(len(cluster) / (len(cluster) - 1)) / len(net)
    annual = np.array([net[years == y].mean() for y in np.unique(years)])
    recent = net[years >= np.datetime64("2022")]
    return {
        "样本": len(net),
        "净均": mean,
        "中位": np.median(net),
        "净胜率": 100 * (net > 1e-8).mean(),
        "P05": np.percentile(net, 5),
        "P95": np.percentile(net, 95),
        "下限": mean - 1.96 * se,
        "上限": mean + 1.96 * se,
        "严格下限": mean - 4.6 * se,
        "近期": recent.mean(),
        "盈利年": int((annual > 0).sum()),
        "年数": len(annual),
        "最差年": annual.min(),
    }


def threshold(a, b, dates, field):
    def passes(x):
        m = stats(a - x * b, dates)
        if field == "联合":
            return (
                min(m[k] for k in ("下限", "中位", "近期")) > 0 and m["盈利年"] >= 0.75 * m["年数"]
            )
        return m[field] > 0

    if not passes(0):
        return None
    lo, hi = 0.0, 100.0
    for _ in range(25):
        mid = (lo + hi) / 2
        if passes(mid):
            lo = mid
        else:
            hi = mid
    return lo


def focus(prior, root):
    t = pl.read_parquet(prior / f"{FOCUS}.parquet").filter(
        (C("mode") == "combined")
        & (C("kind") == "vwap_pullback")
        & (C("side") == "buy")
        & C("gross").is_not_null()
    )
    days, fields, valid, _ = load(root, FOCUS)
    opens, vol = fields[0], fields[4]
    detail, limits, stress, annual = [], [], [], []
    for (scope, h), g in t.partition_by("scope", "h", as_dict=True).items():
        dates = g["date"].to_numpy()
        j = np.searchsorted(days, dates)
        np.testing.assert_array_equal(days[j], dates)
        i = g["start"].to_numpy()
        p, q = opens[j, i], opens[j, i + h]
        np.testing.assert_allclose((q - p) / p * 10000, g["gross"].to_numpy(), atol=1e-7)
        cfg = config(FOCUS, True)
        meta = {"口径": scope, "分钟": h}
        a, b = coefficients(FOCUS, g["gross"].to_numpy(), 1, True)
        limits.append(
            {
                **meta,
                **{
                    k: threshold(a, b, dates, k)
                    for k in ("净均", "下限", "中位", "近期", "最差年", "严格下限", "联合")
                },
            }
        )
        for x in GRID:
            detail.append({**meta, "滑点": x, **stats(a - x * b, dates)})
        if scope != "signal":
            continue
        years = dates.astype("datetime64[Y]")
        for y in np.unique(years):
            mask = years == y
            annual.append(
                {
                    **meta,
                    "年份": str(y),
                    "样本": int(mask.sum()),
                    "平衡点": a[mask].mean() / b[mask].mean(),
                    **{f"净{x:g}": (a[mask] - x * b[mask]).mean() for x in GRID},
                }
            )
        for delay in (0, 1):
            k = i + delay
            end = np.minimum(k + h, 239)
            px = opens[j, k]
            target = opens[j, end]
            lot = np.floor(50000 / px / 100) * 100
            ok = (k + h < 240) & valid[j, k] & valid[j, end]
            liquid = ok & (vol[j, k - 1] * 0.05 >= lot) & (vol[j, k] >= lot) & (vol[j, end] >= lot)
            for ticks in (0, 0.5, 1, 2):
                delta = ticks * 0.001
                # Add fixed price increments, then charge proportional fees on actual legs.
                _, net = returns(
                    FOCUS, cfg.model_copy(update={"slippage": 0}), px + delta, target - delta, 1
                )
                net = net * (px + delta) / px
                for label2, mask in (("全部", ok), ("5万元量筛", liquid)):
                    stress.append(
                        {
                            **meta,
                            "延迟": delay,
                            "每边档数": ticks,
                            "范围": label2,
                            "入场滑点": (delta / px[mask] * 10000).mean(),
                            **stats(net[mask], dates[mask]),
                        }
                    )
    return {
        name: pl.DataFrame(rows, infer_schema_length=None)
        for name, rows in (
            ("focus", detail),
            ("limits", limits),
            ("stress", stress),
            ("annual", annual),
        )
    }


def refilter(root):
    """Secondary test: recompute the first accepted alert with each assumed cost."""
    from .engine import Day, Gate, Instrument
    from .experiments import reject

    inst = Instrument(root, FOCUS)
    samples = {slip: [] for slip in GRID}
    for j in inst.events:
        if not j or inst.days[j].isoformat() > "2026-08-20":
            continue
        day = Day(inst, j)
        if not day.signals:
            continue
        for slip in GRID:
            day.cfg = day.cfg.model_copy(update={"all_in": True, "slippage": slip})
            gate = Gate(day)
            for i, d, atr in day.signals:
                if (
                    i >= day.limit
                    or reject(day, i, d, atr, "combined", False)
                    or not gate.accept(i, d)
                ):
                    continue
                if d.kind == "vwap_pullback" and d.side == "buy" and i + 60 < day.limit:
                    net = returns(FOCUS, day.cfg, day.o[i], day.o[i + 60], 1)[1]
                    samples[slip].append((day.date, net))
                break
    return pl.DataFrame(
        [
            {
                "滑点": x,
                **stats(
                    np.array([v for _, v in rows]),
                    np.array([dt for dt, _ in rows], dtype="datetime64[D]"),
                ),
            }
            for x, rows in samples.items()
        ]
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prior", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=Path.home() / "Documents/stock-data")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    t = read(args.prior)
    tables = focus(args.prior, args.root)
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"DATA_DIR": tmp}):
        tables["refilter"] = refilter(args.root)
    tables["signals"] = summary(t, KEY)
    tables["symbols"] = summary(t, [*KEY, "代码", "名称"])
    tables["breadth"] = breadth(tables["symbols"])
    tables["overall"] = summary(t, ["市场", "版本", "分钟"])
    payload = {"grid": GRID}
    for name, df in tables.items():
        df = df.with_columns(pl.selectors.float().round(5))
        df.write_csv(args.out / f"{name}.csv", include_bom=True)
        payload[name] = df.to_dicts()
    template = Path(__file__).with_name("slippage.html")
    if template.exists():
        (args.out / "index.html").write_text(
            template.read_text().replace(
                "__DATA__", json.dumps(payload, ensure_ascii=False, allow_nan=False)
            )
        )


if __name__ == "__main__":
    main()
