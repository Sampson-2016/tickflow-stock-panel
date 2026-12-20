"""symbol 格式互转.

内部唯一真值是点后缀形式: ``600519.SH`` / ``000001.SZ`` / ``920285.BJ``.

上游各家格式不同, 且前缀/后缀/市场号都不同::

    新浪 / 腾讯   前缀式    sh600519 / sz000001 / bj920285
    东财          secid     1.600519(沪) / 0.000001(深) / 0.920285(京)
    同花顺        后缀式    hs_600519(沪/京) / sz_000001(深)

这些映射均为 2026-10-24 本机实测确认, 变更前请先重新验证.
"""

from __future__ import annotations

SH = "SH"
SZ = "SZ"
BJ = "BJ"

EXCHANGES = (SH, SZ, BJ)

#: 北交所号段(含 2023 年起启用的 920xxx 新号段)
_BJ_PREFIXES = ("43", "83", "87", "88", "92")
#: 上交所(主板/科创/B 股/基金)
_SH_PREFIXES = ("60", "68", "689", "90", "5")
#: 深交所(主板/创业板/B 股/基金)
_SZ_PREFIXES = ("00", "30", "20", "1")

#: 同花顺前缀映射: 沪/京走 hs_, 深走 sz_
_THS_PREFIX = {SH: "hs", BJ: "hs", SZ: "sz"}


def detect_exchange(code: str) -> str:
    """按代码段推断交易所.

    Raises:
        ValueError: 代码格式非法或号段无法识别.
    """
    if len(code) != 6 or not code.isdigit():
        raise ValueError(f"invalid stock code: {code!r}")
    if code.startswith(_BJ_PREFIXES):
        return BJ
    if code.startswith(_SH_PREFIXES):
        return SH
    if code.startswith(_SZ_PREFIXES):
        return SZ
    raise ValueError(f"cannot detect exchange for code: {code!r}")


def _prefix_exchange(prefix: str) -> str:
    mapping = {"sh": SH, "sz": SZ, "bj": BJ}
    key = prefix.lower()
    if key not in mapping:
        raise ValueError(f"unknown exchange prefix: {prefix!r}")
    return mapping[key]


def split_symbol(symbol: str) -> tuple[str, str]:
    """拆出 (代码, 交易所).

    支持内部格式 ``600519.SH`` 与上游前缀格式 ``sh600519``.
    """
    text = symbol.strip().upper()
    if not text:
        raise ValueError("empty symbol")
    if "." in text:
        code, _, exchange = text.partition(".")
        exchange = exchange.strip()
        if exchange not in EXCHANGES:
            raise ValueError(f"unknown exchange in symbol: {symbol!r}")
        return code, exchange
    if len(text) == 8 and text[:2].isalpha():
        return text[2:], _prefix_exchange(text[:2])
    return text, detect_exchange(text)


def to_dotted(code: str, exchange: str) -> str:
    """转成内部格式 ``600519.SH``."""
    return f"{code}.{exchange}"


def to_prefixed(code: str, exchange: str) -> str:
    """转成新浪/腾讯的前缀格式 ``sh600519``."""
    return f"{exchange.lower()}{code}"


def to_eastmoney_secid(code: str, exchange: str) -> str:
    """转成东财 secid.

    东财市场号 f13: 1=沪, 0=深与京(北交所统一用 0).
    """
    market = "1" if exchange == SH else "0"
    return f"{market}.{code}"


def to_ths(code: str, exchange: str) -> str:
    """转成同花顺格式 ``hs_600519``."""
    return f"{_THS_PREFIX[exchange]}_{code}"


def from_eastmoney(code: str, market: int) -> str:
    """东财 f12+f13 反查内部 symbol."""
    text = str(code).strip()
    if len(text) != 6 or not text.isdigit():
        raise ValueError(f"invalid eastmoney code: {code!r}")
    if int(market) == 1:
        return to_dotted(text, SH)
    if text.startswith(_BJ_PREFIXES):
        return to_dotted(text, BJ)
    return to_dotted(text, SZ)
