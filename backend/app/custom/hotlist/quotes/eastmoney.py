"""东方财富行情源.

端点::

    GET https://push2.eastmoney.com/api/qt/ulist.np/get?secids=1.600519,0.000001&fields=...&fltt=2
    GET https://push2.eastmoney.com/api/qt/stock/trends2/get?secid=1.600519&ndays=1&...
    GET https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=1.600519&klt=101&fqt=1&...

要点:

* 全 JSON, UTF-8, 无需 Referer.
* ``ulist.np`` **必须带 ``fltt=2``**, 否则价格/涨跌幅/成交额都是放大 100 倍的整数.
* 字段: ``f2``最新价 ``f3``涨跌幅% ``f5``成交量(手) ``f6``成交额(元) ``f8``换手率%
  ``f12``代码 ``f13``市场(1沪/0深与京) ``f14``名称 ``f18``昨收.
* 单标的 ``push2/api/qt/stock/get`` 实测返回空响应, 不可用; 一律走批量 ``ulist.np``.
* ``trends2`` 行内顺序: ``时间,开,收,高,低,量(手),额(元),均价``.
* ``push2his`` 日 K 行内顺序: ``日期,开,收,高,低,量(手),额(元),振幅,涨跌幅%,涨跌额,换手率%``.

**降级路径（重要）**
``push2.eastmoney.com/api/qt/ulist.np/get`` 对非浏览器客户端有频率限制,
被限流时服务端**直接断开连接**(httpx 报 ``RemoteProtocolError: Server
disconnected without sending a response``), 换成带序号的镜像主机也一样被封.

此时降级到 ``push2his`` 的日 K(``klt=101&lmt=1``, 不复权), 逐只取**最后一根**
日 K —— 它在盘中是实时更新的, 且自带交易所口径的涨跌幅/换手率/振幅:

* 现价 = 末根 K 的收盘
* 昨收 = ``现价 / (1 + 涨跌幅)`` —— 还原成交易所参考价, 与新浪/腾讯的 ``close`` 字段**完全一致**
* 涨跌幅/涨跌额/振幅/换手率 直接取 K 行自带字段

实测 600519: 新浪 ``now=1335.00 close=1318.49``, 本降级路径 ``1335.00 / 1.0125 = 1318.49`` —— 逐位相同.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.custom.hotlist.contracts import DailyBar, FreeQuote, IntradayBar, SourceFetchError
from app.custom.hotlist.normalize import (
    build_quote,
    has_price,
    pct_to_ratio,
    to_float,
    to_int,
)
from app.custom.hotlist.quotes.base import HttpSourceBase
from app.custom.hotlist.symbols import from_eastmoney, split_symbol, to_eastmoney_secid

logger = logging.getLogger(__name__)

CN_TZ = ZoneInfo("Asia/Shanghai")

QUOTE_FIELDS = "f2,f3,f5,f6,f8,f12,f13,f14,f18"
TREND_FIELDS1 = "f1,f2,f3,f4,f5,f6,f7,f8"
TREND_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58"
KLINE_FIELDS1 = "f1,f2,f3"
KLINE_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"


class EastmoneySource(HttpSourceBase):
    key = "eastmoney"
    label = "东方财富"
    supports_batch = True
    encoding = "utf-8"
    # 东财按 TLS 指纹拦截非浏览器客户端, https 会直接断连 —— 允许降级到 http
    allow_plaintext_fallback = True

    def build_url(self, symbols: list[str]) -> str:
        secids = ",".join(
            to_eastmoney_secid(*split_symbol(s)) for s in symbols
        )
        return (
            "https://push2.eastmoney.com/api/qt/ulist.np/get"
            f"?secids={secids}&fields={QUOTE_FIELDS}&fltt=2"
        )

    async def fetch_quotes(self, symbols: list[str], timeout: float) -> list[FreeQuote]:
        try:
            payload = await self._get_json(self.build_url(symbols), timeout)
            return self.parse_quotes(payload)
        except SourceFetchError as exc:
            # 批量端点被限流/下线 → 走日K 降级路径
            fallback = await self._fetch_quotes_via_daily(symbols, timeout)
            if fallback:
                logger.info(
                    "eastmoney batch quote unavailable (%s), fell back to daily bars for %d symbols",
                    exc,
                    len(fallback),
                )
                return fallback
            raise

    # ---- 降级: 逐只日K 快照 ----

    #: 降级路径一次最多处理多少只(逐只请求, 不能无限打)
    #: 东财人气榜一页 100 只, 保险丝需覆盖它, 否则降级直接放弃
    FALLBACK_MAX_SYMBOLS = 120
    #: 降级路径并发数
    FALLBACK_CONCURRENCY = 6

    def build_snapshot_url(self, symbol: str) -> str:
        """末根日 K 的 URL(不复权, 与新浪/腾讯的现价口径一致)."""
        secid = to_eastmoney_secid(*split_symbol(symbol))
        return (
            "https://push2his.eastmoney.com/api/qt/stock/kline/get"
            f"?secid={secid}&klt=101&fqt=0&lmt=1&end=20500101"
            f"&fields1={KLINE_FIELDS1}&fields2={KLINE_FIELDS2}"
        )

    async def _fetch_quotes_via_daily(
        self, symbols: list[str], timeout: float
    ) -> list[FreeQuote]:
        if not symbols or len(symbols) > self.FALLBACK_MAX_SYMBOLS:
            return []
        sem = asyncio.Semaphore(self.FALLBACK_CONCURRENCY)

        async def _one(symbol: str) -> FreeQuote | None:
            async with sem:
                try:
                    payload = await self._get_json(
                        self.build_snapshot_url(symbol), timeout
                    )
                    return self.parse_snapshot(payload, symbol)
                except SourceFetchError as exc:
                    logger.info("eastmoney daily fallback failed for %s: %s", symbol, exc)
                    return None

        results = await asyncio.gather(*(_one(s) for s in symbols))
        return [r for r in results if r is not None]

    def parse_snapshot(self, payload: object, symbol: str) -> FreeQuote:
        """把末根日 K 还原成实时快照. 纯函数, 可离线测试."""
        if not isinstance(payload, dict):
            raise SourceFetchError("eastmoney kline payload is not an object")
        data = payload.get("data") or {}
        klines = data.get("klines") or []
        if not isinstance(klines, list) or not klines:
            raise SourceFetchError(f"eastmoney kline empty for {symbol}")
        parts = str(klines[-1]).split(",")
        if len(parts) < 8:
            raise SourceFetchError(f"eastmoney kline row too short for {symbol}")

        try:
            day = datetime.strptime(parts[0], "%Y-%m-%d").date()
        except ValueError:
            raise SourceFetchError(f"eastmoney kline bad date: {parts[0]!r}") from None

        last_price = to_float(parts[2]) or 0.0
        change_pct = to_float(parts[8]) if len(parts) > 8 else None
        # 昨收取交易所参考价: 现价 / (1 + 涨跌幅). 与新浪/腾讯的 close 字段一致.
        prev_close = None
        if change_pct is not None and last_price > 0 and change_pct > -100.0:
            prev_close = last_price / (1.0 + change_pct / 100.0)

        if prev_close is None:
            # 没有涨跌幅字段时退回"上一根日K的收盘", 但当前只取末根, 拿不到
            raise SourceFetchError(f"eastmoney kline cannot derive prev_close for {symbol}")

        quote = build_quote(
            symbol=symbol,
            source=self.key,
            name=str(data.get("name") or "").strip() or None,
            last_price=last_price,
            prev_close=prev_close,
            open_price=to_float(parts[1]),
            high=to_float(parts[3]),
            low=to_float(parts[4]),
            volume_lots=to_int(parts[5]),
            amount_yuan=to_float(parts[6]),
            change_pct_ratio=pct_to_ratio(change_pct),
            change_amount=to_float(parts[9]) if len(parts) > 9 else None,
            amplitude_ratio=pct_to_ratio(to_float(parts[7])),
            turnover_ratio=pct_to_ratio(to_float(parts[10])) if len(parts) > 10 else None,
            quote_ts_ms=int(datetime.now(tz=CN_TZ).timestamp() * 1000),
            data_date=day.isoformat(),
        )
        if not has_price(quote):
            raise SourceFetchError(f"eastmoney kline has no price for {symbol}")
        self._assert_fresh(quote, day)
        return quote

    @staticmethod
    def _assert_fresh(quote: FreeQuote, day: date) -> None:
        """开盘时段内拿到的必须是今天的 bar, 否则是陈旧数据.

        降级路径只有末根日 K, 拿不到"上一根"来交叉验证. 如果现在是交易时段
        而这根 K 不是今天的, 说明日 K 还没更新(或接口返回了旧数据) —— 这时
        **不能**把它当实时快照用, 否则会拿昨收冒充现价.

        非交易时段(周末/收盘后)拿到上一交易日的 bar 是**正常**的, 与新浪/腾讯
        行为一致, 不算陈旧.
        """
        from app.markets import is_trading_now

        if not is_trading_now("cn"):
            return
        today = datetime.now(tz=CN_TZ).date()
        if day != today:
            raise SourceFetchError(
                f"eastmoney daily bar is stale: {day.isoformat()} != {today.isoformat()}"
            )

    def parse_quotes(self, payload: object) -> list[FreeQuote]:
        """解析 ulist.np 响应. 纯函数, 可离线测试."""
        if not isinstance(payload, dict):
            raise SourceFetchError("eastmoney payload is not an object")
        rows = ((payload.get("data") or {}).get("diff")) or []
        if not isinstance(rows, list):
            raise SourceFetchError("eastmoney diff is not a list")
        out: list[FreeQuote] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            code = str(row.get("f12") or "").strip()
            if not code:
                continue
            try:
                symbol = from_eastmoney(code, int(row.get("f13") or 0))
            except (ValueError, TypeError):
                continue
            quote = build_quote(
                symbol=symbol,
                source=self.key,
                name=str(row.get("f14") or "").strip() or None,
                last_price=to_float(row.get("f2")),
                prev_close=to_float(row.get("f18")),
                open_price=None,
                high=None,
                low=None,
                volume_lots=to_int(row.get("f5")),
                amount_yuan=to_float(row.get("f6")),
                change_pct_ratio=pct_to_ratio(row.get("f3")),
                turnover_ratio=pct_to_ratio(row.get("f8")),
                quote_ts_ms=int(datetime.now(tz=CN_TZ).timestamp() * 1000),
            )
            if has_price(quote):
                out.append(quote)
        if not out:
            raise SourceFetchError("eastmoney returned no usable quote rows")
        return out

    # ---- 分时 ----

    def build_intraday_url(self, symbol: str) -> str:
        secid = to_eastmoney_secid(*split_symbol(symbol))
        return (
            "https://push2.eastmoney.com/api/qt/stock/trends2/get"
            f"?secid={secid}&ndays=1&iscr=0&iscca=0"
            f"&fields1={TREND_FIELDS1}&fields2={TREND_FIELDS2}"
        )

    async def fetch_intraday(
        self, symbols: list[str], timeout: float
    ) -> list[IntradayBar]:
        out: list[IntradayBar] = []
        for symbol in symbols:
            payload = await self._get_json(self.build_intraday_url(symbol), timeout)
            out.extend(self.parse_intraday(payload, symbol))
        return out

    def parse_intraday(self, payload: object, symbol: str) -> list[IntradayBar]:
        """解析 trends2 响应. 纯函数, 可离线测试."""
        if not isinstance(payload, dict):
            raise SourceFetchError("eastmoney trends payload is not an object")
        data = payload.get("data") or {}
        trends = data.get("trends") or []
        if not isinstance(trends, list) or not trends:
            raise SourceFetchError(f"eastmoney trends empty for {symbol}")
        out: list[IntradayBar] = []
        for line in trends:
            parts = str(line).split(",")
            if len(parts) < 8:
                continue
            try:
                when = datetime.strptime(parts[0], "%Y-%m-%d %H:%M").replace(
                    tzinfo=CN_TZ
                )
            except ValueError:
                continue
            volume = to_float(parts[5]) or 0.0
            out.append(
                IntradayBar(
                    symbol=symbol,
                    datetime=when,
                    open=to_float(parts[1]) or 0.0,
                    high=to_float(parts[3]) or 0.0,
                    low=to_float(parts[4]) or 0.0,
                    close=to_float(parts[2]) or 0.0,
                    volume=int(volume),
                    amount=to_float(parts[6]) or 0.0,
                    avg_price=to_float(parts[7]),
                    source=self.key,
                )
            )
        if not out:
            raise SourceFetchError(f"eastmoney trends produced no rows for {symbol}")
        return out

    # ---- 日 K(前复权) ----

    def build_daily_url(self, symbol: str, begin: str, end: str) -> str:
        secid = to_eastmoney_secid(*split_symbol(symbol))
        return (
            "https://push2his.eastmoney.com/api/qt/stock/kline/get"
            f"?secid={secid}&klt=101&fqt=1&beg={begin}&end={end}"
            f"&fields1={KLINE_FIELDS1}&fields2={KLINE_FIELDS2}"
        )

    async def fetch_daily(self, symbols: list[str], timeout: float) -> list[DailyBar]:
        out: list[DailyBar] = []
        for symbol in symbols:
            url = self.build_daily_url(symbol, "20200101", "20500101")
            payload = await self._get_json(url, timeout)
            out.extend(self.parse_daily(payload, symbol))
        return out

    def parse_daily(self, payload: object, symbol: str) -> list[DailyBar]:
        """解析 push2his 日 K 响应. 纯函数, 可离线测试."""
        if not isinstance(payload, dict):
            raise SourceFetchError("eastmoney kline payload is not an object")
        data = payload.get("data") or {}
        klines = data.get("klines") or []
        if not isinstance(klines, list) or not klines:
            raise SourceFetchError(f"eastmoney kline empty for {symbol}")
        out: list[DailyBar] = []
        for line in klines:
            parts = str(line).split(",")
            if len(parts) < 7:
                continue
            try:
                day = datetime.strptime(parts[0], "%Y-%m-%d").date()
            except ValueError:
                continue
            out.append(
                DailyBar(
                    symbol=symbol,
                    date=day,
                    open=to_float(parts[1]) or 0.0,
                    high=to_float(parts[3]) or 0.0,
                    low=to_float(parts[4]) or 0.0,
                    close=to_float(parts[2]) or 0.0,
                    volume=int(to_float(parts[5]) or 0.0),
                    amount=to_float(parts[6]) or 0.0,
                    adjust="qfq",
                    source=self.key,
                )
            )
        if not out:
            raise SourceFetchError(f"eastmoney kline produced no rows for {symbol}")
        return out
