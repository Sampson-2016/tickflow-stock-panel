"""Portfolio controls on the frozen ten-session dynamic exposure strategy."""

import argparse
import json
from pathlib import Path

import numpy as np
import polars as pl

from .swing import CAPITAL, HOLD, C, Panel, metrics, simulate
from .swing_risk import Rules, indicators

BASE = "动态仓位"
DD = "净值回撤"
WIDTH = "市场宽度"
ERC = "风险平价"
FULL = "三项组合"
MODES = (HOLD, "整手持有", BASE, DD, WIDTH, ERC, FULL)


def market_width(panel):
    """Use only names with consecutive observed quotes in the trailing window."""
    windows = np.lib.stride_tricks.sliding_window_view(panel.price, 50, axis=0)
    active = panel.eligible[49:] & np.lib.stride_tricks.sliding_window_view(
        panel.observe, 50, axis=0
    ).all(axis=-1)
    count = active.sum(axis=1)
    above = windows[:, :, -1] > windows.mean(axis=2)
    advancing = windows[:, :, -1] > windows[:, :, -6]
    raw = ((active & above).sum(axis=1) + (active & advancing).sum(axis=1)) / (
        2 * np.maximum(count, 1)
    )
    return np.r_[np.zeros(49), np.where(count >= 20, raw, 0.0)]


def equal_risk(cov):
    """Solve x_i (Sigma x)_i = 1 by cyclic coordinate descent, then normalize."""
    x = 1 / np.sqrt(np.diag(cov))
    for _ in range(100):
        for k, row in enumerate(cov):
            cross = row @ x - row[k] * x[k]
            x[k] = (np.sqrt(cross * cross + 4 * row[k]) - cross) / (2 * row[k])
        if np.max(abs(x * (cov @ x) - 1)) < 1e-8:
            return x / x.sum()
    raise ValueError("risk weights did not converge")


def drawdown_scale(values, previous):
    recent = values[-60:]
    if len(recent) < 60:
        recent = [CAPITAL, *recent]
    drawdown = 1 - recent[-1] / max(recent)
    level = (
        0.0
        if drawdown >= 0.08 - 1e-10
        else 0.3
        if drawdown >= 0.06 - 1e-10
        else 0.6
        if drawdown >= 0.04 - 1e-10
        else 1.0
    )
    return min(level, previous + 0.1)


class Controls(Rules):
    def __init__(self, mode, inputs, width):
        super().__init__(BASE, inputs)
        self.active = {DD, WIDTH, ERC} if mode == FULL else {mode}
        self.width = width
        self.scale = 1.0
        self.pause = 0
        self.limited = 0

    def prepare(self, p, i, values, pos, period):
        if DD not in self.active:
            return
        self.scale = drawdown_scale(values, self.scale)
        self.pause += self.scale == 0
        self.limited += self.scale < 1 - 1e-9
        if self.scale >= 1 - 1e-9:
            return
        cap = (values[-1] if values else CAPITAL) * self.size(i)
        # Keep the strongest prior 20-session returns. Scheduled exits already free capacity.
        eligible = [j for j in pos if i - pos[j][2] < period and (j, pos[j][2]) not in self.pending]
        total = sum(pos[j][0] * p.price[i - 1, j] for j in eligible)
        for j in sorted(eligible, key=lambda j: (p.price[i - 1, j] / p.price[i - 21, j], j)):
            if total <= cap + 1e-6:
                break
            self.pending[j, pos[j][2]] = "回撤减仓"
            total -= pos[j][0] * p.price[i - 1, j]

    def size(self, i):
        width = self.width[i - 1]
        multiplier = (
            1.0 if WIDTH not in self.active or width >= 0.55 else 0.6 if width >= 0.4 else 0.25
        )
        return self.weight[i - 1] * self.scale * multiplier

    def ticket(self, p, i, candidates, pos, stopped, budget, slots):
        if ERC not in self.active or not candidates:
            return budget
        new = [j for j in candidates if j not in pos and j not in stopped]
        planned = list(pos) + new[: slots - len(pos)]
        return self.budgets(p, i, planned, budget).get(candidates[0], budget)

    def budgets(self, p, i, planned, budget):
        if len(planned) < 2:
            return {}
        hist = p.price[i - 61 : i, planned]
        r = hist[1:] / hist[:-1] - 1
        cov = np.cov(r, rowvar=False)
        # Shrink correlations and floor the daily volatility of suspended stocks.
        cov = 0.75 * cov + 0.25 * np.diag(np.diag(cov)) + np.eye(len(planned)) * 1e-6
        weights = equal_risk(cov)
        return {
            j: budget * min(1.5, len(planned) * w) for j, w in zip(planned, weights, strict=True)
        }


class FrozenTickets(Controls):
    """Sensitivity: preplan weights once, use equal budget for unplanned substitutes."""

    def prepare(self, p, i, values, pos, period):
        super().prepare(p, i, values, pos, period)
        self.plan = None

    def ticket(self, p, i, candidates, pos, stopped, budget, slots):
        if self.plan is None:
            new = [j for j in candidates if j not in pos and j not in stopped]
            planned = list(pos) + new[: slots - len(pos)]
            self.plan = self.budgets(p, i, planned, budget)
        return self.plan.get(candidates[0], budget)


def windows(days, nav, mode):
    # Contiguous full calendar years; preserve the existing portfolio at the boundary.
    records = []
    years = days.astype("datetime64[Y]").astype(int) + 1970
    for start in range(years[0] + 1, years[-1] - 2):
        left, right = np.searchsorted(years, [start, start + 3])
        path = nav[left - 1 : right]
        growth = 100 * (
            (path[-1] / path[0]) ** (365.2425 / int((days[right - 1] - days[left - 1]).astype(int)))
            - 1
        )
        drawdown = 100 * (path / np.maximum.accumulate(path) - 1).min()
        records.append(
            dict(
                配置=mode,
                窗口=f"{start}–{start + 2}",
                年化=growth,
                最大回撤=drawdown,
                达标="是" if 15 <= growth <= 20 and drawdown >= -10 else "否",
            )
        )
    return records


def study(prior, out):
    out.mkdir(parents=True, exist_ok=True)
    p = Panel(prior.parent / "swing" / "daily.parquet", False)
    inputs = indicators(p, prior)
    width = market_width(p)
    reference = pl.read_csv(prior / "nav.csv")
    summary, annual, curves, ledger, offsets = [], [], [], [], []
    rolling = []
    full = np.flatnonzero(p.eligible.all(axis=1))[0] + 1
    for label, start, slip in [
        ("全期", 61, 2),
        ("加滑点", 61, 5),
        ("2022以来", np.searchsorted(p.days, np.datetime64("2022-01-01")), 2),
        ("全员可用", full, 2),
    ] + [("偏移", 61 + x, 2) for x in range(1, 10)]:
        days = p.days[start:]
        for mode in MODES:
            passive = mode in (HOLD, "整手持有")
            rules = None if passive else Controls(mode, inputs, width)
            nav, trades, extra = simulate(
                p, start, 0 if passive else 10, slip, reference=mode == HOLD, rules=rules
            )
            np.testing.assert_allclose(
                CAPITAL + sum(x["pnl"] for x in trades), nav[-1], atol=1e-5, rtol=0
            )
            m = metrics(days, nav, trades, extra)
            row = {
                "区间": label,
                "配置": mode,
                **m,
                "达标": "是" if 15 <= m["年化"] <= 20 and m["最大回撤"] >= -10 else "否",
                "减仓笔数": sum(t["reason"] == "回撤减仓" for t in trades),
                "回撤限仓日": rules.limited if rules else 0,
                "暂停日": rules.pause if rules else 0,
            }
            if label in ("偏移", "全期"):
                offsets.append({**row, "偏移": start - 61})
            if label == "偏移":
                continue
            summary.append(row)
            if label != "全期":
                continue
            if passive or mode == BASE:
                prev = reference.filter(C("配置") == mode)
                np.testing.assert_array_equal(prev["日期"].to_numpy(), days.astype(str))
                np.testing.assert_allclose(
                    prev["净值"].to_numpy(), nav / CAPITAL, atol=1e-10, rtol=0
                )
            rolling.extend(windows(days, nav, mode))
            ledger.extend({"配置": mode, **t} for t in trades)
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
            before = CAPITAL
            years = days.astype("datetime64[Y]")
            for year in np.unique(years):
                end = nav[years == year][-1]
                annual.append(dict(配置=mode, 年份=str(year), 收益=100 * (end / before - 1)))
                before = end
    sensitivity = []
    for mode in (ERC, FULL):
        for model in (Controls, FrozenTickets):
            nav, trades, extra = simulate(p, 61, 10, rules=model(mode, inputs, width))
            sensitivity.append(
                {
                    "配置": mode,
                    "替补": "重算" if model is Controls else "等额",
                    **metrics(p.days[61:], nav, trades, extra),
                }
            )
    for name, rows in [
        ("sensitivity", sensitivity),
        ("summary", summary),
        ("annual", annual),
        ("trades", ledger),
        ("offsets", offsets),
        ("rolling", rolling),
    ]:
        pl.DataFrame(rows, infer_schema_length=None).with_columns(
            pl.selectors.float().round(7)
        ).write_csv(out / (name + ".csv"), include_bom=True)
    pl.concat(curves).write_csv(out / "nav.csv", include_bom=True)


def render(out):
    payload = {
        k: pl.read_csv(out / (k + ".csv")).to_dicts()
        for k in ("summary", "annual", "rolling", "offsets", "sensitivity")
    }
    payload["lines"] = {}
    for (name,), t in pl.read_csv(out / "nav.csv").partition_by("配置", as_dict=True).items():
        payload["lines"][name] = {k: t[k].round(5).to_list() for k in ("净值", "回撤")}
    template = Path(__file__).with_name("swing_portfolio.html").read_text()
    (out / "index.html").write_text(
        template.replace("__DATA__", json.dumps(payload, ensure_ascii=False, allow_nan=False))
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("prior", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    study(args.prior, args.out)
    render(args.out)
