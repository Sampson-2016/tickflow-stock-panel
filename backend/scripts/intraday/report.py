"""Aggregate alternative accounts, keeping unresolved positions separate."""

import json
import sys
from pathlib import Path

import polars as pl

from .experiments import LABELS
from .history import universe

C = pl.col
KEY = ["市场", "配置"]
BOTH = "双策略"


def prepare(root):
    assets = universe()
    info = pl.DataFrame(
        [(s, n, k, g, "ETF" if g == "ETF" else "股票") for s, (k, n, g) in assets.items()],
        schema=["symbol", "名称", "行业", "账户", "市场"],
        orient="row",
    )
    for filename in ("trades.parquet", "days.parquet", "audit.json"):
        if {p.parent.name for p in root.glob("*/" + filename)} != set(info["账户"]):
            raise ValueError("缺少分组或存在多余文件")
    audit = {
        s: q
        for p in root.glob("*/audit.json")
        for s, q in json.loads(p.read_text())["quality"].items()
    }
    days = pl.read_parquet(root / "*/days.parquet").join(info, on="symbol")
    if set(days["symbol"]) != set(assets):
        raise ValueError("样本不完整")
    pl.DataFrame([dict(symbol=s, **audit[s]) for s in assets]).write_csv(
        root / "quality.csv", include_bom=True
    )
    trades = (
        pl.read_parquet(root / "*/trades.parquet")
        .join(info, on="symbol")
        .with_columns(
            C("mode")
            .replace({**LABELS, "vwap_z": "均值回归", "vwap_pullback": "顺势回踩"})
            .alias("配置"),
            C("date").dt.year().alias("年份"),
            pl.when(C("closed")).then(C("net")).alias("realized"),
            pl.when(C("start") < 60)
            .then(pl.lit("开盘首小时"))
            .when(C("start") < 120)
            .then(pl.lit("上午第二小时"))
            .when(C("start") < 180)
            .then(pl.lit("下午首小时"))
            .otherwise(pl.lit("尾盘一小时"))
            .alias("时段"),
        )
    )
    return days, trades


def stats(t, keys):
    r = C("realized")
    return (
        t.group_by(keys)
        .agg(
            pl.len().alias("开仓"),
            C("closed").sum().alias("闭环"),
            (100 * C("closed").mean()).alias("闭环率%"),
            C("net").null_count().alias("未知"),
            (100 * (r > 0).mean()).alias("胜率%"),
            r.mean().alias("每笔净额"),
            r.sum().alias("已实现"),
            C("net").sum().alias("含估值"),
            C("fees").filter(C("closed")).sum().alias("费用"),
            (r + C("fees")).sum().alias("扣费前"),
            (r - 0.0002 * C("qty") * (C("entry") + C("exit"))).sum().alias("加滑点后"),
            (r.clip(lower_bound=0).sum() / (-r.clip(upper_bound=0).sum()).replace(0, None)).alias(
                "盈利因子"
            ),
        )
        .sort(keys)
    )


def portfolio(days, t):
    calendar = days.select("市场", "date").unique().join(t.select("配置").unique(), how="cross")
    n = pl.when(C("市场") == "股票").then(10).otherwise(1)
    daily = (
        calendar.join(
            t.group_by([*KEY, "date"]).agg(C("net").sum().alias("净额")),
            on=[*KEY, "date"],
            how="left",
        )
        .with_columns((C("净额").fill_null(0) / n).alias("净额"))
        .sort([*KEY, "date"])
    )
    daily = daily.with_columns(C("净额").cum_sum().over(KEY).alias("累计"))
    daily = daily.with_columns(
        (C("累计") - C("累计").cum_max().over(KEY).clip(lower_bound=0)).alias("回撤")
    )
    risk = daily.group_by(KEY).agg(
        pl.len().alias("观察日"),
        C("累计").last().alias("累计净额"),
        C("回撤").min().alias("最大回撤"),
        C("净额").min().alias("最差日"),
        (C("净额").mean() / C("净额").std() * 242**0.5).alias("年化夏普"),
    )
    return daily, risk.sort(KEY)


def main(root):
    days, trades = prepare(root)
    basket = trades.filter(C("scope") == "basket")
    single = trades.filter(C("scope") == "single")
    daily, risk = portfolio(days, basket)
    names = ["市场", "symbol", "名称", "行业", "账户"]
    coverage = days.group_by(names).agg(
        C("date").min().cast(pl.String).alias("开始"),
        C("date").max().cast(pl.String).alias("截至"),
        pl.len().alias("记录日"),
        (C("minutes") == 240).sum().alias("完整日"),
    )
    stocks = (
        coverage.join(single.select("配置").unique(), how="cross")
        .join(stats(single, [*names, "配置"]), on=[*names, "配置"], how="left")
        .sort(["配置", "symbol"])
    )
    tables = {
        "overview": stats(basket, KEY),
        "risk": risk,
        "annual": stats(basket, [*KEY, "年份"]),
        "symbols": stocks,
        "sector": stats(single, [*KEY, "行业"]),
        "accounts": stats(basket, [*KEY, "账户"]),
    }
    for key in ("side", "kind", "reason", "时段"):
        tables[key] = stats(basket, [*KEY, key])
    tables["period"] = stats(
        basket.with_columns(
            C("年份")
            .cut(
                [2014, 2018, 2021, 2023, 2025],
                labels=["2010–14", "2015–18", "2019–21", "2022–23", "2024–25", "2026"],
            )
            .cast(pl.String)
            .alias("阶段")
        ),
        [*KEY, "阶段"],
    )
    tables["diagnostic"] = (
        basket.filter(C("closed"))
        .group_by(KEY)
        .agg(
            (C("net") + C("fees") + 0.0002 * C("qty") * (C("entry") + C("exit")))
            .mean()
            .alias("近似原始价差"),
            (0.0002 * C("qty") * (C("entry") + C("exit"))).mean().alias("每笔滑点"),
            C("fees").mean().alias("每笔费用"),
            C("net").mean().alias("每笔净额"),
        )
        .join(
            basket.group_by(*KEY, "账户", "date")
            .agg(C("net").sum())
            .group_by(KEY)
            .agg(
                C("net").min().alias("最差账户日"), (C("net") < -1000).sum().alias("亏超千元账户日")
            ),
            on=KEY,
        )
        .sort(KEY)
    )
    for name, dimensions in (
        ("symbols", ["symbol"]),
        ("annual", ["市场", "年份"]),
        ("accounts", ["市场", "账户"]),
        ("sector", ["市场", "行业"]),
    ):
        rows = tables[name]
        reference = rows.filter(C("配置") == BOTH).select(
            *dimensions, C("含估值").alias("基准合计")
        )
        tables[name] = (
            rows.join(reference, on=dimensions, how="left")
            .with_columns((C("含估值") - C("基准合计")).alias("较基准变化"))
            .sort(["配置", *dimensions])
        )
    totals = tables["overview"]
    base = risk.filter(C("配置") == BOTH).select("市场", C("累计净额").alias("基准净额"))
    annual = (
        tables["annual"]
        .group_by(KEY)
        .agg(
            (C("含估值") > 0).sum().alias("盈利年"),
            pl.len().alias("有交易年"),
            C("含估值").filter(C("年份") == 2026).sum().alias("末年合计"),
        )
    )
    breadth = stocks.group_by(KEY).agg(
        (C("含估值") > 0).sum().alias("盈利标的"), (C("开仓") > 0).sum().alias("有交易标的")
    )
    n = pl.when(C("市场") == "股票").then(10).otherwise(1)
    tables["compare"] = (
        risk.join(base, on="市场")
        .join(totals, on=KEY)
        .join(annual, on=KEY)
        .join(breadth, on=KEY)
        .with_columns(
            (C("累计净额") - C("基准净额")).alias("较基准变化"),
            (C("末年合计") / n).alias("2026每组"),
            (C("加滑点后") / n).alias("加滑点每组已实现"),
        )
        .select(
            *KEY,
            "累计净额",
            "较基准变化",
            "最大回撤",
            "每笔净额",
            "盈利年",
            "有交易年",
            "盈利标的",
            "有交易标的",
            "2026每组",
            "加滑点每组已实现",
            "未知",
        )
        .sort(KEY)
    )
    daily.write_csv(root / "daily.csv", include_bom=True)
    payload = {}
    for k, v in tables.items():
        v = v.with_columns(pl.selectors.float().round(3))
        v.write_csv(root / (k + ".csv"), include_bom=True)
        payload[k] = v.to_dicts()
    payload["curve"] = {
        mode: {
            market: daily.filter((C("市场") == market) & (C("配置") == mode))
            .select(C("date").cast(pl.String), C("累计").round(2))
            .rows()
            for market in ("股票", "ETF")
        }
        for mode in sorted(daily["配置"].unique())
    }
    template = Path(__file__).with_name("report.html")
    if template.exists():
        (root / "index.html").write_text(
            template.read_text().replace(
                "__DATA__", json.dumps(payload, ensure_ascii=False, allow_nan=False)
            )
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
