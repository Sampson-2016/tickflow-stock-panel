"""Offline daily portfolios from minute bars. Signal on close, execution next session."""

import argparse
import json
from pathlib import Path

import numpy as np
import polars as pl

from app.price_limits import board_limit_pct
from app.services.free_realtime.vwap_risk import Replay, fee

from .history import source, universe

C = pl.col
CAPITAL = 200000
HOLD = "买入持有"


def adjustment(s, days, close, records):
    # Normalize to first observed date, so later corporate actions do not scale earlier prices.
    records = sorted(records, key=lambda r: r["d"])
    if s == "510500.SH":
        # Registration on Aug 26 after close. Aug 29 is the first post-split quote.
        records = [r for r in records if r["d"] != "2022-08-26"]
    dates = np.array([r["d"] for r in records], dtype="datetime64[D]")
    idx = np.searchsorted(dates, days, side="right") - 1
    if idx.min() < 0 or np.any(np.diff(dates).astype(int) <= 0):
        raise ValueError(s)
    if "s" not in records[0]:
        f = np.array([float(r["f"]) for r in records])[idx]
        return f[0] / f
    scale = np.array([float(r["s"]) for r in records])[idx]
    cash = np.array([float(r["u"]) for r in records])[idx]
    # Reinvest cash at the ex reference price. No event in this sample combines both.
    if np.any((np.diff(scale) != 0) & (np.diff(cash) != 0)):
        raise ValueError(s)
    distribution = -np.diff(cash)
    if np.any(distribution < 0):
        raise ValueError(s)
    return scale[0] / scale * np.r_[1, np.cumprod(close[:-1] / (close[:-1] - distribution))]


def aggregate(root, out):
    frames = []
    for s, (sector, _name, _) in universe().items():
        etf = sector == "ETF"
        raw = pl.read_parquet(
            source(root, s), columns=["timestamp", "open", "close", "volume", "turnover"]
        )
        ts = C("timestamp")
        d = (
            raw.with_columns(
                ts.dt.date().alias("day"),
                (ts.dt.hour().cast(pl.Int32) * 60 + ts.dt.minute()).alias("minute"),
            )
            .filter(C("day") <= pl.lit("2026-08-20" if etf else "2026-08-06").str.to_date())
            .group_by("day", maintain_order=True)
            .agg(
                C("open").filter(C("minute") == 571).first().alias("open"),
                C("volume").filter(C("minute") == 571).first().alias("vol"),
                C("close").filter(C("minute") == 900).first().alias("close"),
                C("turnover").sum().alias("amount"),
            )
        )
        if not d["day"].is_sorted() or d["close"].null_count() or d["close"].min() <= 0:
            raise ValueError(s)
        f = adjustment(
            s,
            d["day"].to_numpy(),
            d["close"].to_numpy().astype(float),
            json.loads((out / "factors" / f"{s}.json").read_text()),
        )
        if not np.all(np.isfinite(f) & (f > 0)):
            raise ValueError(s)
        frames.append(
            d.with_columns(
                pl.Series("factor", f), pl.lit(s).alias("symbol"), pl.lit(etf).alias("etf")
            )
        )
    pl.concat(frames, how="vertical_relaxed").write_parquet(out / "daily.parquet")


class Panel:
    def __init__(self, path, etf):
        t = pl.read_parquet(path).filter(C("etf") == etf)
        self.etf = etf
        self.syms = sorted(t["symbol"].unique())
        self.days = np.unique(t["day"].to_numpy())
        shape = (len(self.days), len(self.syms))
        self.op, self.price, self.factor, self.vol, self.amount, self.score = [
            np.full(shape, np.nan) for _ in range(6)
        ]
        self.observe = np.zeros(shape, bool)
        self.eligible = np.zeros(shape, bool)
        self.rates = []
        for j, s in enumerate(self.syms):
            a = t.filter(C("symbol") == s).sort("day")
            i = np.searchsorted(self.days, a["day"].to_numpy())
            f = a["factor"].to_numpy()
            p = a["close"].to_numpy() * f
            self.op[i, j] = a["open"].to_numpy()
            self.factor[i, j] = f
            self.price[i, j] = p
            self.vol[i, j] = a["vol"].to_numpy()
            self.amount[i, j] = a["amount"].to_numpy()
            self.observe[i, j] = True
            self.eligible[i[60:], j] = True
            hist = np.lib.stride_tricks.sliding_window_view(p, 61)
            last = hist[:, -1]
            up = last > hist[:, -60:].mean(axis=1)
            if etf:
                mom = last / hist[:, 0] - 1
                ok = up & (mom > 0)
            else:
                mom = last / hist[:, -21] - 1
                ok = up & (last > hist[:, -21:-1].max(axis=1))
            self.score[i[60:], j] = np.where(ok, mom, np.nan)
            cfg = Replay(asset="etf" if etf else "stock", all_in=True, qty=100, inventory=100)
            self.rates.append([fee(s, cfg, 1, sell) for sell in (False, True)])
        # Suspended positions keep their last valuation. No trade on missing days.
        for i in range(1, len(self.days)):
            missing = ~self.observe[i]
            self.price[i, missing] = self.price[i - 1, missing]
        self.rates = np.asarray(self.rates)

    def execution(self, i, j, sell, slip):
        px = self.op[i, j]
        if not px > 0 or not self.vol[i, j] > 0:
            return None
        s = self.syms[j]
        pct = board_limit_pct(s)
        if s.startswith(("30", "159915")):
            pct = 0.2 if self.days[i] >= np.datetime64("2020-08-24") else 0.1
        if s.startswith("588"):
            pct = 0.2
        prev = self.price[i - 1, j] / self.factor[i, j]
        scale = 1000 if self.etf else 100
        limit = np.floor(prev * (1 + (-1 if sell else 1) * pct) * scale + 0.50000001) / scale
        cost = px * (1 + (-1 if sell else 1) * slip / 10000)
        if not np.isfinite(prev) or (cost <= limit if sell else cost >= limit):
            return None
        return cost


def simulate(panel, start, period, slip=2, *, allowed=None, reference=False, rules=None):
    """Non-overlapping inventory per name. Horizons count exchange days."""
    p = panel
    if rules and (p.etf or not period):
        raise ValueError("风险实验只用于股票主动组合")
    symbols = list(range(len(p.syms))) if allowed is None else allowed
    passive = period == 0
    slots = len(symbols) if passive else (2 if p.etf else 5)
    cash = CAPITAL
    pos = {}
    seen = set()
    trades = []
    values = []
    exp = []
    turnover = fees = 0.0
    target = []
    blocked = 0
    thin = 0

    def exit_position(i, j, px, factor, reason):
        nonlocal cash, fees, turnover
        units, cost, entry = pos.pop(j)
        gross = units * factor * px
        charge = gross * p.rates[j, 1]
        net = gross - charge
        cash += net
        turnover += gross
        fees += charge
        trades.append(
            dict(
                symbol=p.syms[j],
                entry=str(p.days[entry]),
                exit=str(p.days[i]),
                days=i - entry,
                pnl=net - cost,
                ret=net / cost - 1,
                reason=reason,
            )
        )

    for i in range(start, len(p.days)):
        last = i == len(p.days) - 1
        review = not passive and (not p.etf or (i - start) % period == 0)
        if review:
            score = p.score[i - 1]
            candidates = (
                np.flatnonzero(np.isfinite(score)).tolist()
                if allowed is None
                else [j for j in symbols if np.isfinite(score[j])]
            )
            ranked = sorted(candidates, key=lambda j: (-score[j], j))
            target = ranked[:slots] if p.etf else ranked
        if rules:
            rules.prepare(p, i, values, pos, period)
        stopped = set()
        for j in list(pos):
            reason = None
            if rules:
                units, cost, entry = pos[j]
                reason = rules.exit(p, i, j, entry, cost / units / (1 + p.rates[j, 0]))
            due = not passive and (j not in target if p.etf else i - pos[j][2] >= period)
            if due or reason:
                sell = p.execution(i, j, True, slip)
                if sell is None:
                    blocked += 1
                    continue
                exit_position(i, j, sell, p.factor[i, j], reason or ("调出" if p.etf else "到期"))
                if reason:
                    stopped.add(j)
        if not last and (passive or review) and len(pos) < slots:
            candidates = symbols if passive else target
            # Size from prior close NAV. Use proceeds only after exits.
            budget = CAPITAL / slots if passive else (values[-1] if values else CAPITAL) / slots
            room = cash
            if rules:
                target_weight = rules.size(i)
                budget *= target_weight
                invested = sum(p.price[i - 1, j] * v[0] for j, v in pos.items())
                room = rules.available(cash, budget * slots, invested)
                if budget == 0 or room == 0:
                    candidates = ()
            for index, j in enumerate(candidates):
                if rules and (j in stopped or not rules.permitted(j, pos)):
                    continue
                if len(pos) >= slots or cash <= 0:
                    break
                if j in pos or (passive and j in seen) or not p.eligible[i - 1, j]:
                    continue
                px = p.execution(i, j, False, slip)
                if px is None:
                    blocked += 1
                    continue
                total = px * (1 + p.rates[j, 0])
                ticket = (
                    rules.ticket(p, i, candidates[index:], pos, stopped, budget, slots)
                    if rules
                    else budget
                )
                alloc = min(cash, ticket, room)
                qty = alloc / total
                if not reference:
                    if not passive:
                        qty = min(qty, p.amount[i - 1, j] * 0.01 / px)
                    qty = int(qty // 100) * 100
                    if qty < (200 if p.syms[j].startswith("688") else 100):
                        blocked += 1
                        continue
                thin += int(qty > p.vol[i, j])
                cost = qty * total
                room -= cost
                cash -= cost
                turnover += qty * px
                fees += cost - qty * px
                pos[j] = (qty / p.factor[i, j], cost, i)
                seen.add(j)
        if last:
            for j in list(pos):
                exit_position(i, j, p.price[i, j] * (1 - slip / 10000), 1, "期末估值")
        invested = sum(p.price[i, j] * v[0] for j, v in pos.items())
        values.append(cash + invested)
        exp.append(invested / values[-1])
    return (
        np.array(values),
        trades,
        dict(
            exposure=np.mean(exp),
            fees=fees,
            turnover=turnover,
            blocked=blocked,
            thin=thin,
            names=len(seen),
        ),
    )


def metrics(days, nav, trades, extra):
    if not np.all(np.isfinite(nav) & (nav > 0)):
        raise ValueError("invalid NAV")
    years = (days[-1] - days[0]).astype(int) / 365.2425
    dd = nav / np.maximum.accumulate(np.r_[CAPITAL, nav])[1:] - 1
    months = days.astype("datetime64[M]")
    end = nav[np.r_[months[1:] != months[:-1], True]]
    realized = [t for t in trades if t["reason"] != "期末估值"]
    return dict(
        起始=str(days[0]),
        截至=str(days[-1]),
        期末=nav[-1],
        年化=100 * ((nav[-1] / CAPITAL) ** (1 / years) - 1),
        最大回撤=100 * dd.min(),
        谷底=str(days[dd.argmin()]),
        月胜率=100 * np.mean(np.diff(np.r_[CAPITAL, end]) > 0),
        平仓=len(realized),
        交易胜率=100 * np.mean([x["pnl"] > 0 for x in realized]) if realized else None,
        平均持有=np.mean([x["days"] for x in realized]) if realized else None,
        仓位=100 * extra["exposure"],
        标的数=extra["names"],
        费用=extra["fees"],
        双边成交额=extra["turnover"],
        超首分钟量=extra["thin"],
        跳过=extra["blocked"],
    )


def research(out):
    rows, curve, annual, ledger, individual = [], [], [], [], []
    sensitivity = []
    for etf in (False, True):
        p = Panel(out / "daily.parquet", etf)
        market = "ETF" if etf else "股票"
        cases = [(HOLD, 0, None, True), ("整手持有", 0, None, False)]
        if etf:
            cases.append(("沪深300ETF持有", 0, [p.syms.index("510300.SH")], False))
        cases.extend(
            (f"{h}日" + ("轮动" if etf else "波段"), h, None, False)
            for h in ((5, 10) if etf else range(2, 11))
        )
        full = np.flatnonzero(p.eligible.all(axis=1))[0] + 1
        first = 61
        for window, start in (
            ("全期", first),
            ("2022以来", np.searchsorted(p.days, np.datetime64("2022-01-01"))),
            ("全员可用", full),
        ):
            days = p.days[start:]
            for slip in (2, 5) if window == "全期" else (2,):
                for name, h, allowed, ref in cases:
                    nav, trades, extra = simulate(p, start, h, slip, allowed=allowed, reference=ref)
                    meta = dict(市场=market, 阶段=window, 滑点=slip, 策略=name)
                    result = metrics(days, nav, trades, extra)
                    result["延迟卖出"] = sum(
                        x["reason"] == "到期" and x["days"] > h for x in trades
                    )
                    if name == HOLD:
                        baseline = result["年化"]
                    rows.append({**meta, **result, "年化差": result["年化"] - baseline})
                    if window != "全期" or slip != 2:
                        continue
                    ledger.extend({**meta, **trade} for trade in trades)
                    curve.append(
                        pl.DataFrame(
                            {"日期": days, "净值": nav / CAPITAL, "市场": market, "策略": name}
                        )
                    )
                    prev = CAPITAL
                    for year in np.unique(days.astype("datetime64[Y]")):
                        value = nav[days.astype("datetime64[Y]") == year][-1]
                        annual.append(
                            {
                                "市场": market,
                                "策略": name,
                                "年份": str(year),
                                "收益": 100 * (value / prev - 1),
                            }
                        )
                        prev = value
        for offset in range(10):
            start = first + offset
            for name, h, allowed, ref in cases:
                if name != HOLD and h not in (5, 8, 10):
                    continue
                nav, trades, extra = simulate(p, start, h, allowed=allowed, reference=ref)
                sensitivity.append(
                    {
                        "市场": market,
                        "策略": name,
                        "偏移": offset,
                        **metrics(p.days[start:], nav, trades, extra),
                    }
                )
        if not etf:
            keep = [j for j, s in enumerate(p.syms) if s != "000831.SZ"]
            for name, h, _allowed, ref in cases:
                if name == "整手持有":
                    continue
                nav, trades, extra = simulate(p, first, h, allowed=keep, reference=ref)
                sensitivity.append(
                    {
                        "市场": market,
                        "策略": name,
                        "偏移": -1,
                        **metrics(p.days[first:], nav, trades, extra),
                    }
                )
        for j, s in enumerate(p.syms):
            start = np.flatnonzero(p.eligible[:, j])[0] + 1
            nav, trades, extra = simulate(p, start, 0, allowed=[j])
            individual.append(
                {
                    "市场": market,
                    "代码": s,
                    "名称": universe()[s][1],
                    **metrics(p.days[start:], nav, trades, extra),
                }
            )
    pl.concat(curve).write_csv(out / "nav.csv", include_bom=True)
    pl.DataFrame(ledger, infer_schema_length=None).write_csv(out / "trades.csv", include_bom=True)
    for name, records in (
        ("summary", rows),
        ("annual", annual),
        ("hold", individual),
        ("sensitivity", sensitivity),
    ):
        pl.DataFrame(records, infer_schema_length=None).with_columns(
            pl.selectors.float().round(4)
        ).write_csv(out / (name + ".csv"), include_bom=True)


def render(out):
    payload = {
        k: pl.read_csv(out / (k + ".csv")).to_dicts()
        for k in ("summary", "annual", "hold", "sensitivity")
    }
    nav = pl.read_csv(out / "nav.csv")
    payload["lines"] = {}
    for (m, k), t in nav.partition_by("市场", "策略", as_dict=True).items():
        payload["lines"].setdefault(m, {})[k] = t["净值"].round(6).to_list()
    template = Path(__file__).with_name("swing.html").read_text()
    (out / "index.html").write_text(
        template.replace("__DATA__", json.dumps(payload, ensure_ascii=False, allow_nan=False))
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("--root", type=Path, default=Path.home() / "Documents/stock-data")
    parser.add_argument("--cached", action="store_true")
    args = parser.parse_args()
    if not args.cached:
        aggregate(args.root, args.out)
    research(args.out)
    render(args.out)


if __name__ == "__main__":
    main()
