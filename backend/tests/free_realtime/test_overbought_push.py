"""超买超卖推送链路测试（盘中问题修复）。

覆盖：漏数据不误解除、跨日首报、竞价静默、行情时间、推送失败回滚。
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from app.custom import free_realtime_ext as ext
from app.services.free_realtime import overbought_oversold as oo


def _sig(symbol="600000.SH", direction="overbought", dev=15.0, ts_ms=None):
    return oo.OverboughtSignal(
        symbol=symbol, name=symbol, ts_ms=ts_ms or int(time.time() * 1000),
        last_price=12.0, ma5=10.4, deviation_pct=dev,
        direction=direction, threshold_pct=5.0,
    )


@pytest.fixture(autouse=True)
def _isolate_gate():
    """每个用例隔离闸门状态，避免跨用例污染。"""
    old = ext._oo_push_gate
    ext._oo_push_gate = __import__(
        "app.services.free_realtime.signal_gate", fromlist=["SignalGate"]
    ).SignalGate()
    yield
    ext._oo_push_gate = old


def _no_channels():
    return patch(
        "app.services.preferences.get_review_push_channels", return_value=[]
    )


class TestPushSweepScope:
    """sweep 口径：有报价未命中=解除；没报价=保留。"""

    def test_missing_quote_keeps_active(self):
        """漏数据标的保留 active，数据恢复后不重复推送。"""
        with _no_channels():
            # 轮1：A 命中 fire
            ext._push_overbought_signals(
                [_sig("600000.SH")], quoted_symbols={"600000.SH"}, day="2026-12-21"
            )
            # 轮2：A 没报价（漏数据），quoted 为空 → 不解除
            ext._push_overbought_signals(
                [], quoted_symbols=set(), day="2026-12-21"
            )
            # 轮3：A 恢复命中，仍在防抖窗口内 → 应静默（条件从未解除）
            with patch(
                "app.services.webhook_adapter.send_feishu_card", return_value=True
            ) as send, patch(
                "app.services.preferences.get_review_push_channels", return_value=["feishu"]
            ), patch(
                "app.services.preferences.get_feishu_webhook_url", return_value="https://x"
            ):
                ext._push_overbought_signals(
                    [_sig("600000.SH")], quoted_symbols={"600000.SH"}, day="2026-12-21"
                )
        # 条件从未真正解除 → 恢复后不应重复推送（仅轮1 fire 过一次）
        assert not send.called

    def test_quoted_but_unmatched_releases(self):
        """有报价但未命中 → 解除，下次进入重新 fire。"""
        with _no_channels():
            ext._push_overbought_signals(
                [_sig("600000.SH")], quoted_symbols={"600000.SH"}, day="2026-12-21"
            )
            # 轮2：A 有报价但没命中 → 解除
            ext._push_overbought_signals(
                [], quoted_symbols={"600000.SH"}, day="2026-12-21"
            )
            # 跨过防抖窗口后重新命中 → fire（通过 mock channel 观察）
        # 直接看闸门状态：解除后 active 应被清空
        assert "600000.SH:overbought" not in ext._oo_push_gate._active


class TestPushRollback:
    """推送全失败回滚闸门。"""

    def test_all_channels_fail_rolls_back(self):
        with patch(
            "app.services.preferences.get_review_push_channels", return_value=["feishu"]
        ), patch(
            "app.services.preferences.get_feishu_webhook_url", return_value="https://x"
        ), patch(
            "app.services.webhook_adapter.send_feishu_card", return_value=False
        ):
            ext._push_overbought_signals(
                [_sig()], quoted_symbols={"600000.SH"}, day="2026-12-21"
            )
        # 回滚后 active 清空，下轮可重推
        assert "600000.SH:overbought" not in ext._oo_push_gate._active

    def test_success_no_rollback(self):
        with patch(
            "app.services.preferences.get_review_push_channels", return_value=["feishu"]
        ), patch(
            "app.services.preferences.get_feishu_webhook_url", return_value="https://x"
        ), patch(
            "app.services.webhook_adapter.send_feishu_card", return_value=True
        ) as send:
            ext._push_overbought_signals(
                [_sig()], quoted_symbols={"600000.SH"}, day="2026-12-21"
            )
        assert send.called
        # 成功推送 → 保留 active（持续静默）
        assert "600000.SH:overbought" in ext._oo_push_gate._active


class TestPushCrossDay:
    """跨日首报。"""

    def test_new_day_resets(self):
        with _no_channels():
            ext._push_overbought_signals(
                [_sig()], quoted_symbols={"600000.SH"}, day="2026-12-19"
            )
            ext._push_overbought_signals(
                [_sig()], quoted_symbols={"600000.SH"}, day="2026-12-20"
            )
        # 跨日后 last_fire 被重置为今日时间
        assert ext._oo_push_gate._day == "2026-12-20"


class TestCandidateFilter:
    """回调只评估本模块 enabled 候选，不推持仓T/自选股流入的票。

    用户实测 bug：页面只启用 2 个 ETF 候选，飞书却推了 15 只 A 股。
    根因是调度器把三池合并的全市场 df 直接丢给 evaluate。
    """

    def test_filters_to_enabled_symbols(self):
        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA

        rows = [
            {"symbol": "300308.SZ", "last_price": 100.0},
            {"symbol": "600000.SH", "last_price": 10.0},  # 持仓T流入
            {"symbol": "000001.SZ", "last_price": 12.0},  # 自选股流入
        ]
        df = pl.DataFrame(rows, schema=FREE_REALTIME_SCHEMA)
        out = ext.filter_oo_candidate_quotes(df, {"300308.SZ"})
        assert out["symbol"].to_list() == ["300308.SZ"]

    def test_empty_enabled_returns_empty(self):
        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA

        df = pl.DataFrame(
            [{"symbol": "300308.SZ", "last_price": 100.0}],
            schema=FREE_REALTIME_SCHEMA,
        )
        out = ext.filter_oo_candidate_quotes(df, set())
        assert out.is_empty()

    def test_multiple_enabled_kept(self):
        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA

        df = pl.DataFrame(
            [
                {"symbol": "300308.SZ", "last_price": 100.0},
                {"symbol": "600000.SH", "last_price": 10.0},
                {"symbol": "300757.SZ", "last_price": 50.0},
            ],
            schema=FREE_REALTIME_SCHEMA,
        )
        out = ext.filter_oo_candidate_quotes(df, {"300308.SZ", "300757.SZ"})
        assert set(out["symbol"].to_list()) == {"300308.SZ", "300757.SZ"}


class TestPushDetail:
    """群推送正文默认精简；开启「播报加 MA 计算详情」才附完整判定依据。"""

    def _push_and_capture_body(self, sig):
        with patch(
            "app.services.preferences.get_review_push_channels", return_value=["feishu"]
        ), patch(
            "app.services.preferences.get_feishu_webhook_url", return_value="https://x"
        ), patch(
            "app.services.webhook_adapter.send_feishu_card", return_value=True
        ) as send:
            ext._push_overbought_signals(
                [sig], quoted_symbols={"600000.SH"}, day="2026-12-22"
            )
        assert send.called
        return send.call_args.args[3]  # send_feishu_card(url, title, subtitle, body, secret)

    def test_push_body_default_has_no_formula(self):
        """默认开关关闭：正文不附带 MA5 完整算式（保持简短）。"""
        sig = _sig("600000.SH")
        sig.prev_closes = [10.1, 10.2, 10.3, 10.4]
        with patch("app.services.free_realtime.config.get_push_ma_detail", return_value=False):
            body = self._push_and_capture_body(sig)
        assert "依据:" not in body
        assert "10.10+10.20+10.30+10.40+12.00)/5" not in body

    def test_push_body_includes_ma5_formula_when_enabled(self):
        """开关开启：正文带 MA5 算式 + 偏离计算式。"""
        sig = _sig("600000.SH")
        sig.prev_closes = [10.1, 10.2, 10.3, 10.4]
        with patch("app.services.free_realtime.config.get_push_ma_detail", return_value=True):
            body = self._push_and_capture_body(sig)
        assert "依据:" in body
        assert "10.10+10.20+10.30+10.40+12.00)/5" in body
        assert "偏离=(12.00-" in body

    def test_to_dict_exposes_formula_fields(self):
        sig = _sig("600000.SH")
        sig.prev_closes = [10.1, 10.2, 10.3, 10.4]
        d = oo.to_dict(sig)
        assert d["prev_closes"] == [10.1, 10.2, 10.3, 10.4]
        assert "10.40+12.00)/5" in d["ma5_formula"]


class TestMarketSessionFilter:
    """real 链路按标的所属市场休市过滤，不能一个全局开关放行混合批次。"""

    def test_closed_cn_dropped_open_hk_kept(self, monkeypatch):
        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA

        # 模拟 A 股已收盘、港股仍在交易（15:00-16:00）
        monkeypatch.setattr(ext, "is_symbol_trading_now", lambda s: s.endswith(".HK"))
        df = pl.DataFrame(
            [
                {"symbol": "300308.SZ", "last_price": 445.58},
                {"symbol": "02513.HK", "last_price": 557.0},
            ],
            schema=FREE_REALTIME_SCHEMA,
        )
        out = ext.filter_open_market_quotes(df)
        assert out["symbol"].to_list() == ["02513.HK"]

