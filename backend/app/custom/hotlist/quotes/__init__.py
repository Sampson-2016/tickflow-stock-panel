"""热门榜自带的数据源适配器(精简版, 仅东财行情源)."""
from __future__ import annotations

from app.custom.hotlist.quotes.base import HttpSourceBase
from app.custom.hotlist.quotes.eastmoney import EastmoneySource

__all__ = ["EastmoneySource", "HttpSourceBase"]
