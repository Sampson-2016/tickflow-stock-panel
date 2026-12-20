"""实时网关: 真正打源站, 把响应交给 :mod:`app.custom.hotlist.sources` 解析。

与项目「A股免费实时行情」共用东财行情源(:class:`EastmoneySource`)给东财人气榜
补名称/涨跌幅/现价 —— 东财人气榜接口本身只返回代码与名次。

雪球热股榜需要登录态: 未配置 ``HOTLIST_XQ_COOKIE`` 时会明确失败并提示,
由服务层降级为"该榜不可用", 不会静默产出空榜。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

import httpx

from app.custom.hotlist.model import HotList, HotListItem, PlateItem
from app.custom.hotlist.sources import (
    HotListFetchError,
    ListSpec,
    parse_em_rank,
    parse_ths_plate,
    parse_ths_stock,
    parse_xq_hot,
)
from app.custom.hotlist.contracts import FreeQuote, SourceFetchError
from app.custom.hotlist.quotes.eastmoney import EastmoneySource

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

THS_STOCK_ENDPOINT = "https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/stock"
THS_PLATE_ENDPOINT = "https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/plate"
EM_RANK_ENDPOINT = "https://emappdata.eastmoney.com/stockrank/getAllCurrentList"
XQ_HOT_ENDPOINT = "https://stock.xueqiu.com/v5/stock/hot_stock/list.json"

EM_RANK_BODY: dict[str, Any] = {
    "appId": "jg9001",
    "globalId": "786e4c21-70dc-435a-93bb-38",
    "marketType": "",
    "pageNo": 1,
    "pageSize": 100,
}

DEFAULT_TIMEOUT = 6.0
RETRY_DELAY = 1.0
THS_SPACING = 0.5
XQ_COOKIE_ENV = "HOTLIST_XQ_COOKIE"

#: 同花顺网页端调用这些接口时带的请求头; 缺失时更容易被限流断连。
THS_HEADERS: dict[str, str] = {
    "Referer": "https://eq.10jqka.com.cn/",
    "Accept": "application/json, text/plain, */*",
}


def _xq_cookie_from_env_file() -> str:
    """从项目 .env 文件读雪球 cookie。

    .env 由 pydantic Settings 加载, 不会导出到 os.environ, 而 LiveGateway
    只读 os.getenv —— 这里兜底解析一次, 让用户只需在 .env 里配置即可。
    """
    try:
        from dotenv import dotenv_values

        from app.config import _ENV_FILE

        return str(dotenv_values(_ENV_FILE, encoding="utf-8", interpolate=False).get(XQ_COOKIE_ENV) or "")
    except Exception:
        return ""


class LiveGateway:
    """打真实源站的热榜网关。"""

    def __init__(self, *, timeout: float = DEFAULT_TIMEOUT, xq_cookie: str | None = None) -> None:
        self._client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        self._xq_cookie = (xq_cookie or os.getenv(XQ_COOKIE_ENV, "") or _xq_cookie_from_env_file()).strip() or None
        self._warnings: list[dict] = []
        #: 同花顺同一主机并发请求会被断连, 三个端点串行化 + 失败重试一次。
        self._ths_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._client.aclose()

    def drain_warnings(self) -> list[dict]:
        """取走本轮产生的降级提示(例如行情补全失败)。"""
        out = self._warnings
        self._warnings = []
        return out

    # ── 榜单 ──────────────────────────────────────────────────────────

    async def fetch_list(self, spec: ListSpec) -> HotList:
        if spec.kind in ("ths_day", "ths_hour"):
            period = "day" if spec.kind == "ths_day" else "hour"
            async with self._ths_lock:
                payload = await self._get_json(
                    THS_STOCK_ENDPOINT,
                    params={"stock_type": "a", "type": period, "list_type": "normal"},
                    headers=THS_HEADERS,
                )
                await asyncio.sleep(THS_SPACING)
            return parse_ths_stock(payload, key=spec.key, name=spec.name, weight=spec.weight)
        if spec.kind == "em":
            return await self._fetch_em(spec)
        if spec.kind == "xq":
            return await self._fetch_xq(spec)
        raise HotListFetchError(f"未知榜单类型: {spec.kind}")

    async def fetch_plates(self) -> list[PlateItem]:
        async with self._ths_lock:
            payload = await self._get_json(
                THS_PLATE_ENDPOINT, params={"type": "concept"}, headers=THS_HEADERS
            )
            await asyncio.sleep(THS_SPACING)
        return parse_ths_plate(payload)

    # ── 各源 ──────────────────────────────────────────────────────────

    async def _fetch_em(self, spec: ListSpec) -> HotList:
        rows = parse_em_rank(await self._post_json(EM_RANK_ENDPOINT, EM_RANK_BODY))
        quotes = await self._em_quotes(spec, [row.symbol for row in rows])
        items = tuple(
            HotListItem(
                rank=row.rank,
                symbol=row.symbol,
                name=(quotes[row.symbol].name or "") if row.symbol in quotes else "",
                change_pct=quotes[row.symbol].change_pct if row.symbol in quotes else None,
                rank_chg=row.rank_chg,
                price=quotes[row.symbol].last_price if row.symbol in quotes else None,
            )
            for row in rows
        )
        return HotList(
            key=spec.key, name=spec.name, source=spec.source, weight=spec.weight, items=items
        )

    async def _em_quotes(self, spec: ListSpec, symbols: list[str]) -> dict[str, FreeQuote]:
        """用项目免费行情源补名称/涨跌幅/现价。失败时降级为"只有名次", 并显式告警。"""
        try:
            fetched = await EastmoneySource(client=self._client).fetch_quotes(
                symbols, DEFAULT_TIMEOUT
            )
        except (SourceFetchError, httpx.HTTPError) as exc:
            logger.warning("hotlist eastmoney quote enrichment failed: %s", exc)
            self._warnings.append(
                {
                    "key": spec.key,
                    "name": spec.name,
                    "message": f"东财行情补全失败, 名称/涨跌幅缺失: {exc}",
                }
            )
            return {}
        return {quote.symbol: quote for quote in fetched}

    async def _fetch_xq(self, spec: ListSpec) -> HotList:
        headers = {"Referer": "https://xueqiu.com/hq"}
        if self._xq_cookie:
            headers["Cookie"] = self._xq_cookie
        # 雪球鉴权失败时返回 400 + JSON 错误体, 交给解析器产出可读原因(并提示 cookie)。
        # type=12: 热门股榜; 只取前 8, 排名 8 以后的丢弃。
        payload = await self._get_json(
            XQ_HOT_ENDPOINT,
            params={"page": 1, "size": 8, "_type": 12, "type": 12, "include": 1},
            headers=headers,
            allow_error_status=True,
        )
        try:
            return parse_xq_hot(payload, key=spec.key, name=spec.name, weight=spec.weight)
        except HotListFetchError as exc:
            raise HotListFetchError(
                f"{exc}; 雪球热股榜需要登录态, 可设置环境变量 {XQ_COOKIE_ENV}"
            ) from exc

    # ── HTTP ──────────────────────────────────────────────────────────

    async def _get_json(
        self,
        url: str,
        *,
        params: dict | None = None,
        headers: dict | None = None,
        allow_error_status: bool = False,
    ) -> Any:
        resp = await self._request(
            lambda: self._client.get(url, params=params, headers=headers),
            url,
            allow_error_status=allow_error_status,
        )
        return self._decode(resp.text, url)

    async def _post_json(self, url: str, body: dict) -> Any:
        resp = await self._request(lambda: self._client.post(url, json=body), url)
        return self._decode(resp.text, url)

    async def _request(self, call, url: str, *, allow_error_status: bool = False):
        """传输层错误(断连/超时)重试一次; 4xx/5xx 不重试, 直接失败。"""
        last: Exception | None = None
        for attempt in range(2):
            try:
                resp = await call()
                if not allow_error_status:
                    resp.raise_for_status()
                return resp
            except httpx.HTTPStatusError as exc:
                raise HotListFetchError(f"请求失败 {url}: {exc}") from exc
            except httpx.TransportError as exc:
                last = exc
                if attempt == 0:
                    await asyncio.sleep(RETRY_DELAY)
        raise HotListFetchError(f"请求失败 {url}: {last}") from last

    @staticmethod
    def _decode(text: str, url: str) -> Any:
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise HotListFetchError(f"响应不是合法 JSON {url}: {exc}") from exc
