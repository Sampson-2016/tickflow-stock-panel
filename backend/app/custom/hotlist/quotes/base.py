"""HTTP 行情源基类.

统一处理: 请求头/Referer/超时/编码解码/异常包装.

约定: **任何失败都必须抛 :class:`SourceFetchError`**, 不允许返回空列表或 None,
否则熔断器无法感知失败.
"""
from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from app.custom.hotlist.contracts import SourceFetchError

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

MAX_TIMEOUT = 3.0
"""单次请求超时上限(秒). 免费源没有 SLA, 慢请求直接放弃, 下一轮再来."""


class HttpSourceBase:
    """HTTP 行情源基类."""

    key: str = ""
    label: str = ""
    supports_batch: bool = True
    encoding: str = "utf-8"
    referer: str | None = None
    allow_plaintext_fallback: bool = False
    """允许在 https 失败后降级到 http 重试.

    东方财富对**非浏览器客户端的 TLS 指纹**做了拦截: 同样的 URL, curl 能通,
    Python(ssl/httpx) 走 https 会被直接断连(``RemoteProtocolError: Server
    disconnected without sending a response``), 换带序号的镜像主机也一样.
    同一接口走 http 则稳定可用.

    只对**公开、无鉴权**的行情接口开启 —— 数据没有机密性, 且同一份数据还有
    另外三个源做交叉校验. 降级会打 WARNING 日志, 便于事后追溯.
    """

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client
        self._owns_client = client is None

    # ---- HTTP ----

    def _headers(self) -> dict[str, str]:
        headers = {"User-Agent": USER_AGENT}
        if self.referer:
            headers["Referer"] = self.referer
        return headers

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=MAX_TIMEOUT,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
                follow_redirects=True,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def _get_text_once(self, url: str, timeout: float) -> str:
        client = await self._get_client()
        try:
            resp = await client.get(
                url, headers=self._headers(), timeout=min(timeout, MAX_TIMEOUT)
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise SourceFetchError(f"{self.key} request failed: {exc}") from exc
        return resp.content.decode(self.encoding, errors="ignore")

    async def _get_text(self, url: str, timeout: float) -> str:
        try:
            return await self._get_text_once(url, timeout)
        except SourceFetchError:
            if not self.allow_plaintext_fallback or not url.startswith("https://"):
                raise
            plain = "http://" + url[len("https://") :]
            logger.warning(
                "%s https failed, retrying over http: %s", self.key, url
            )
            return await self._get_text_once(plain, timeout)

    async def _get_json(self, url: str, timeout: float) -> Any:
        text = await self._get_text(url, timeout)
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise SourceFetchError(
                f"{self.key} returned invalid json: {exc}; head={text[:120]!r}"
            ) from exc

    # ---- 契约方法(子类实现) ----

    async def fetch_quotes(self, symbols: list[str], timeout: float) -> list:
        raise NotImplementedError

    async def fetch_intraday(self, symbols: list[str], timeout: float) -> list:
        raise SourceFetchError(f"{self.key} does not support intraday")

    async def fetch_daily(self, symbols: list[str], timeout: float) -> list:
        raise SourceFetchError(f"{self.key} does not support daily bars")
