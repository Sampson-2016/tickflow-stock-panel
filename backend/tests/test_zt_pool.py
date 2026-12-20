"""Tests for app.services.zt_pool — 东财专题股池服务。"""
from __future__ import annotations

from unittest.mock import MagicMock

import httpx
import pytest

from app.services.zt_pool import (
    ZtPoolService,
    _fmt_hhmmss,
    _fmt_price,
    _norm_row,
    _summary,
)

_ZT_POOL = {
    "rc": 0,
    "data": {
        "tc": 3,
        "qdate": 20261218,
        "pool": [
            {
                "c": "002045", "m": 0, "n": "国光电器", "p": 13460, "zdp": 9.97,
                "amount": 916563536, "ltsz": 7562270591.72, "tshare": 7571023010.56,
                "hs": 12.12, "lbc": 3, "fbt": 92500, "lbt": 92500, "fund": 34993267,
                "zbc": 0, "hybk": "消费电子", "zttj": {"days": 9, "ct": 5},
            },
            {
                "c": "600519", "m": 1, "n": "示例股份", "p": 151640, "zdp": 10.01,
                "amount": 223599917, "ltsz": 1.315216e10, "tshare": 1.876021e10,
                "hs": 1.70, "lbc": 2, "fbt": 92500, "lbt": 93000, "fund": 296882783,
                "zbc": 1, "hybk": "白酒", "zttj": {"days": 2, "ct": 2},
            },
            {
                "c": "300001", "m": 0, "n": "示例创业", "p": 5000, "zdp": 19.98,
                "amount": 143132600, "ltsz": 2.777744e9, "tshare": 2.860141e9,
                "hs": 5.16, "lbc": 1, "fbt": 100000, "lbt": 143000, "fund": 334539815,
                "zbc": 2, "hybk": "半导体", "zttj": {"days": 1, "ct": 1},
            },
        ],
    },
}

_ZB_POOL = {"rc": 0, "data": {"tc": 1, "qdate": 20261218, "pool": [
    {"c": "600000", "m": 1, "n": "示例炸板", "p": 9000, "zdp": 5.0, "fund": 100, "zbc": 3},
]}}

_DT_POOL = {"rc": 0, "data": {"tc": 2, "qdate": 20261218, "pool": [
    {"c": "600001", "m": 1, "n": "示例跌停", "p": 8000, "zdp": -10.0},
    {"c": "600002", "m": 1, "n": "示例跌停2", "p": 7000, "zdp": -10.0},
]}}

_EMPTY = {"rc": 0, "data": None}


def _mock_json_resp(data: dict) -> MagicMock:
    resp = MagicMock()
    resp.json.return_value = data
    return resp


def _mock_client(responses: dict[str, dict]) -> MagicMock:
    """按 URL 片段路由的 mock httpx client。"""
    client = MagicMock()
    def get(url, params=None, **kw):
        for frag, data in responses.items():
            if frag in url:
                return _mock_json_resp(data)
        return _mock_json_resp(_EMPTY)
    client.get.side_effect = get
    return client


class TestFormat:
    def test_fmt_hhmmss(self):
        assert _fmt_hhmmss(92500) == "09:25:00"
        assert _fmt_hhmmss(143000) == "14:30:00"
        assert _fmt_hhmmss(None) is None
        assert _fmt_hhmmss(0) is None

    def test_fmt_price(self):
        # 上游价格单位为千分之一元 (13460 → 13.46 元)
        assert _fmt_price(13460) == pytest.approx(13.46)
        assert _fmt_price(5000) == pytest.approx(5.0)
        assert _fmt_price(None) is None
        assert _fmt_price(0) is None


class TestNormRow:
    def test_symbol_market_suffix(self):
        row = _norm_row(_ZT_POOL["data"]["pool"][0], None)
        assert row["symbol"] == "002045.SZ"
        assert row["code"] == "002045"
        assert row["price"] == pytest.approx(13.46)
        assert row["first_seal_time"] == "09:25:00"
        assert row["boards"] == 3
        assert row["zt_days"] == 9 and row["zt_count"] == 5

    def test_sh_suffix(self):
        row = _norm_row(_ZT_POOL["data"]["pool"][1], None)
        assert row["symbol"] == "600519.SH"


class TestSummary:
    def test_summary(self):
        zt = [_norm_row(r, None) for r in _ZT_POOL["data"]["pool"]]
        zb = [_norm_row(r, None) for r in _ZB_POOL["data"]["pool"]]
        dt = [_norm_row(r, None) for r in _DT_POOL["data"]["pool"]]
        s = _summary(zt, zb, dt)
        assert s["zt_count"] == 3
        assert s["zb_count"] == 1
        assert s["dt_count"] == 2
        # 封板率 = 涨停/(涨停+炸板) = 3/4
        assert s["seal_rate"] == pytest.approx(0.75)
        # 封单总额 = 34993267 + 296882783 + 334539815
        assert s["total_seal_amount"] == 34993267 + 296882783 + 334539815
        assert s["max_boards"] == 3
        assert s["lianban_count"] == 2   # 3板 + 2板
        assert s["yizi_count"] == 1      # 仅 fbt==lbt==09:25:00

    def test_summary_empty(self):
        s = _summary([], [], [])
        assert s["zt_count"] == 0
        assert s["seal_rate"] is None
        assert s["total_seal_amount"] == 0


class TestService:
    def test_fetch_full(self):
        svc = ZtPoolService(client=_mock_client({
            "getTopicZTPool": _ZT_POOL,
            "getTopicZBPool": _ZB_POOL,
            "getTopicDTPool": _DT_POOL,
        }))
        payload = svc.fetch("20261218")
        assert payload["as_of"] == "20261218"
        assert payload["degraded"] is False
        assert payload["failed_pools"] == []
        assert len(payload["pools"]["zt"]) == 3
        assert payload["pools"]["zt"][0]["symbol"] == "002045.SZ"
        assert payload["summary"]["zt_count"] == 3

    def test_pageindex_param(self):
        """分页参数名是 Pageindex (不是 page) — 该接口头号坑的回归测试。"""
        client = _mock_client({
            "getTopicZTPool": _ZT_POOL,
            "getTopicZBPool": _ZB_POOL,
            "getTopicDTPool": _DT_POOL,
        })
        svc = ZtPoolService(client=client)
        svc.fetch("20261218")
        for call in client.get.call_args_list:
            params = call.kwargs.get("params", {})
            assert "Pageindex" in params, f"缺少 Pageindex: {params}"
            assert "page" not in params
            assert params["pagesize"] == "10000"
            assert params["dpt"] == "wz.ztzt"

    def test_ttl_cache_hit(self):
        """TTL 内重复 fetch 不再打上游。"""
        client = _mock_client({
            "getTopicZTPool": _ZT_POOL,
            "getTopicZBPool": _ZB_POOL,
            "getTopicDTPool": _DT_POOL,
        })
        svc = ZtPoolService(client=client)
        svc.fetch("20261218")
        n_calls = client.get.call_count
        assert n_calls == 3
        svc.fetch("20261218")  # 应命中缓存
        assert client.get.call_count == 3

    def test_single_pool_degraded(self):
        """单池请求异常 → 空池降级 + degraded 标记, 其余池正常。"""
        def get(url, params=None, **kw):
            if "getTopicZBPool" in url:
                raise httpx.ConnectError("boom")
            for frag, data in {"getTopicZTPool": _ZT_POOL, "getTopicDTPool": _DT_POOL}.items():
                if frag in url:
                    return _mock_json_resp(data)
            return _mock_json_resp(_EMPTY)
        client = MagicMock()
        client.get.side_effect = get
        svc = ZtPoolService(client=client)
        payload = svc.fetch("20261218")
        assert payload["degraded"] is True
        assert payload["failed_pools"] == ["zb"]
        assert payload["pools"]["zb"] == []
        assert len(payload["pools"]["zt"]) == 3

    def test_all_pools_failed_raises(self):
        client = MagicMock()
        client.get.side_effect = httpx.ConnectError("boom")
        svc = ZtPoolService(client=client)
        with pytest.raises(RuntimeError):
            svc.fetch("20261218")
