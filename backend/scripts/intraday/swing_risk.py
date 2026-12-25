"""Isolated stock-only ablations on the previous adjusted daily panel."""

import argparse
import json
from pathlib import Path

import numpy as np
import polars as pl

from .history import source, universe
from .swing import CAPITAL, HOLD, C, Panel, metrics, simulate

FEATURES = ("大盘过滤", "动态仓位", "ATR止损", "移动止盈", "行业限制")
ALL = "五项组合"
BASE = "原版"
MODES = (BASE, *FEATURES, ALL)


def build_ranges(root, prior, out):
    daily = pl.read_parquet(prior / "daily.parquet").filter(~C("etf"))
    frames = []
    for s in daily["symbol"].unique():
        x = (
            pl.read_parquet(source(root, s), columns=["timestamp", "high", "low"])
            .group_by(C("timestamp").dt.date().alias("day"))
            .agg(C("high").max(), C("low").min())
        )
        t = daily.filter(C("symbol") == s).sort("day").join(x, on="day", how="left").sort("day")
        f = C("factor")
        previous = (C("close") * f).shift(1)
        tr = pl.max_horizontal(C("high") * f, previous) - pl.min_horizontal(C("low") * f, previous)
        if t["low"].null_count() or t["low"].min() <= 0:
            raise ValueError(s)
        frames.append(t.select("symbol", "day", tr.rolling_mean(14).alias("atr")))
    pl.concat(frames).write_parquet(out / "atr.parquet")


def indicators(panel, out):
    index = pl.read_csv(out / "csi300.csv", try_parse_dates=True).sort("date")
    days = index["date"].to_numpy()
    ix = np.searchsorted(days, panel.days)
    if (
        ix.min() < 60
        or not np.array_equal(days[ix], panel.days)
        or len(np.unique(days)) != len(days)
    ):
        raise ValueError("指数交易日不匹配")
    close = C("close")
    data = index.select(
        (close > close.rolling_mean(60)).alias("trend"),
        (close.pct_change().rolling_std(20) * np.sqrt(242)).alias("vol"),
    )
    trend = data["trend"].to_numpy()[ix]
    weight = np.clip(0.10 / np.maximum(data["vol"].to_numpy()[ix], 1e-8), 0, 1)
    atr = np.full_like(panel.price, np.nan)
    t = pl.read_parquet(out / "atr.parquet")
    for j, s in enumerate(panel.syms):
        x = t.filter(C("symbol") == s)
        atr[np.searchsorted(panel.days, x["day"].to_numpy()), j] = x["atr"].to_numpy()
    if not np.all(atr[np.isfinite(panel.score)] > 0):
        raise ValueError("信号缺失ATR")
    return trend, weight, atr, [universe()[s][0] for s in panel.syms]


class Rules:
    def __init__(self, mode, inputs):
        self.trend, self.weight, self.atr, self.sectors = inputs
        self.flags = set(FEATURES if mode == ALL else (mode,))
        self.pending = {}

    def prepare(self, p, i, values, pos, period):
        """Optional portfolio-level exits before the session opens."""

    def ticket(self, p, i, candidates, pos, stopped, budget, slots):
        """Optional per-symbol budget after exits."""
        return budget

    def size(self, i):
        if "大盘过滤" in self.flags and not self.trend[i - 1]:
            return 0.0
        return self.weight[i - 1] if "动态仓位" in self.flags else 1.0

    def available(self, cash, target, invested):
        return max(0, target - invested) if "动态仓位" in self.flags else cash

    def permitted(self, j, pos):
        return "行业限制" not in self.flags or all(self.sectors[k] != self.sectors[j] for k in pos)

    def exit(self, p, i, j, entry, cost):
        key = (j, entry)
        if key in self.pending:
            return self.pending[key]
        atr = self.atr[entry - 1, j]
        history = p.price[entry:i, j]
        price = history[-1]
        reason = None
        if "ATR止损" in self.flags and price <= cost - 2 * atr:
            reason = "ATR止损"
        if "移动止盈" in self.flags:
            peak = history.max()
            if peak >= cost + 2 * atr and price <= peak - 1.5 * atr:
                reason = reason or "移动止盈"
        if reason:
            self.pending[key] = reason
        return reason


def research(prior, out):
    p = Panel(prior / "daily.parquet", False)
    inputs = indicators(p, out)
    ref = pl.read_csv(prior / "nav.csv").filter(C("市场") == "股票")
    records, ledger, curves, annual = [], [], [], []
    windows = [
        ("全期", 61, 2),
        ("加滑点", 61, 5),
        ("2022以来", np.searchsorted(p.days, np.datetime64("2022-01-01")), 2),
        ("全员可用", np.flatnonzero(p.eligible.all(axis=1))[0] + 1, 2),
    ]
    for label, start, slip in windows:
        days = p.days[start:]
        for mode in (HOLD, "整手持有", *MODES):
            for h in (
                [0] if mode in (HOLD, "整手持有") else range(2, 11) if label == "全期" else [10]
            ):
                rules = None if not h or mode == BASE else Rules(mode, inputs)
                nav, trades, extra = simulate(
                    p, start, h, slip, reference=mode == HOLD, rules=rules
                )
                np.testing.assert_allclose(
                    CAPITAL + sum(x["pnl"] for x in trades), nav[-1], atol=1e-5, rtol=0
                )
                result = metrics(days, nav, trades, extra)
                meta = {"区间": label, "配置": mode, "周期": h, "单边滑点": slip}
                records.append(
                    {
                        **meta,
                        **result,
                        "达标": "是"
                        if 15 <= result["年化"] <= 20 and result["最大回撤"] >= -10
                        else "否",
                    }
                )
                if label != "全期":
                    continue
                if not rules:
                    name = mode if not h else f"{h}日波段"
                    expected = ref.filter(C("策略") == name)
                    np.testing.assert_array_equal(expected["日期"].to_numpy(), days.astype(str))
                    np.testing.assert_allclose(
                        nav / CAPITAL, expected["净值"].to_numpy(), rtol=0, atol=1e-10
                    )
                if h not in (0, 10):
                    continue
                ledger.extend({**meta, **x} for x in trades)
                curves.append(
                    pl.DataFrame(
                        dict(
                            日期=days,
                            配置=mode,
                            净值=nav / CAPITAL,
                            回撤=100 * (nav / np.maximum.accumulate(np.r_[CAPITAL, nav])[1:] - 1),
                        )
                    )
                )
                prev = CAPITAL
                years = days.astype("datetime64[Y]")
                for year in np.unique(years):
                    end = nav[years == year][-1]
                    annual.append(dict(配置=mode, 年份=str(year), 收益=100 * (end / prev - 1)))
                    prev = end
    stress = []
    trend, weight, atr, sectors = inputs
    for scale in (0.1, 0.2, 0.3, 0.4, 0.6, 0.8, 1.0):
        for name, mode, base in (
            ("动态仓位", "动态仓位", weight),
            (ALL, ALL, weight),
            ("固定仓位", "动态仓位", np.ones_like(weight)),
        ):
            rules = Rules(mode, (trend, scale * base, atr, sectors))
            nav, trades, extra = simulate(p, 61, 10, rules=rules)
            stress.append(
                dict(配置=name, 仓位倍率=scale, **metrics(p.days[61:], nav, trades, extra))
            )
    for k, rows in (
        ("summary", records),
        ("annual", annual),
        ("trades", ledger),
        ("stress", stress),
    ):
        pl.DataFrame(rows, infer_schema_length=None).with_columns(
            pl.selectors.float().round(7)
        ).write_csv(out / (k + ".csv"), include_bom=True)
    pl.concat(curves).write_csv(out / "nav.csv", include_bom=True)


def render(out):
    payload = {
        k: pl.read_csv(out / (k + ".csv")).to_dicts() for k in ("summary", "annual", "stress")
    }
    payload["lines"] = {}
    for (name,), t in pl.read_csv(out / "nav.csv").partition_by("配置", as_dict=True).items():
        payload["lines"][name] = {k: t[k].round(5).to_list() for k in ("净值", "回撤")}
    template = Path(__file__).with_name("swing_risk.html").read_text()
    (out / "index.html").write_text(
        template.replace("__DATA__", json.dumps(payload, ensure_ascii=False, allow_nan=False))
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("prior", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--root", type=Path, default=Path.home() / "Documents/stock-data")
    parser.add_argument("--cached", action="store_true")
    args = parser.parse_args()
    if not args.cached:
        build_ranges(args.root, args.prior, args.out)
    research(args.prior, args.out)
    render(args.out)


if __name__ == "__main__":
    main()
