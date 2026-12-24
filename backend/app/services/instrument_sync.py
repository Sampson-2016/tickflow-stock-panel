"""标的维表同步服务。

盘前 9:10 调用 tf.exchanges.get_instruments("SH"/"SZ"/"BJ", type="stock")
获取全量标的元数据，flatten ext 字段，写入 instruments.parquet。

Starter+ 盘后可用 quotes.get(universes) 顺便补充 name。
"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import polars as pl

from app.tickflow.client import get_client

logger = logging.getLogger(__name__)

# A 股三个交易所; 港美股按市场注册表（见 app.markets）
_EXCHANGES = ["SH", "SZ", "BJ"]

# 市场 → TickFlow 交易所（多市场扩展）
_MARKET_EXCHANGES: dict[str, list[str]] = {
    "cn": ["SH", "SZ", "BJ"],
    "hk": ["HK"],
    "us": ["US"],
}


def _market_of_exchange(exchange: str) -> str:
    for market, exchanges in _MARKET_EXCHANGES.items():
        if exchange in exchanges:
            return market
    return "cn"


def _flatten_instruments(items: list[dict]) -> list[dict]:
    """把 SDK 返回的 Instrument 列表 flatten 成扁平行。"""
    rows = []
    for item in items:
        row = {
            "symbol": item.get("symbol"),
            "name": item.get("name"),
            "code": item.get("code"),
            "exchange": item.get("exchange"),
            "region": item.get("region"),
            "type": item.get("type"),
        }
        row["market"] = _market_of_exchange(item.get("exchange") or "")
        ext = item.get("ext") or {}
        row["listing_date"] = ext.get("listing_date")
        row["total_shares"] = ext.get("total_shares")
        row["float_shares"] = ext.get("float_shares")
        row["tick_size"] = ext.get("tick_size")
        row["limit_up"] = ext.get("limit_up")
        row["limit_down"] = ext.get("limit_down")
        rows.append(row)
    return rows


def _fetch_instruments_via_provider() -> list[dict] | None:
    """若当前日K数据源不是 tickflow 且该 provider 提供 get_instruments, 用它拉标的维表。

    返回 flatten 行列表; 未命中(仍应走 tickflow)时返回 None。
    标的维表跟随日K数据源(二者天然耦合, 无独立偏好项)。
    """
    from app.services import preferences

    provider_name = preferences.get_daily_data_provider()
    if provider_name == "tickflow":
        return None
    from app.data_providers import custom as custom_sources

    if not custom_sources.is_custom_provider(provider_name):
        return None
    provider = custom_sources.get_provider(provider_name)
    if not hasattr(provider, "get_instruments"):
        return None
    try:
        items = provider.get_instruments("stock") or []
    except Exception as e:  # noqa: BLE001
        logger.warning("provider %s get_instruments 失败: %s", provider_name, e)
        return None
    rows = _flatten_instruments(items)
    logger.info("instruments via %s: %d stocks", provider_name, len(rows))
    return rows


def _fetch_tickflow_instruments(markets: list[str]) -> list[dict]:
    """通过 TickFlow 拉取指定市场的标的维表；无权限或请求失败时返回空。"""
    from app.markets import get_market

    try:
        tf = get_client()
    except Exception as e:  # noqa: BLE001
        logger.warning("tickflow client unavailable for instruments: %s", e)
        return []
    rows: list[dict] = []
    for market in markets:
        for ex in get_market(market).exchanges:
            try:
                items = tf.exchanges.get_instruments(ex, instrument_type="stock")
                if items:
                    rows.extend(_flatten_instruments(items))
                    logger.info("instruments %s (%s): %d stocks", ex, market, len(items))
            except Exception as e:  # noqa: BLE001
                logger.warning("get_instruments(%s) failed: %s", ex, e)
    return rows


def sync_instruments(data_dir: Path, markets: list[str] | None = None) -> int:
    """全量同步标的维表 → data/instruments/instruments.parquet。

    markets: 指定同步哪些市场（cn/hk/us），缺省同步全部市场。
    返回写入的行数。
    """
    from app.markets import ALL_MARKETS

    if markets is None:
        markets = list(ALL_MARKETS)

    out = data_dir / "instruments" / "instruments.parquet"
    provider_rows = _fetch_instruments_via_provider()
    frames: list[pl.DataFrame] = []

    if provider_rows is None:
        tf_rows = _fetch_tickflow_instruments(markets)
        if tf_rows:
            frames.append(pl.DataFrame(tf_rows))
    else:
        if not provider_rows:
            logger.warning("instruments provider returned no rows; keeping existing file")
            return 0
        provider_df = pl.DataFrame(provider_rows)
        frames.append(provider_df)
        covered = set(provider_df["market"].to_list()) if "market" in provider_df.columns else {"cn"}
        missing = [m for m in markets if m not in covered]
        if missing:
            # 自定义数据源(如 stock-sdk)可能只覆盖 A 股: 缺失市场先尝试 TickFlow,
            # 不可用时保留旧维表中该市场的行, 避免把已同步的港美股覆盖掉。
            tf_rows = _fetch_tickflow_instruments(missing)
            if tf_rows:
                frames.append(pl.DataFrame(tf_rows))
            elif out.exists():
                try:
                    existing = pl.read_parquet(out)
                    if "market" in existing.columns:
                        kept = existing.filter(pl.col("market").is_in(missing)).drop("as_of", strict=False)
                        if not kept.is_empty():
                            frames.append(kept)
                            logger.info("instruments preserved for markets %s: %d rows", missing, kept.height)
                except Exception as e:  # noqa: BLE001
                    logger.warning("read existing instruments failed: %s", e)

    if not frames:
        return 0

    df = frames[0] if len(frames) == 1 else pl.concat(frames, how="diagonal_relaxed")
    df = df.unique(subset=["symbol"], keep="first")
    df = df.with_columns(pl.lit(date.today()).alias("as_of"))

    out.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(out)

    logger.info("instruments synced: %d rows → %s", df.height, out)
    return df.height


def enrich_names_from_quotes(
    data_dir: Path,
    quotes_data: list[dict],
) -> int:
    """从 quotes 响应中提取 name，更新 instruments 维表（兜底补充）。

    盘后 quotes.get(universes) 返回的数据中包含 ext.name，
    用来补充 instruments 中可能缺失的 name。
    """
    if not quotes_data:
        return 0

    # 构建 symbol → name 映射
    name_map: dict[str, str] = {}
    for q in quotes_data:
        symbol = q.get("symbol", "")
        ext = q.get("ext") or {}
        name = ext.get("name") or q.get("name", "")
        if symbol and name:
            name_map[symbol] = name

    if not name_map:
        return 0

    inst_path = data_dir / "instruments" / "instruments.parquet"
    if not inst_path.exists():
        return 0

    df = pl.read_parquet(inst_path)

    # 只更新空 name 的行
    updates = pl.DataFrame({
        "symbol": list(name_map.keys()),
        "_new_name": list(name_map.values()),
    })
    df = df.join(updates, on="symbol", how="left")
    df = df.with_columns(
        pl.when(pl.col("name").is_null() | (pl.col("name") == ""))
        .then(pl.col("_new_name"))
        .otherwise(pl.col("name"))
        .alias("name"),
    ).drop("_new_name")

    df.write_parquet(inst_path)
    logger.info("instruments name enriched from quotes: %d names", len(name_map))
    return len(name_map)
