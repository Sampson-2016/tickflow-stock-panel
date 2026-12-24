"""Tests for app.custom.easyquotation_t_signal.

策略:
  - 不依赖真实 easyquotation, 不依赖真实 webhook, 不依赖真实 watchlist / preferences。
  - 通过 monkeypatch / fixture 注入桩实现, 验证业务逻辑与边界。
  - SignalEvaluator 三件套规则必须有数值断言 (避免「返回了 N 条就 pass」的无效覆盖)。
"""
from __future__ import annotations

import json
import sys
import types
from datetime import datetime

import pytest

# ── fixtures ────────────────────────────────────────────────


@pytest.fixture
def tmp_data_dir(tmp_path, monkeypatch):
    """重定向 settings.data_dir 到 tmp_path, 隔离文件落盘。"""
    from app.config import settings
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return tmp_path


@pytest.fixture
def fresh_module(tmp_data_dir, monkeypatch):
    """重置模块级单例, 让每个测试干净开始。"""
    import app.custom.easyquotation_t_signal as mod
    # 停掉上一个 fixture 创建的 POLLER 后台线程, 避免 daemon 线程在测试间残留
    try:
        old = mod.POLLER
        if old.running:
            old.stop()
    except Exception:
        pass
    monkeypatch.setattr(mod, "POLLER", mod.TSignalPoller())
    return mod


# ── helpers ────────────────────────────────────────────────


def _quote(symbol: str, **fields) -> dict:
    """构造一条 easyquotation 风格 quote dict。"""
    base = {"name": "测试股", "now": 10.0, "close": 10.0, "open": 10.0, "high": 10.5, "low": 9.8,
            "volume": 100000.0, "turnover": 10000,
            "bid1": 9.99, "bid1_volume": 100, "ask1": 10.01, "ask1_volume": 100}
    base.update(fields)
    return base


def _legacy_cfg(mod) -> dict:
    """默认策略已切换为回归/网格类; 旧三件套单测显式启用各自策略。"""
    return {
        **mod.DEFAULT_CONFIG,
        "strategies": [
            "price_change",
            "volume_surge",
            "big_order_imbalance",
            "vwap_revert",
            "rsi_extreme",
            "range_break",
        ],
    }


# ── 配置 ──────────────────────────────────────────────────


class TestConfig:
    def test_default_config_has_all_keys(self, fresh_module):
        cfg = fresh_module.load_config()
        assert set(cfg.keys()) == fresh_module.CONFIG_KEYS
        assert cfg["auto_push_to_feishu"] is True
        assert cfg["trading_hours_only"] is True
        assert cfg["price_change_pct_threshold"] == 3.0
        assert cfg["volume_ratio_threshold"] == 5.0
        assert cfg["big_order_imbalance_threshold"] == 0.5
        assert cfg["cooldown_seconds"] == 90
        assert cfg["min_symbol_interval_sec"] == 180
        assert cfg["max_daily_signals_per_symbol"] == 10
        assert cfg["strategies"] == [
            "vwap_revert",
            "boll_revert",
            "grid",
            "rsi_extreme",
            "volume_divergence",
            "big_order_imbalance",
        ]

    def test_save_config_persists_to_disk(self, fresh_module, tmp_data_dir):
        fresh_module.save_config({"auto_push_to_feishu": False, "interval_sec": 5})
        # 磁盘文件存在
        path = tmp_data_dir / "user_data" / "t_signal_config.json"
        assert path.exists()
        loaded = json.loads(path.read_text())
        assert loaded["auto_push_to_feishu"] is False
        assert loaded["interval_sec"] == 5
        # 未指定的字段保持默认
        assert loaded["price_change_pct_threshold"] == 3.0

    def test_save_config_rejects_unknown_keys_silently(self, fresh_module, tmp_data_dir):
        cleaned = fresh_module.save_config({"auto_push_to_feishu": False, "evil_field": "x"})
        assert "evil_field" not in cleaned
        assert cleaned["auto_push_to_feishu"] is False

    def test_save_config_validates_interval_sec(self, fresh_module):
        # 0 / 负数仍拒绝 (会让 sleep 死循环)
        with pytest.raises(ValueError, match="interval_sec"):
            fresh_module.save_config({"interval_sec": 0})
        with pytest.raises(ValueError, match="interval_sec"):
            fresh_module.save_config({"interval_sec": -1})
        # 上限放开: 任意 >= 1 都接受
        for sec in (1, 60, 120, 3600, 86400):
            cfg = fresh_module.save_config({"interval_sec": sec})
            assert cfg["interval_sec"] == sec

    def test_save_config_validates_thresholds(self, fresh_module):
        with pytest.raises(ValueError, match="price_change_pct_threshold"):
            fresh_module.save_config({"price_change_pct_threshold": 0})
        with pytest.raises(ValueError, match="volume_ratio_threshold"):
            fresh_module.save_config({"volume_ratio_threshold": -1})

    def test_save_config_validates_cooldown(self, fresh_module):
        with pytest.raises(ValueError, match="cooldown_seconds"):
            fresh_module.save_config({"cooldown_seconds": 9999})

    def test_save_config_validates_auto_push_type(self, fresh_module):
        with pytest.raises(ValueError, match="auto_push_to_feishu"):
            fresh_module.save_config({"auto_push_to_feishu": "yes"})


# ── Symbol 转换 ────────────────────────────────────────────


class TestSymbolConversion:
    def test_to_cn_key_sh(self, fresh_module):
        assert fresh_module.to_cn_key("600519.SH") == "sh600519"

    def test_to_cn_key_sz(self, fresh_module):
        assert fresh_module.to_cn_key("000001.SZ") == "sz000001"

    def test_to_cn_key_bj(self, fresh_module):
        assert fresh_module.to_cn_key("920344.BJ") == "bj920344"

    def test_to_cn_key_unsupported(self, fresh_module):
        assert fresh_module.to_cn_key("00700.HK") is None
        assert fresh_module.to_cn_key("AAPL.US") is None
        assert fresh_module.to_cn_key("600519") is None

    def test_to_hk_key(self, fresh_module):
        assert fresh_module.to_hk_key("00700.HK") == "00700"
        assert fresh_module.to_hk_key("09988.HK") == "09988"

    def test_to_hk_key_unsupported(self, fresh_module):
        assert fresh_module.to_hk_key("600519.SH") is None
        assert fresh_module.to_hk_key("AAPL.US") is None

    def test_is_a_stock(self, fresh_module):
        assert fresh_module.is_a_stock("600519.SH") is True
        assert fresh_module.is_a_stock("301666.SZ") is True
        assert fresh_module.is_a_stock("920344.BJ") is True
        assert fresh_module.is_a_stock("00700.HK") is False
        assert fresh_module.is_a_stock("AAPL.US") is False

    def test_is_hk_stock(self, fresh_module):
        assert fresh_module.is_hk_stock("00700.HK") is True
        assert fresh_module.is_hk_stock("09988.HK") is True
        assert fresh_module.is_hk_stock("600519.SH") is False
        assert fresh_module.is_hk_stock("AAPL.US") is False

    def test_is_us_stock(self, fresh_module):
        assert fresh_module.is_us_stock("AAPL.US") is True
        assert fresh_module.is_us_stock("NVDA.US") is True
        assert fresh_module.is_us_stock("00700.HK") is False
        assert fresh_module.is_us_stock("600519.SH") is False

    def test_is_supported_symbol(self, fresh_module):
        assert fresh_module.is_supported_symbol("600519.SH") is True
        assert fresh_module.is_supported_symbol("00700.HK") is True
        assert fresh_module.is_supported_symbol("AAPL.US") is True
        # 无后缀格式仍不接受
        assert fresh_module.is_supported_symbol("AAPL") is False
        # 指数: 本期也接受 (走 A 股通道), 阈值在评估器内仍按 change_pct 算
        assert fresh_module.is_supported_symbol("000300.SH") is True


# ── QuoteFetcher ────────────────────────────────────────────


class TestQuoteFetcher:
    def test_fetch_empty_returns_empty(self, fresh_module):
        fetcher = fresh_module.QuoteFetcher()
        assert fetcher.fetch([]) == {}

    def test_fetch_provider_error_returns_empty(self, fresh_module, monkeypatch):
        """provider 拉取异常时返回空 dict 且记录 last_error。"""
        import app.custom.easyquotation_t_signal as mod

        class _BadProvider:
            def get_realtime(self, symbols):
                raise RuntimeError("network down")

        fake_registry = types.SimpleNamespace(get_provider=lambda _src: _BadProvider())
        monkeypatch.setitem(
            sys.modules, "app.data_providers.free_realtime.registry", fake_registry
        )
        fetcher = mod.QuoteFetcher()
        out = fetcher.fetch(["600519.SH"])
        assert out == {}
        assert "network down" in fetcher.last_error

    def test_fetch_maps_rows_by_symbol(self, fresh_module, monkeypatch):
        """provider 返回的 DataFrame 按 symbol 列映射为 {symbol: row_dict}。"""
        import polars as pl

        import app.custom.easyquotation_t_signal as mod
        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA

        row = {
            "symbol": "600519.SH", "name": "贵州茅台", "asset_type": "stock",
            "last_price": 1500.0, "open": 1490.0, "prev_close": 1495.0,
            "high": 1510.0, "low": 1488.0, "change_pct": 0.0033,
            "volume": 100000.0, "amount": 1.5e9,
            "bid1_price": 1499.99, "ask1_price": 1500.01,
            "bid1_volume": 100.0, "ask1_volume": 100.0,
            "source": "sina", "ts_ms": 1, "trade_date": datetime.now().date(),
        }
        df = pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA)

        class _FakeProvider:
            def get_realtime(self, symbols):
                return df

        fake_registry = types.SimpleNamespace(get_provider=lambda _src: _FakeProvider())
        monkeypatch.setitem(
            sys.modules, "app.data_providers.free_realtime.registry", fake_registry
        )
        fetcher = mod.QuoteFetcher()
        out = fetcher.fetch(["600519.SH"])
        assert "600519.SH" in out
        assert out["600519.SH"]["name"] == "贵州茅台"
        assert out["600519.SH"]["last_price"] == 1500.0

    def test_fetch_empty_df_records_error(self, fresh_module, monkeypatch):
        """provider 返回空 DataFrame 时返回空 dict 并记录 last_error。"""
        import app.custom.easyquotation_t_signal as mod
        from app.data_providers.free_realtime.schemas import empty_realtime_df

        class _EmptyProvider:
            def get_realtime(self, symbols):
                return empty_realtime_df()

        fake_registry = types.SimpleNamespace(get_provider=lambda _src: _EmptyProvider())
        monkeypatch.setitem(
            sys.modules, "app.data_providers.free_realtime.registry", fake_registry
        )
        fetcher = mod.QuoteFetcher()
        out = fetcher.fetch(["600519.SH"])
        assert out == {}
        assert fetcher.last_error


# ── on_realtime_df 统一行情接入 ────────────────────────────


class TestOnRealtimeDf:
    def test_maps_prev_close_and_name_to_evaluator(self, fresh_module, monkeypatch):
        """统一行情广播的 df 必须把昨收(prev_close→close)与 name 映射给评估器。

        回归: 映射曾漏昨收, 评估器入口 prev_close 判空直接 return,
        持仓T 模块 real/mock 链路永远零信号。
        """
        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA

        row = {
            "symbol": "600519.SH", "name": "贵州茅台", "asset_type": "stock",
            "last_price": 1500.0, "open": 1490.0, "prev_close": 1495.0,
            "high": 1510.0, "low": 1488.0, "change_pct": 0.0033,
            "volume": 100000.0, "amount": 1.5e9,
            "bid1_price": 1499.99, "ask1_price": 1500.01,
            "bid1_volume": 100.0, "ask1_volume": 100.0,
            "source": "sina", "ts_ms": 1, "trade_date": datetime.now().date(),
        }
        df = pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA)

        mod = fresh_module
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        poller = mod.POLLER
        monkeypatch.setattr(poller._positions, "list_enabled_symbols", lambda: ["600519.SH"])

        captured: dict = {}

        def _spy(quotes, cfg, now_ms, context=True):
            captured.update(quotes)
            captured["_context"] = context
            return []

        monkeypatch.setattr(poller._mock.evaluator, "evaluate", _spy)
        poller.on_realtime_df(df, source="mock")
        q = captured.get("600519.SH") or {}
        assert q.get("close") == 1495.0
        assert q.get("name") == "贵州茅台"
        assert q.get("now") == 1500.0

    def test_real_skips_closed_market_but_keeps_open_market(self, fresh_module, monkeypatch):
        """real 链路混合批次按标的所属市场休市：A股收盘后不再评估 A股快照。

        港股仍交易时调度器会继续抓整批报价；若模块不按票过滤，已收盘
        A股的最后价格会被当成实时行触发持仓T信号。
        """
        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA

        def _row(symbol: str, price: float) -> dict:
            return {
                "symbol": symbol, "name": symbol, "asset_type": "stock",
                "last_price": price, "open": price, "prev_close": price * 0.98,
                "high": price * 1.01, "low": price * 0.97, "change_pct": 0.02,
                "volume": 100000.0, "amount": 1e8,
                "bid1_price": price, "ask1_price": price,
                "bid1_volume": 100.0, "ask1_volume": 100.0,
                "source": "sina", "ts_ms": 1, "trade_date": datetime.now().date(),
            }

        df = pl.DataFrame(
            [_row("300308.SZ", 445.58), _row("02513.HK", 557.0)],
            schema=FREE_REALTIME_SCHEMA,
        )
        mod = fresh_module
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        poller = mod.POLLER
        monkeypatch.setattr(
            poller._positions, "list_enabled_symbols",
            lambda: ["300308.SZ", "02513.HK"],
        )
        # 模拟 15:30：A股已收盘，港股仍在交易
        monkeypatch.setattr(mod, "is_symbol_trading_now", lambda s: s.endswith(".HK"))

        captured: dict = {}

        def _spy(quotes, cfg, now_ms, context=True):
            captured.update(quotes)
            return []

        monkeypatch.setattr(poller._evaluator, "evaluate", _spy)
        poller.on_realtime_df(df, source="real")
        assert set(captured) == {"02513.HK"}

    def test_real_skips_delayed_tencent_hk_when_sina_configured(self, fresh_module, monkeypatch):
        """港股实时信号优先新浪，跳过滞后约15分钟的腾讯行，避免重复信号与量能污染。"""
        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA

        row = {
            "symbol": "02513.HK", "name": "智谱", "asset_type": "stock",
            "last_price": 532.5, "open": 545.0, "prev_close": 565.0,
            "high": 561.0, "low": 510.5, "change_pct": -0.0575,
            "volume": 78313.53, "amount": 4.21e9,
            "bid1_price": 532.5, "ask1_price": 532.5,
            "bid1_volume": 10.0, "ask1_volume": 10.0,
            "source": "tencent", "ts_ms": 1, "trade_date": datetime.now().date(),
        }
        df = pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA)
        mod = fresh_module
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        monkeypatch.setattr(mod.fr_config, "get_sources", lambda: ["sina", "tencent"])
        poller = mod.POLLER
        monkeypatch.setattr(poller._positions, "list_enabled_symbols", lambda: ["02513.HK"])
        monkeypatch.setattr(mod, "is_symbol_trading_now", lambda s: True)

        captured: dict = {}

        def _spy(quotes, cfg, now_ms, context=True):
            captured.update(quotes)
            return []

        monkeypatch.setattr(poller._evaluator, "evaluate", _spy)
        poller.on_realtime_df(df, source="real")
        assert captured == {}

    def test_gate_suppresses_persist_and_escalates_on_deepen(self, fresh_module, monkeypatch):
        """闸门回归: 同条件持续不再重复推, 恶化跨档重推, 解除复位。

        复现用户场景: 股价长期挂在 -10% 超卖 → 不应每 60s 轰炸飞书;
        -10% → -20% 跨档 → 重推一次。
        """
        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA

        mod = fresh_module
        # 防抖间隔设 0: 测试轮次在同一秒内完成, 否则再触发会被 60s 防抖吞掉;
        # 跨方向最小间隔也设 0: 本测试只验证闸门机制, 同秒内的解除→再触发
        # 会被 300s 默认间隔拦住 (那是独立特性, 有专门测试)
        mod.save_config({
            "cooldown_seconds": 0,
            "min_symbol_interval_sec": 0,
            "strategies": ["price_change"],
        })
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        poller = mod.POLLER
        monkeypatch.setattr(poller._positions, "list_enabled_symbols", lambda: ["600519.SH"])
        monkeypatch.setattr(poller, "_count_signals", lambda n: None)

        pushed: list[list] = []
        monkeypatch.setattr(poller._pusher, "push", lambda sigs: pushed.append(list(sigs)))

        def _df(change_pct: float):
            last = 10.0 * (1 + change_pct / 100)
            row = {
                "symbol": "600519.SH", "name": "贵州茅台", "asset_type": "stock",
                "last_price": last, "open": 10.0, "prev_close": 10.0,
                "high": last, "low": 9.9, "change_pct": change_pct / 100,
                "volume": 100000.0, "amount": 1.5e9,
                "bid1_price": last, "ask1_price": last,
                "bid1_volume": 100.0, "ask1_volume": 100.0,
                "source": "sina", "ts_ms": 1, "trade_date": datetime.now().date(),
            }
            return pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA)

        # 第一轮: -4.0% (阈值 3% → 档位 1, 80 分高置信) → fire 推送
        poller.on_realtime_df(_df(-4.0), source="mock")
        assert len(pushed) == 1
        # 第二轮: 仍 -4.0% → 持续静默, 不推
        poller.on_realtime_df(_df(-4.0), source="mock")
        assert len(pushed) == 1
        # 第三轮: 恶化到 -6.5% (档位 2) → escalate 重推
        poller.on_realtime_df(_df(-6.5), source="mock")
        assert len(pushed) == 2
        assert pushed[1][0].change_pct == pytest.approx(-6.5)
        # 第四轮: 回到 -6.5% 以内但仍超阈值 (-4%) → 持续静默
        poller.on_realtime_df(_df(-4.0), source="mock")
        assert len(pushed) == 2
        # 第五轮: 解除 (-1%, 未超阈值, 无信号) → 复位
        poller.on_realtime_df(_df(-1.0), source="mock")
        assert len(pushed) == 2
        # 第六轮: 再次触发 → 重新 fire 推送
        poller.on_realtime_df(_df(-4.0), source="mock")
        assert len(pushed) == 3


# ── SignalEvaluator 三件套规则 ─────────────────────────────


class TestSignalEvaluator:
    def test_price_change_threshold_buy(self, fresh_module):
        ev = fresh_module.SignalEvaluator()
        # 涨 3.5%, 阈值 3.0% → 应触发
        quotes = {"600519.SH": _quote("600519", now=10.35, close=10.0)}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        kinds = [s.kind for s in sigs]
        assert fresh_module.KIND_PRICE in kinds
        s = next(s for s in sigs if s.kind == fresh_module.KIND_PRICE)
        assert s.severity == "high"
        assert s.change_pct == pytest.approx(3.5)

    def test_price_change_threshold_sell(self, fresh_module):
        ev = fresh_module.SignalEvaluator()
        quotes = {"600519.SH": _quote("600519", now=9.5, close=10.0)}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        s = next((s for s in sigs if s.kind == fresh_module.KIND_PRICE), None)
        assert s is not None
        assert s.change_pct < 0
        assert "下跌" in s.detail

    def test_price_change_below_threshold_no_signal(self, fresh_module):
        ev = fresh_module.SignalEvaluator()
        # 涨 2%, 阈值 3% → 不触发
        quotes = {"600519.SH": _quote("600519", now=10.2, close=10.0)}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        assert all(s.kind != fresh_module.KIND_PRICE for s in sigs)

    def test_prev_close_schema_key_triggers(self, fresh_module):
        """统一行情 schema 键 prev_close（无 close 键）也必须能算涨跌幅。

        回归: 评估器曾只读 easyquotation 口径的 close 键, 统一行情链路
        昨收恒为 None, 入口判空直接 return, real/mock 全部零信号。
        """
        ev = fresh_module.SignalEvaluator()
        quotes = {
            "600519.SH": {
                "name": "贵州茅台", "now": 10.35, "prev_close": 10.0,
                "open": 10.0, "high": 10.4, "low": 9.9,
                "volume": 100000.0, "amount": 1.0e6,
            },
        }
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        s = next((s for s in sigs if s.kind == fresh_module.KIND_PRICE), None)
        assert s is not None
        assert s.change_pct == pytest.approx(3.5)
        assert s.name == "贵州茅台"

    def test_volume_surge_after_window_fills(self, fresh_module):
        ev = fresh_module.SignalEvaluator()
        # 准备: 用 20 次「正常」成交量把窗口填满, 然后一次巨量
        normal = _quote("600519", now=10.0, close=10.0, volume=1000.0)
        for _ in range(ev.WINDOW):
            ev.evaluate({"600519.SH": normal}, _legacy_cfg(fresh_module), now_ms=1)
        # 窗口满后, 一次 10x 巨量
        surge = _quote("600519", now=10.0, close=10.0, volume=10000.0)
        sigs = ev.evaluate({"600519.SH": surge}, _legacy_cfg(fresh_module), now_ms=2)
        volume_sigs = [s for s in sigs if s.kind == fresh_module.KIND_VOLUME]
        assert len(volume_sigs) == 1
        assert "量比" in volume_sigs[0].detail

    def test_volume_surge_skipped_during_warmup(self, fresh_module):
        ev = fresh_module.SignalEvaluator()
        # 第 1 次就巨量 → 窗口未满 → 不应触发
        surge = _quote("600519", now=10.0, close=10.0, volume=99999.0)
        sigs = ev.evaluate({"600519.SH": surge}, _legacy_cfg(fresh_module), now_ms=1)
        assert all(s.kind != fresh_module.KIND_VOLUME for s in sigs)

    def test_big_order_imbalance_buy_pressure(self, fresh_module):
        ev = fresh_module.SignalEvaluator()
        # 买一是卖一的 5 倍 → 失衡度 0.8 > 0.4 → 触发
        quotes = {"600519.SH": _quote("600519", bid1_volume=500, ask1_volume=100)}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        s = next((s for s in sigs if s.kind == fresh_module.KIND_BIG_ORDER), None)
        assert s is not None
        assert "买盘强势" in s.detail
        assert "买入" in s.detail

    def test_big_order_imbalance_sell_pressure(self, fresh_module):
        ev = fresh_module.SignalEvaluator()
        # 卖一是买一的 5 倍
        quotes = {"600519.SH": _quote("600519", bid1_volume=100, ask1_volume=500)}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        s = next((s for s in sigs if s.kind == fresh_module.KIND_BIG_ORDER), None)
        assert s is not None
        assert "卖盘强势" in s.detail

    def test_big_order_balanced_no_signal(self, fresh_module):
        ev = fresh_module.SignalEvaluator()
        # 买一卖一相等 → 失衡度 0 → 不触发
        quotes = {"600519.SH": _quote("600519", bid1_volume=100, ask1_volume=100)}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        assert all(s.kind != fresh_module.KIND_BIG_ORDER for s in sigs)

    def test_no_price_change_no_signal(self, fresh_module):
        ev = fresh_module.SignalEvaluator()
        # 涨跌 0
        quotes = {"600519.SH": _quote("600519", now=10.0, close=10.0)}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        assert all(s.kind != fresh_module.KIND_PRICE for s in sigs)

    def test_missing_now_price_skips_evaluation(self, fresh_module):
        ev = fresh_module.SignalEvaluator()
        quotes = {"600519.SH": _quote("600519", now=None, close=10.0)}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        assert sigs == []

    def test_three_signals_can_coexist_for_same_symbol(self, fresh_module):
        ev = fresh_module.SignalEvaluator()
        # 把量比窗口填满
        normal = _quote("600519", now=10.35, close=10.0, volume=1000.0,
                        bid1_volume=500, ask1_volume=100)
        for _ in range(ev.WINDOW):
            ev.evaluate({"600519.SH": normal}, _legacy_cfg(fresh_module), now_ms=1)
        # 一次同时满足三个规则
        quotes = {"600519.SH": _quote("600519", now=10.35, close=10.0, volume=10000.0,
                                       bid1_volume=500, ask1_volume=100)}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=2)
        kinds = {s.kind for s in sigs}
        assert fresh_module.KIND_PRICE in kinds
        assert fresh_module.KIND_VOLUME in kinds
        assert fresh_module.KIND_BIG_ORDER in kinds

    def test_hk_price_change_threshold_buy(self, fresh_module):
        """港股: 涨 4% 触发涨跌幅阈值, 字段是 price/lastPrice (腾讯格式, 字符串)。"""
        ev = fresh_module.SignalEvaluator()
        # 腾讯 hkquote 返回字符串字段
        quotes = {"00700.HK": {
            "name": "腾讯控股", "price": "417.96", "lastPrice": "400.00",
            "openPrice": "402.00", "high": "420.00", "low": "398.00",
            "amount": "12345.0", "lotSize": "100", "time": "2026/09/29 10:30:00",
        }}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        kinds = [s.kind for s in sigs]
        assert fresh_module.KIND_PRICE in kinds
        # 其他规则港股跳过
        assert fresh_module.KIND_VOLUME not in kinds
        assert fresh_module.KIND_BIG_ORDER not in kinds
        s = next(s for s in sigs if s.kind == fresh_module.KIND_PRICE)
        assert s.change_pct == pytest.approx(4.49, rel=0.01)
        assert s.prev_close == 400.0
        assert s.price == pytest.approx(417.96)

    def test_hk_price_change_below_threshold_no_signal(self, fresh_module):
        """港股: 涨 1% 不触发 (阈值 3%)。"""
        ev = fresh_module.SignalEvaluator()
        quotes = {"00700.HK": {"name": "腾讯控股", "price": "404.00", "lastPrice": "400.00"}}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        assert sigs == []

    def test_hk_missing_last_price_no_signal(self, fresh_module):
        """港股: lastPrice 缺失 / 0 不评估, 不抛异常。"""
        ev = fresh_module.SignalEvaluator()
        for missing in [None, "", 0, "0", "abc"]:
            quotes = {"00700.HK": {"name": "腾讯控股", "price": "417.96", "lastPrice": missing}}
            sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
            assert sigs == [], f"lastPrice={missing!r} 应无信号, 实际 {sigs}"

    def test_hk_handles_string_numeric_fields(self, fresh_module):
        """港股字段是 str ('413.20'), 评估器要正确转 float。"""
        ev = fresh_module.SignalEvaluator()
        # 价格 500 港币 → 涨 25%, 远高于阈值
        quotes = {"00700.HK": {"name": "测试", "price": "500.00", "lastPrice": "400.00"}}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        s = next((x for x in sigs if x.kind == fresh_module.KIND_PRICE), None)
        assert s is not None
        assert s.change_pct == pytest.approx(25.0)
        assert s.price == 500.0

    def test_mixed_cn_and_hk_quotes_evaluated_separately(self, fresh_module):
        """A 股和港股混合时各自评估, 互不影响。"""
        ev = fresh_module.SignalEvaluator()
        cn_q = {"600519.SH": _quote("600519", now=10.5, close=10.0)}  # 涨 5%
        hk_q = {"00700.HK": {"name": "腾讯", "price": "415.0", "lastPrice": "400.0"}}  # 涨 3.75%
        sigs = ev.evaluate({**cn_q, **hk_q}, _legacy_cfg(fresh_module), now_ms=1)
        by_symbol = {s.symbol: s for s in sigs if s.kind == fresh_module.KIND_PRICE}
        assert "600519.SH" in by_symbol
        assert "00700.HK" in by_symbol
        # 港股不应该出现 KIND_VOLUME / KIND_BIG_ORDER
        assert all(s.kind == fresh_module.KIND_PRICE for s in sigs if s.symbol.endswith(".HK"))

    def test_us_price_change_threshold_buy(self, fresh_module):
        """美股: 统一行情字段 now/prev_close 触发涨跌幅阈值, 跳过盘口与量比。"""
        ev = fresh_module.SignalEvaluator()
        quotes = {"NVDA.US": {
            "name": "英伟达", "now": 135.0, "prev_close": 130.0,
            "volume": 100000.0, "amount": 1e8,
        }}
        sigs = ev.evaluate(quotes, _legacy_cfg(fresh_module), now_ms=1)
        kinds = [s.kind for s in sigs]
        assert fresh_module.KIND_PRICE in kinds
        assert fresh_module.KIND_VOLUME not in kinds
        assert fresh_module.KIND_BIG_ORDER not in kinds
        s = next(s for s in sigs if s.kind == fresh_module.KIND_PRICE)
        assert s.change_pct == pytest.approx(3.846, rel=0.01)
        assert s.prev_close == 130.0
        assert s.price == pytest.approx(135.0)

    def test_us_trade_day_uses_eastern_4am_boundary(self, fresh_module):
        """北京 12-23 03:00 (美东 12-22 14:00) 仍属美东 12-22 交易日。"""
        ts_ms = int(datetime(2026, 12, 23, 3, 0).timestamp() * 1000)
        assert fresh_module.SignalEvaluator._day_of(ts_ms, "NVDA.US") == "2026-12-22"
        assert fresh_module.SignalEvaluator._day_of(ts_ms, "600519.SH") == "2026-12-23"


# ── CooldownTracker ────────────────────────────────────────


class TestCooldown:
    def test_allow_first_time(self, fresh_module):
        cd = fresh_module.CooldownTracker()
        assert cd.allow("600519.SH", fresh_module.KIND_PRICE, cooldown_sec=60) is True

    def test_block_second_time_within_window(self, fresh_module):
        cd = fresh_module.CooldownTracker()
        cd.allow("600519.SH", fresh_module.KIND_PRICE, cooldown_sec=60)
        assert cd.allow("600519.SH", fresh_module.KIND_PRICE, cooldown_sec=60) is False

    def test_different_kind_not_blocked(self, fresh_module):
        cd = fresh_module.CooldownTracker()
        cd.allow("600519.SH", fresh_module.KIND_PRICE, cooldown_sec=60)
        # 不同 kind 不冲突
        assert cd.allow("600519.SH", fresh_module.KIND_VOLUME, cooldown_sec=60) is True

    def test_different_symbol_not_blocked(self, fresh_module):
        cd = fresh_module.CooldownTracker()
        cd.allow("600519.SH", fresh_module.KIND_PRICE, cooldown_sec=60)
        assert cd.allow("000001.SZ", fresh_module.KIND_PRICE, cooldown_sec=60) is True

    def test_zero_cooldown_always_allows(self, fresh_module):
        cd = fresh_module.CooldownTracker()
        for _ in range(5):
            assert cd.allow("600519.SH", fresh_module.KIND_PRICE, cooldown_sec=0) is True


# ── SignalStore ────────────────────────────────────────────


class TestSignalStore:
    def test_append_and_list_recent(self, fresh_module, tmp_data_dir):
        store = fresh_module.SignalStore(tmp_data_dir, max_records=10)
        sig = fresh_module.TSignal(
            kind=fresh_module.KIND_PRICE, symbol="600519.SH", name="茅台",
            ts_ms=1000, price=10.0, prev_close=9.5, change_pct=5.0,
            detail="test", severity="high",
        )
        store.append(sig)
        items = store.list_recent(limit=10)
        assert len(items) == 1
        assert items[0]["symbol"] == "600519.SH"
        # JSONL 落盘
        path = tmp_data_dir / "user_data" / "t_signals.jsonl"
        assert path.exists()
        lines = path.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1

    def test_list_recent_returns_newest_first(self, fresh_module, tmp_data_dir):
        store = fresh_module.SignalStore(tmp_data_dir, max_records=10)
        for i in range(3):
            sig = fresh_module.TSignal(
                kind=fresh_module.KIND_PRICE, symbol=f"S{i}", name=f"n{i}",
                ts_ms=1000 + i, price=10.0, prev_close=9.5, change_pct=5.0,
                detail="x", severity="high",
            )
            store.append(sig)
        items = store.list_recent(limit=10)
        # 最新 (ts_ms=1002) 在前
        assert items[0]["ts_ms"] == 1002
        assert items[-1]["ts_ms"] == 1000

    def test_list_recent_respects_limit(self, fresh_module, tmp_data_dir):
        store = fresh_module.SignalStore(tmp_data_dir, max_records=10)
        for i in range(5):
            sig = fresh_module.TSignal(
                kind=fresh_module.KIND_PRICE, symbol=f"S{i}", name=f"n{i}",
                ts_ms=1000 + i, price=10.0, prev_close=9.5, change_pct=5.0,
                detail="x", severity="high",
            )
            store.append(sig)
        assert len(store.list_recent(limit=2)) == 2


# ── POLLER 状态 + API 端点 ────────────────────────────────


class TestPollerAndAPI:
    def test_status_shape(self, fresh_module):
        s = fresh_module.POLLER.status()
        assert set(s.keys()) == {
            "running", "interval_sec", "last_fetch_ms",
            "last_fetch_error", "signals_today", "position_count",
            "enabled_position_count", "auto_push_to_feishu",
            "feishu_webhook_configured",
        }
        assert s["running"] is False
        assert s["position_count"] == 0
        assert s["enabled_position_count"] == 0

    def test_start_stop_cycle(self, fresh_module):
        result = fresh_module.POLLER.start()
        assert result["ok"] is True
        assert fresh_module.POLLER.running is True
        # 二次 start 应答 already_running
        result2 = fresh_module.POLLER.start()
        assert result2.get("already_running") is True
        # stop
        stop_result = fresh_module.POLLER.stop()
        assert stop_result["ok"] is True
        assert fresh_module.POLLER.running is False

    def test_start_then_stop_returns_to_not_running(self, fresh_module):
        fresh_module.POLLER.start()
        fresh_module.POLLER.stop()
        assert fresh_module.POLLER.running is False


# ── 集成: FastAPI 路由 (用 TestClient, 隔离 settings) ─────────


class TestFastAPIRoutes:
    def _client(self, fresh_module):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(fresh_module.router)
        return TestClient(app)

    def test_get_status(self, fresh_module):
        client = self._client(fresh_module)
        r = client.get("/api/custom/t-signal/status")
        assert r.status_code == 200
        body = r.json()
        assert "running" in body

    def test_get_config_returns_defaults(self, fresh_module):
        client = self._client(fresh_module)
        r = client.get("/api/custom/t-signal/config")
        assert r.status_code == 200
        cfg = r.json()
        assert cfg["price_change_pct_threshold"] == 3.0

    def test_put_config_updates_and_returns_full(self, fresh_module):
        client = self._client(fresh_module)
        r = client.put("/api/custom/t-signal/config", json={"auto_push_to_feishu": False, "interval_sec": 5})
        assert r.status_code == 200
        cfg = r.json()
        assert cfg["auto_push_to_feishu"] is False
        assert cfg["interval_sec"] == 5
        # 其他字段保留默认
        assert cfg["price_change_pct_threshold"] == 3.0

    def test_put_config_rejects_invalid_value(self, fresh_module):
        client = self._client(fresh_module)
        r = client.put("/api/custom/t-signal/config", json={"interval_sec": -1})
        assert r.status_code == 400

    def test_put_config_drops_unknown_keys(self, fresh_module):
        client = self._client(fresh_module)
        r = client.put("/api/custom/t-signal/config", json={"auto_push_to_feishu": False, "injected": "x"})
        assert r.status_code == 200
        cfg = r.json()
        assert "injected" not in cfg

    def test_post_start_stop(self, fresh_module):
        client = self._client(fresh_module)
        r = client.post("/api/custom/t-signal/start")
        assert r.status_code == 200
        assert fresh_module.POLLER.running is True
        # stop
        r = client.post("/api/custom/t-signal/stop")
        assert r.status_code == 200
        assert fresh_module.POLLER.running is False

    def test_get_recent_empty(self, fresh_module):
        client = self._client(fresh_module)
        r = client.get("/api/custom/t-signal/recent")
        assert r.status_code == 200
        body = r.json()
        assert body["items"] == []
        assert body["count"] == 0


# ── 软依赖移除后: 模块加载与路由注册 ────────────────────────


class TestMissingDependency:
    def test_module_loads_and_routes_register(self, monkeypatch, tmp_data_dir):
        """easyquotation 依赖移除后, 模块仍能正常 import 且路由可注册。"""
        # 同时恢复父包属性，避免后续清理测试与生产单例引用不同模块。
        import app.custom
        monkeypatch.delattr(app.custom, "easyquotation_t_signal", raising=False)
        if "app.custom.easyquotation_t_signal" in sys.modules:
            monkeypatch.delitem(sys.modules, "app.custom.easyquotation_t_signal")
        # 路由仍可注册
        from fastapi import FastAPI

        import app.custom.easyquotation_t_signal as mod
        app = FastAPI()
        app.include_router(mod.router)
        # status 端点正常响应（不再有 easyquotation_installed 字段）
        from fastapi.testclient import TestClient
        client = TestClient(app)
        r = client.get("/api/custom/t-signal/status")
        assert r.status_code == 200
        assert "easyquotation_installed" not in r.json()


# ── 集成: load_config / save_config 落盘一致性 ──────────────


class TestConfigPersistence:
    def test_corrupted_config_falls_back_to_defaults(self, fresh_module, tmp_data_dir):
        path = tmp_data_dir / "user_data" / "t_signal_config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("not valid json {{{", encoding="utf-8")
        cfg = fresh_module.load_config()
        # 不抛异常, 返回默认值
        assert cfg["auto_push_to_feishu"] is True

    def test_partial_config_merges_with_defaults(self, fresh_module, tmp_data_dir):
        path = tmp_data_dir / "user_data" / "t_signal_config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"auto_push_to_feishu": False}), encoding="utf-8")
        cfg = fresh_module.load_config()
        assert cfg["auto_push_to_feishu"] is False
        # 其他字段是默认
        assert cfg["interval_sec"] == 3
        assert cfg["price_change_pct_threshold"] == 3.0


# ── 持仓 T 列表 (PositionTStore) ──────────────────────────────


class TestPositionTStore:
    def test_empty_init(self, fresh_module):
        store = fresh_module.PositionTStore()
        assert store.list_all() == []
        assert store.list_enabled_symbols() == []

    def test_add_creates_entry(self, fresh_module):
        store = fresh_module.PositionTStore()
        entry = store.add("300308.SZ", name="中际旭创")
        assert entry["symbol"] == "300308.SZ"
        assert entry["name"] == "中际旭创"
        assert entry["enabled"] is True
        assert entry["added_at"] != ""

    def test_add_uppercases_symbol(self, fresh_module):
        store = fresh_module.PositionTStore()
        entry = store.add("300308.sz")
        assert entry["symbol"] == "300308.SZ"

    def test_add_idempotent(self, fresh_module):
        """重复添加返回现有条目, 不创建副本。"""
        store = fresh_module.PositionTStore()
        e1 = store.add("300308.SZ", name="A")
        e2 = store.add("300308.SZ", name="B")  # name 被忽略
        assert e1["symbol"] == e2["symbol"]
        assert len(store.list_all()) == 1
        # 名字保留首次添加的 (不会因二次 add 覆盖)
        assert store.get("300308.SZ")["name"] == "A"

    def test_add_rejects_unsupported_market(self, fresh_module):
        store = fresh_module.PositionTStore()
        with pytest.raises(ValueError, match="不支持的市场"):
            store.add("600519")  # 无后缀, 不被识别
        with pytest.raises(ValueError, match="不支持的市场"):
            store.add("BAD.SYMBOL")

    def test_add_us_stock(self, fresh_module):
        store = fresh_module.PositionTStore()
        entry = store.add("NVDA.US", name="英伟达")
        assert entry["symbol"] == "NVDA.US"
        assert entry["name"] == "英伟达"

    def test_remove(self, fresh_module):
        store = fresh_module.PositionTStore()
        store.add("300308.SZ")
        assert store.remove("300308.SZ") is True
        assert store.list_all() == []
        # 二次 remove 返回 False
        assert store.remove("300308.SZ") is False

    def test_remove_nonexistent(self, fresh_module):
        store = fresh_module.PositionTStore()
        assert store.remove("999999.SH") is False

    def test_set_enabled(self, fresh_module):
        store = fresh_module.PositionTStore()
        store.add("300308.SZ")
        result = store.set_enabled("300308.SZ", False)
        assert result is not None
        assert result["enabled"] is False
        # enabled=False 不出现在 list_enabled_symbols
        assert store.list_enabled_symbols() == []

    def test_set_enabled_nonexistent_returns_none(self, fresh_module):
        store = fresh_module.PositionTStore()
        assert store.set_enabled("999999.SH", True) is None

    def test_list_enabled_symbols_filters_disabled(self, fresh_module):
        store = fresh_module.PositionTStore()
        store.add("300308.SZ")  # 默认 enabled=True
        store.add("688498.SH")
        store.set_enabled("688498.SH", False)
        assert store.list_enabled_symbols() == ["300308.SZ"]

    def test_persists_to_disk(self, fresh_module, tmp_data_dir):
        """添加 → 重建 store → 数据还在 (进程重启场景)。"""
        s1 = fresh_module.PositionTStore()
        s1.add("300308.SZ", name="中际旭创")
        s1.add("00700.HK", name="腾讯")

        s2 = fresh_module.PositionTStore()
        symbols = sorted(e["symbol"] for e in s2.list_all())
        assert symbols == ["00700.HK", "300308.SZ"]
        assert s2.get("300308.SZ")["name"] == "中际旭创"


# ── IntradayKlineStore ────────────────────────────────────────


class TestIntradayKlineStore:
    def test_empty_init(self, fresh_module):
        store = fresh_module.IntradayKlineStore()
        assert store.list_today("300308.SZ") == []

    def test_append_and_list(self, fresh_module):
        store = fresh_module.IntradayKlineStore()
        # 用 1738000000000 (2025-01-27 09:30 UTC+8) 避免跨日
        ts = int(datetime(2025, 1, 27, 9, 30, 0).timestamp() * 1000)
        store.append("300308.SZ", ts, 100.0, 50000.0)
        bars = store.list_today("300308.SZ")
        assert len(bars) == 1
        assert bars[0]["price"] == 100.0
        assert bars[0]["volume"] == 50000.0

    def test_append_merges_same_minute(self, fresh_module):
        """同一分钟内多次 append → 覆盖 (而非追加), 避免重复点。"""
        store = fresh_module.IntradayKlineStore()
        ts1 = int(datetime(2025, 1, 27, 9, 30, 0).timestamp() * 1000)
        ts2 = ts1 + 5000  # 同分钟
        ts3 = ts1 + 30_000  # 同分钟
        store.append("300308.SZ", ts1, 100.0)
        store.append("300308.SZ", ts2, 100.5)
        store.append("300308.SZ", ts3, 101.0)
        bars = store.list_today("300308.SZ")
        assert len(bars) == 1
        assert bars[0]["price"] == 101.0
        assert bars[0]["ts_ms"] == ts3  # 最新时间戳

    def test_append_different_minutes_appends(self, fresh_module):
        store = fresh_module.IntradayKlineStore()
        ts1 = int(datetime(2025, 1, 27, 9, 30, 0).timestamp() * 1000)
        ts2 = int(datetime(2025, 1, 27, 9, 31, 0).timestamp() * 1000)
        store.append("300308.SZ", ts1, 100.0)
        store.append("300308.SZ", ts2, 101.0)
        assert len(store.list_today("300308.SZ")) == 2

    def test_ignores_zero_or_negative_price(self, fresh_module):
        store = fresh_module.IntradayKlineStore()
        ts = int(datetime(2025, 1, 27, 9, 30, 0).timestamp() * 1000)
        store.append("300308.SZ", ts, 0.0)
        store.append("300308.SZ", ts, -1.0)
        store.append("300308.SZ", ts, None)
        assert store.list_today("300308.SZ") == []

    def test_separate_symbols(self, fresh_module):
        store = fresh_module.IntradayKlineStore()
        ts = int(datetime(2025, 1, 27, 9, 30, 0).timestamp() * 1000)
        store.append("300308.SZ", ts, 100.0)
        store.append("688498.SH", ts, 200.0)
        assert len(store.list_today("300308.SZ")) == 1
        assert len(store.list_today("688498.SH")) == 1


# ── 新增 API 路由 ─────────────────────────────────────────────


def mod_loaded_order(mod) -> list[str]:
    return [it["symbol"] for it in mod.PositionTStore().list_all()]


class TestPositionRoutes:
    def _client(self, fresh_module):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(fresh_module.router)
        return TestClient(app)

    def test_list_positions_empty(self, fresh_module):
        r = self._client(fresh_module).get("/api/custom/t-signal/positions")
        assert r.status_code == 200
        body = r.json()
        assert body == {"items": [], "count": 0}

    def test_add_then_list(self, fresh_module):
        client = self._client(fresh_module)
        r = client.post("/api/custom/t-signal/positions", json={"symbol": "300308.SZ", "name": "中际旭创"})
        assert r.status_code == 200
        body = r.json()
        assert body["symbol"] == "300308.SZ"
        assert body["enabled"] is True
        # 重复 add 幂等
        r2 = client.post("/api/custom/t-signal/positions", json={"symbol": "300308.SZ", "name": "X"})
        assert r2.status_code == 200
        # 列表只有 1 个
        r3 = client.get("/api/custom/t-signal/positions")
        assert r3.json()["count"] == 1

    def test_add_rejects_unsupported(self, fresh_module):
        client = self._client(fresh_module)
        r = client.post("/api/custom/t-signal/positions", json={"symbol": "600519"})
        assert r.status_code == 400

    def test_add_us_stock_accepted(self, fresh_module):
        client = self._client(fresh_module)
        r = client.post(
            "/api/custom/t-signal/positions",
            json={"symbol": "NVDA.US", "name": "英伟达"},
        )
        assert r.status_code == 200
        assert r.json()["symbol"] == "NVDA.US"

    def test_remove_position(self, fresh_module):
        client = self._client(fresh_module)
        client.post("/api/custom/t-signal/positions", json={"symbol": "300308.SZ"})
        r = client.delete("/api/custom/t-signal/positions/300308.SZ")
        assert r.status_code == 200
        assert client.get("/api/custom/t-signal/positions").json()["count"] == 0

    def test_remove_nonexistent_returns_404(self, fresh_module):
        client = self._client(fresh_module)
        r = client.delete("/api/custom/t-signal/positions/999999.SH")
        assert r.status_code == 404

    def test_update_position_enabled(self, fresh_module):
        client = self._client(fresh_module)
        client.post("/api/custom/t-signal/positions", json={"symbol": "300308.SZ"})
        r = client.put("/api/custom/t-signal/positions/300308.SZ", json={"enabled": False})
        assert r.status_code == 200
        assert r.json()["enabled"] is False

    def test_update_rejects_non_bool_enabled(self, fresh_module):
        client = self._client(fresh_module)
        client.post("/api/custom/t-signal/positions", json={"symbol": "300308.SZ"})
        r = client.put("/api/custom/t-signal/positions/300308.SZ", json={"enabled": "yes"})
        assert r.status_code == 400

    def test_reorder_positions_persists(self, fresh_module):
        client = self._client(fresh_module)
        for sym in ("300308.SZ", "688498.SH", "02513.HK"):
            assert client.post("/api/custom/t-signal/positions", json={"symbol": sym}).status_code == 200

        r = client.post(
            "/api/custom/t-signal/positions/reorder",
            json={"symbols": ["02513.HK", "300308.SZ", "688498.SH"]},
        )
        assert r.status_code == 200
        assert [it["symbol"] for it in r.json()["items"]] == ["02513.HK", "300308.SZ", "688498.SH"]
        # list 接口返回持久化后的顺序；重新加载 store 仍保持
        assert [it["symbol"] for it in client.get("/api/custom/t-signal/positions").json()["items"]] == [
            "02513.HK", "300308.SZ", "688498.SH",
        ]
        assert mod_loaded_order(fresh_module) == ["02513.HK", "300308.SZ", "688498.SH"]

        # 非法: 遗漏/重复/非数组 → 400, 原顺序不变
        assert client.post(
            "/api/custom/t-signal/positions/reorder",
            json={"symbols": ["02513.HK", "300308.SZ"]},
        ).status_code == 400
        assert client.post(
            "/api/custom/t-signal/positions/reorder",
            json={"symbols": ["02513.HK", "02513.HK", "300308.SZ", "688498.SH"]},
        ).status_code == 400
        assert client.post(
            "/api/custom/t-signal/positions/reorder",
            json={"symbols": "bad"},
        ).status_code == 400
        assert [it["symbol"] for it in client.get("/api/custom/t-signal/positions").json()["items"]] == [
            "02513.HK", "300308.SZ", "688498.SH",
        ]

    def test_intraday_endpoint_empty(self, fresh_module):
        client = self._client(fresh_module)
        r = client.get("/api/custom/t-signal/positions/300308.SZ/intraday")
        assert r.status_code == 200
        body = r.json()
        assert body["symbol"] == "300308.SZ"
        assert body["bars"] == []
        assert body["count"] == 0

    def test_signals_endpoint_filters_by_symbol(self, fresh_module):
        client = self._client(fresh_module)
        # 往 store 写两条不同 symbol 的信号
        store = fresh_module.POLLER.signal_store()
        for sym in ("300308.SZ", "688498.SH"):
            sig = fresh_module.TSignal(
                kind=fresh_module.KIND_PRICE, symbol=sym, name="X",
                ts_ms=1000, price=10.0, prev_close=9.5, change_pct=5.0,
                detail="x", severity="high",
            )
            store.append(sig)
        r = client.get("/api/custom/t-signal/positions/300308.SZ/signals")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 1
        assert body["items"][0]["symbol"] == "300308.SZ"

    def test_recent_filters_by_symbol(self, fresh_module):
        client = self._client(fresh_module)
        store = fresh_module.POLLER.signal_store()
        for sym in ("300308.SZ", "688498.SH"):
            sig = fresh_module.TSignal(
                kind=fresh_module.KIND_PRICE, symbol=sym, name="X",
                ts_ms=1000, price=10.0, prev_close=9.5, change_pct=5.0,
                detail="x", severity="high",
            )
            store.append(sig)
        r = client.get("/api/custom/t-signal/recent?symbol=688498.SH")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 1
        assert body["items"][0]["symbol"] == "688498.SH"


# ── Poller 行为: 用 PositionTStore 替代 watchlist ────────────


class TestPollerUsesPositionList:
    def test_tick_skips_when_no_positions(self, fresh_module):
        """空 position list → _tick 直接 return, 不调 fetcher。"""
        poller = fresh_module.POLLER
        # 直接调 _tick, 不该有拉取
        poller._tick()
        assert poller._fetcher.last_fetch_ms == 0

    def test_tick_only_polls_enabled_positions(self, fresh_module, monkeypatch):
        """_tick 只拉取 enabled 的持仓 T 标的（通过 fake provider 验证）。"""
        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA

        captured: dict[str, list[str]] = {}

        class _SpyProvider:
            def get_realtime(self, symbols):
                captured["symbols"] = list(symbols)
                return pl.DataFrame(
                    [], schema=FREE_REALTIME_SCHEMA
                )

        fake_registry = types.SimpleNamespace(get_provider=lambda _src: _SpyProvider())
        monkeypatch.setitem(
            sys.modules, "app.data_providers.free_realtime.registry", fake_registry
        )
        # 关闭交易时段限制 (测试机器可能不在任何市场交易时间)
        monkeypatch.setattr(fresh_module, "is_symbol_trading_now", lambda s, dt=None: True)
        poller = fresh_module.POLLER
        poller.positions().add("600519.SH", name="贵州茅台")
        poller.positions().add("688498.SH", name="源杰")
        poller.positions().add("999999.SH", name="假票")
        poller.positions().set_enabled("999999.SH", False)
        poller._tick()
        called = captured.get("symbols", [])
        assert "600519.SH" in called
        assert "688498.SH" in called
        assert "999999.SH" not in called