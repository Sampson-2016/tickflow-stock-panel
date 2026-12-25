"""Tests for 持仓T 2026-12-20 信号准确度优化。

覆盖:
  - IntradayKlineStore 分钟 OHLC 归约 + 分钟量差分 + 跨日持久化 + 真量比历史查询
  - SignalEvaluator 跨日窗口清零 (_day_key 真正生效)
  - 共振打分聚合 (_score_and_gate): 弱信号抑制 / 多策略共振放大
  - OutcomeTracker: 前向收益标注 + hit 判定 + 胜率自适应降权
  - 配置内存缓存 (mtime 失效) + 新键校验
  - 双链路互斥: /start 409 + 调度器喂数据自动停兜底线程
  - 推送失败回滚闸门快照
"""
from __future__ import annotations

import itertools
import json
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
    try:
        old = mod.POLLER
        if old.running:
            old.stop()
    except Exception:
        pass
    monkeypatch.setattr(mod, "POLLER", mod.TSignalPoller())
    cache = getattr(mod, "_DAILY_REGIME_CACHE", None)
    if cache is not None:
        cache.clear()
    return mod


def _sig(mod, kind="price_change", side="buy", score=60.0, symbol="600519.SH",
         ts_ms=1000, price=10.0, change_pct=3.5, source="real") -> object:
    return mod.TSignal(
        kind=kind, symbol=symbol, name="测试股", ts_ms=ts_ms,
        price=price, prev_close=10.0, change_pct=change_pct,
        detail=f"detail-{kind}", severity="medium",
        source=source, side=side, score=score,
    )


# ── IntradayKlineStore: OHLC + 分钟量差分 + 持久化 ────────────


class TestMinuteBars:
    def test_same_minute_merges_ohlc(self, fresh_module):
        mod = fresh_module
        store = mod.IntradayKlineStore()
        base = datetime(2026, 12, 18, 10, 0, 0)
        t1 = int(base.timestamp() * 1000)
        store.append("600519.SH", t1, 100.0, 50_000.0)
        store.append("600519.SH", t1 + 20_000, 101.0, 51_000.0)
        store.append("600519.SH", t1 + 40_000, 99.5, 52_000.0)
        bars = store.list_today("600519.SH")
        assert len(bars) == 1
        b = bars[0]
        assert b["o"] == 100.0
        assert b["h"] == 101.0
        assert b["l"] == 99.5
        assert b["c"] == 99.5
        assert b["price"] == 99.5          # 旧字段兼容
        assert b["volume"] == 52_000.0     # 旧字段兼容 (累计量)

    def test_minute_volume_delta_finalizes_on_next_minute(self, fresh_module):
        """分钟量 = 累计量差分, 在下一分钟首笔到达时定稿。"""
        mod = fresh_module
        store = mod.IntradayKlineStore()
        base = datetime(2026, 12, 18, 10, 0, 0)
        t1 = int(base.timestamp() * 1000)
        t2 = int((base + timedelta(minutes=1)).timestamp() * 1000)
        store.append("600519.SH", t1, 100.0, 50_000.0)
        # 同分钟更新, 量仍在涨
        store.append("600519.SH", t1 + 30_000, 100.5, 55_000.0)
        b1 = store.list_today("600519.SH")[0]
        assert b1["v"] == pytest.approx(5_000.0)   # 渐进近似 (相对上一分钟末)
        # 下一分钟首笔: 上一分钟量定稿 = 60_000 - 50_000
        store.append("600519.SH", t2, 101.0, 60_000.0)
        bars = store.list_today("600519.SH")
        assert len(bars) == 2
        assert bars[0]["v"] == pytest.approx(10_000.0)
        assert bars[1]["o"] == 101.0

    def test_session_day_switch_by_tick_ts_clears_old_bars(self, fresh_module):
        """按行情 ts_ms 交易日切换: 回放历史日期时清掉真实当日的内存 bar。"""
        mod = fresh_module
        store = mod.IntradayKlineStore()
        ts_21 = int(datetime(2026, 12, 21, 10, 0).timestamp() * 1000)
        ts_18 = int(datetime(2026, 12, 18, 10, 0).timestamp() * 1000)
        store.append("02513.HK", ts_21, 520.0, 1000.0)
        store.append("02513.HK", ts_18, 487.0, 500.0)
        bars = store.list_today("02513.HK")
        assert len(bars) == 1
        assert bars[0]["ts_ms"] == ts_18
        assert bars[0]["c"] == pytest.approx(487.0)

    def test_persist_roundtrip_and_history_query(self, tmp_data_dir, fresh_module):
        """append(persist=True) 落盘; same_minute_vol_avg 只查历史日 (排除今日)。"""
        mod = fresh_module
        store = mod.IntradayKlineStore(tmp_data_dir)
        base = datetime(2026, 12, 18, 10, 30, 0)
        store.append("600519.SH", int(base.timestamp() * 1000), 100.0, 50_000.0, persist=True)
        path = tmp_data_dir / "user_data" / "t_minute_bars" / "600519.SH.jsonl"
        assert path.exists()
        rec = json.loads(path.read_text().splitlines()[0])
        assert rec["d"] == "2026-12-18"
        assert rec["o"] == 100.0 and rec["c"] == 100.0

        # 手工构造 3 个历史日的同一分钟数据 (10:30 → minute_of_day=630)
        lines = []
        for i, day in enumerate(["2026-12-15", "2026-12-16", "2026-12-17"]):
            ts = int(datetime(2026, 12, 15 + i, 10, 30, 0).timestamp() * 1000)
            lines.append(json.dumps({
                "d": day, "ts_ms": ts, "o": 10.0, "h": 10.0, "l": 10.0, "c": 10.0,
                "v": 1000.0 * (i + 1),  # 1000 / 2000 / 3000 → 均值 2000
            }))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        avg = store.same_minute_vol_avg("600519.SH", 630, days=5)
        assert avg == pytest.approx(2000.0)
        # 无该分钟历史的标的 → None
        assert store.same_minute_vol_avg("000001.SZ", 630) is None

        # before_date 截止: 回放 16 号只能取 15 号历史, 不引用 16/17 未来数据
        avg_16 = store.same_minute_vol_avg(
            "600519.SH", 630, days=5, before_date="2026-12-16"
        )
        assert avg_16 == pytest.approx(1000.0)

    def test_persist_history_pruned(self, tmp_data_dir, fresh_module):
        """超过 PERSIST_DAYS 天的历史被裁剪。"""
        mod = fresh_module
        path = tmp_data_dir / "user_data" / "t_minute_bars" / "600519.SH.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        for i in range(12):
            ts = int(datetime(2026, 12, 1 + i, 10, 30, 0).timestamp() * 1000)
            lines.append(json.dumps({
                "d": f"2026-12-{i + 1:02d}", "ts_ms": ts,
                "o": 10.0, "h": 10.0, "l": 10.0, "c": 10.0, "v": 100.0,
            }))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        store = mod.IntradayKlineStore(tmp_data_dir)
        history = store._load_persist_locked("600519.SH")
        assert len(history) == mod.IntradayKlineStore.PERSIST_DAYS


# ── 跨日窗口清零 ─────────────────────────────────────────────


class TestCrossDayReset:
    def test_day_change_clears_windows(self, fresh_module):
        """交易日变化 → 价格/量窗口清空 (回归: _day_key 曾从未读写)。"""
        mod = fresh_module
        ev = mod.SignalEvaluator()
        day1 = int(datetime(2026, 12, 18, 10, 0, 0).timestamp() * 1000)
        day2 = int(datetime(2026, 12, 19, 10, 0, 0).timestamp() * 1000)
        q = {"name": "X", "now": 10.0, "close": 10.0, "volume": 1000.0}
        for _ in range(mod.SignalEvaluator.WINDOW):
            ev.evaluate({"600519.SH": q}, mod.DEFAULT_CONFIG, now_ms=day1)
        assert len(ev._price_history["600519.SH"]) >= 15
        assert len(ev._vol_history["600519.SH"]) == mod.SignalEvaluator.WINDOW
        # 第二天首轮: 窗口必须清零
        ev.evaluate({"600519.SH": q}, mod.DEFAULT_CONFIG, now_ms=day2)
        assert len(ev._price_history["600519.SH"]) == 1
        assert len(ev._vol_history["600519.SH"]) == 1

    def test_same_day_does_not_clear(self, fresh_module):
        mod = fresh_module
        ev = mod.SignalEvaluator()
        t = int(datetime(2026, 12, 18, 10, 0, 0).timestamp() * 1000)
        q = {"name": "X", "now": 10.0, "close": 10.0, "volume": 1000.0}
        ev.evaluate({"600519.SH": q}, mod.DEFAULT_CONFIG, now_ms=t)
        ev.evaluate({"600519.SH": q}, mod.DEFAULT_CONFIG, now_ms=t + 60_000)
        assert len(ev._price_history["600519.SH"]) == 2


# ── 共振打分聚合 ─────────────────────────────────────────────


class TestScoreAndGate:
    def _poller(self, fresh_module, monkeypatch, cooldown=0):
        mod = fresh_module
        mod.save_config({"cooldown_seconds": cooldown, "signal_score_threshold": 60})
        monkeypatch.setattr(mod.POLLER, "_count_signals", lambda n: None)
        return mod, mod.POLLER

    def test_weak_single_candidate_suppressed(self, fresh_module, monkeypatch):
        mod, poller = self._poller(fresh_module, monkeypatch)
        out = poller._score_and_gate(
            [_sig(mod, kind="vwap_revert", side="buy", score=45.0)], mod.load_config()
        )
        assert out == []

    def test_strong_single_candidate_fires(self, fresh_module, monkeypatch):
        mod, poller = self._poller(fresh_module, monkeypatch)
        out = poller._score_and_gate(
            [_sig(mod, kind="price_change", side="buy", score=72.0)], mod.load_config()
        )
        assert len(out) == 1
        assert out[0].score == pytest.approx(72.0)
        assert out[0].kinds == ["price_change"]

    def test_confluence_boosts_total(self, fresh_module, monkeypatch):
        """跨组两个中弱候选共振 → 总分 = 50 + 0.35×45 = 65.75, 越过阈值。"""
        mod, poller = self._poller(fresh_module, monkeypatch)
        cands = [
            _sig(mod, kind="rsi_extreme", side="buy", score=50.0),
            _sig(mod, kind="price_change", side="buy", score=45.0),
        ]
        out = poller._score_and_gate(cands, mod.load_config())
        assert len(out) == 1
        assert out[0].score == pytest.approx(65.8)   # 50 + 0.35×45 = 65.75, round→65.8
        assert set(out[0].kinds) == {"rsi_extreme", "price_change"}
        assert out[0].kind == "rsi_extreme"   # 最高分候选为主 kind
        # 两条候选的 detail 都保留
        assert "detail-rsi_extreme" in out[0].detail
        assert "detail-price_change" in out[0].detail

    def test_mean_revert_candidates_do_not_stack(self, fresh_module, monkeypatch):
        """均值回归类内部高度相关: 只留最高分一条, 不叠共振 (避免越跌分越高)。"""
        mod, poller = self._poller(fresh_module, monkeypatch)
        cands = [
            _sig(mod, kind="rsi_extreme", side="buy", score=50.0),
            _sig(mod, kind="vwap_revert", side="buy", score=45.0),
            _sig(mod, kind="grid", side="buy", score=40.0),
        ]
        assert poller._score_and_gate(cands, mod.load_config()) == []
        # 单条达标时也只保留最高分策略
        out = poller._score_and_gate([
            _sig(mod, kind="rsi_extreme", side="sell", score=88.0, ts_ms=2000),
            _sig(mod, kind="boll_revert", side="sell", score=70.0, ts_ms=2000),
        ], mod.load_config())
        assert len(out) == 1 and out[0].kind == "rsi_extreme"
        assert out[0].kinds == ["rsi_extreme"]

    def test_score_threshold_zero_disables_filter(self, fresh_module, monkeypatch):
        """signal_score_threshold=0 → 不过滤 (旧行为: 候选全推)。"""
        mod, poller = self._poller(fresh_module, monkeypatch)
        mod.save_config({"signal_score_threshold": 0, "cooldown_seconds": 0})
        out = poller._score_and_gate(
            [_sig(mod, kind="vwap_revert", side="buy", score=10.0)], mod.load_config()
        )
        assert len(out) == 1

    def test_different_sides_not_merged(self, fresh_module, monkeypatch):
        mod, poller = self._poller(fresh_module, monkeypatch)
        cands = [
            _sig(mod, kind="rsi_extreme", side="buy", score=65.0),
            _sig(mod, kind="vwap_revert", side="sell", score=65.0),
        ]
        out = poller._score_and_gate(cands, mod.load_config())
        sides = sorted(s.side for s in out)
        assert sides == ["buy", "sell"]

    def test_tied_candidates_keep_stable_gate_key(self, fresh_module, monkeypatch):
        """多策略同分时 top.kind 固定, 不因排序切换导致闸门被 sweep 后 3 分钟重报同档。"""
        mod, poller = self._poller(fresh_module, monkeypatch, cooldown=0)
        cfg = {
            **mod.load_config(),
            "cooldown_seconds": 0,
            "min_symbol_interval_sec": 180,
            "max_daily_signals_per_symbol": 0,
            "symbol_overrides": {},
        }
        t0 = int(datetime(2026, 12, 21, 10, 0, 0).timestamp() * 1000)

        def pair(ts_ms: int, vwap_score: float, grid_score: float):
            return [
                _sig(mod, kind="vwap_revert", side="sell", score=vwap_score, ts_ms=ts_ms),
                _sig(mod, kind="grid", side="sell", score=grid_score, ts_ms=ts_ms),
            ]

        first = poller._score_and_gate(pair(t0, 92.0, 100.0), cfg, now_ms=t0)
        assert len(first) == 1
        assert first[0].kind == "grid"
        # 随后两者同为 100 分: 固定选 grid, 闸门 key 不变 → 不重报
        assert poller._score_and_gate(pair(t0 + 60_000, 100.0, 100.0), cfg, now_ms=t0 + 60_000) == []
        # 超过最小间隔仍同档 → 不应第三次 fire
        assert poller._score_and_gate(pair(t0 + 181_000, 100.0, 100.0), cfg, now_ms=t0 + 181_000) == []

    def test_virtual_time_drives_cooldown_and_day(self, fresh_module, monkeypatch):
        """mock 加速回放传入虚拟 now_ms: 冷却/闸门时间/交易日都按行情时间算。"""
        mod, poller = self._poller(fresh_module, monkeypatch, cooldown=90)
        cfg = {
            **mod.load_config(),
            "cooldown_seconds": 90,
            "min_symbol_interval_sec": 0,
            "max_daily_signals_per_symbol": 0,
            "symbol_overrides": {},
        }
        t0 = int(datetime(2026, 12, 21, 10, 0, 0).timestamp() * 1000)
        captured: dict = {}
        real_feed = poller._gate.feed

        def spy_feed(key, cond, level=0, now=None, min_refire_sec=60.0, day=None):
            captured.update(day=day, now=now)
            return real_feed(key, cond, level=level, now=now,
                             min_refire_sec=min_refire_sec, day=day)

        monkeypatch.setattr(poller._gate, "feed", spy_feed)
        first = _sig(mod, kind="price_change", side="buy", score=70.0, ts_ms=t0)
        assert len(poller._score_and_gate([first], cfg, now_ms=t0)) == 1
        assert captured["day"] == "2026-12-21"
        assert captured["now"] == pytest.approx(t0 / 1000.0)

        # 解触后 30s 再入 < 90s 冷却 → 拦下
        poller._score_and_gate([], cfg, now_ms=t0 + 10_000)
        blocked = _sig(mod, kind="price_change", side="buy", score=70.0, ts_ms=t0 + 30_000)
        assert poller._score_and_gate([blocked], cfg, now_ms=t0 + 30_000) == []
        # 冷却期内被拦时闸门会保留 active, 先解触再在 >90s 处重入 → 放行
        poller._score_and_gate([], cfg, now_ms=t0 + 60_000)
        later = _sig(mod, kind="price_change", side="buy", score=70.0, price=9.9, ts_ms=t0 + 100_000)
        assert len(poller._score_and_gate([later], cfg, now_ms=t0 + 100_000)) == 1

    def test_virtual_time_drives_min_interval_and_daily_budget(
        self, fresh_module, monkeypatch
    ):
        mod, poller = self._poller(fresh_module, monkeypatch, cooldown=0)
        cfg = {
            **mod.load_config(),
            "cooldown_seconds": 0,
            "min_symbol_interval_sec": 180,
            "max_daily_signals_per_symbol": 0,
            "symbol_overrides": {},
        }
        t0 = int(datetime(2026, 12, 21, 10, 0, 0).timestamp() * 1000)
        buy = _sig(mod, kind="price_change", side="buy", score=70.0, ts_ms=t0)
        assert len(poller._score_and_gate([buy], cfg, now_ms=t0)) == 1
        sell_soon = _sig(mod, kind="price_change", side="sell", score=70.0,
                         change_pct=-3.5, ts_ms=t0 + 60_000)
        assert poller._score_and_gate([sell_soon], cfg, now_ms=t0 + 60_000) == []
        sell_later = _sig(mod, kind="price_change", side="sell", score=70.0,
                          change_pct=-3.5, price=10.3, ts_ms=t0 + 200_000)
        assert len(poller._score_and_gate([sell_later], cfg, now_ms=t0 + 200_000)) == 1

        # 日预算按虚拟时间归属交易日; 次日重新计量
        p2 = mod.TSignalPoller()
        budget_cfg = {
            **cfg,
            "min_symbol_interval_sec": 0,
            "max_daily_signals_per_symbol": 1,
        }
        assert len(p2._score_and_gate([buy], budget_cfg, now_ms=t0)) == 1
        assert p2._score_and_gate([sell_soon], budget_cfg, now_ms=t0 + 60_000) == []
        next_day = _sig(mod, kind="price_change", side="buy", score=70.0,
                        ts_ms=t0 + 86_400_000)
        assert len(p2._score_and_gate([next_day], budget_cfg,
                                      now_ms=t0 + 86_400_000)) == 1

    def test_gate_day_param_passed(self, fresh_module, monkeypatch):
        """闸门 feed 必须携带交易日 (跨日复位由 SignalGate 完成)。"""
        mod, poller = self._poller(fresh_module, monkeypatch)
        captured = {}

        real_feed = poller._gate.feed

        def _spy_feed(key, cond, level=0, now=None, min_refire_sec=60.0, day=None):
            captured["day"] = day
            return real_feed(key, cond, level=level, now=now,
                             min_refire_sec=min_refire_sec, day=day)

        monkeypatch.setattr(poller._gate, "feed", _spy_feed)
        poller._score_and_gate(
            [_sig(mod, kind="price_change", side="buy", score=90.0)], mod.load_config()
        )
        assert captured["day"] == datetime.now().strftime("%Y-%m-%d")

    def test_gate_state_persists_across_restart(self, fresh_module):
        """重启(--reload)后恢复今日闸门/冷却状态: 同一档位不重复 fire, 恶化跨档仍可升级。"""
        import time as _time

        mod = fresh_module
        mod.save_config({"cooldown_seconds": 90, "signal_score_threshold": 60})
        cfg = {
            **mod.load_config(),
            "cooldown_seconds": 90,
            "min_symbol_interval_sec": 0,
            "max_daily_signals_per_symbol": 0,
            "symbol_overrides": {},
        }
        now_ms = int(_time.time() * 1000)
        p1 = mod.TSignalPoller()
        first = _sig(mod, kind=mod.KIND_GRID, side="sell", score=100.0, ts_ms=now_ms)
        first.gate_level = 1
        assert len(p1._score_and_gate([first], cfg, now_ms=now_ms)) == 1
        # 模拟进程重启: 新 poller 从同一数据目录恢复状态
        p2 = mod.TSignalPoller()
        same = _sig(mod, kind=mod.KIND_GRID, side="sell", score=100.0, ts_ms=now_ms + 4_000)
        same.gate_level = 1
        assert p2._score_and_gate([same], cfg, now_ms=now_ms + 4_000) == []
        # 恶化到新档位且过冷却 → 升级重报 (同向滞回要求顺向再走出波段: 卖方向上 1%)
        deeper = _sig(mod, kind=mod.KIND_GRID, side="sell", score=100.0,
                      ts_ms=now_ms + 95_000, price=10.1)
        deeper.gate_level = 2
        assert len(p2._score_and_gate([deeper], cfg, now_ms=now_ms + 95_000)) == 1

    @pytest.mark.parametrize(("symbol", "caps", "last"), [
        ("600519.SH", (3, 6, 8), 14),
        ("00700.HK", (3, 7, 10), 15),
        ("NVDA.US", (4, 9, 12), 15),
    ])
    @pytest.mark.parametrize("month", [1, 7])
    def test_market_budget_release(self, fresh_module, symbol, caps, last, month):
        mod = fresh_module
        tz = mod.US_TZ if symbol.endswith(".US") else mod.CN_TZ

        def limits(hour, minute):
            ts = int(datetime(2026, month, 8, hour, minute, tzinfo=tz).timestamp() * 1000)
            return mod.signal_budget(symbol, ts, -1)

        assert limits(10, 29) == (caps[0], caps[2], "10:30")
        assert limits(10, 30) == (caps[1], caps[2], f"{last}:00")
        assert limits(last - 1, 59)[0] == caps[1]
        assert limits(last, 0) == (caps[2], caps[2], None)

    def test_dynamic_budget_carry_and_same_batch(self, fresh_module, monkeypatch):
        mod, poller = self._poller(fresh_module, monkeypatch)
        cfg = {**mod.DEFAULT_CONFIG, "min_symbol_interval_sec": 0}
        key = "2026-12-21|600519.SH"
        poller._mock.symbol_day_budget[key] = 2

        def fire(hour, minute):
            ts = int(datetime(2026, 12, 21, hour, minute, tzinfo=mod.CN_TZ).timestamp() * 1000)
            candidates = [_sig(mod, side=side, ts_ms=ts, source="mock") for side in ("buy", "sell")]
            return poller._score_and_gate(candidates, cfg, now_ms=ts, source="mock")

        assert len(fire(10, 10)) == 1
        assert not fire(10, 20)
        assert poller._mock.symbol_day_budget[key] == 3
        assert poller._real.symbol_day_budget == {}
        poller._mock.symbol_day_budget[key] = 1
        ts = int(datetime(2026, 12, 21, 13, 5, tzinfo=mod.CN_TZ).timestamp() * 1000)
        assert mod.signal_budget("600519.SH", ts, -1)[0] - poller._mock.symbol_day_budget[key] == 5
        assert mod.signal_budget("600519.SH", ts, 2) == (2, 2, None)
        assert mod.signal_budget("600519.SH", ts, 0) == (0, 0, None)
        with pytest.raises(ValueError):
            mod.save_config({"max_daily_signals_per_symbol": -2})

    def test_budget_api_uses_mock_clock_and_override(self, fresh_module, monkeypatch):
        mod = fresh_module
        symbols = ["600519.SH", "00700.HK"]
        monkeypatch.setattr(mod.POLLER.positions(), "list_enabled_symbols", lambda: symbols)
        mod.save_config({"symbol_overrides": {"00700.HK": {"max_daily_signals_per_symbol": 5}}})
        runtime = mod.POLLER._mock
        runtime.last_mock_now_ms = int(datetime(2026, 12, 21, 13, 0, tzinfo=mod.CN_TZ).timestamp() * 1000)
        runtime.symbol_day_budget["2026-12-21|600519.SH"] = 1
        budgets = mod.get_recent(today=1, source="mock")["budgets"]
        assert budgets["600519.SH"] == {"used": 1, "cap": 6, "total": 8, "next_at": "14:00"}
        assert budgets["00700.HK"] == {"used": 0, "cap": 5, "total": 5, "next_at": None}

    def test_budget_blocked_candidate_keeps_active_state(
        self, fresh_module, monkeypatch
    ):
        """候选仍成立但被日预算拦下时, 不能因 sweep 清掉 active 导致预算放开后重报。"""
        mod, poller = self._poller(fresh_module, monkeypatch)
        cfg = {
            **mod.load_config(),
            "cooldown_seconds": 0,
            "min_symbol_interval_sec": 0,
            "max_daily_signals_per_symbol": 1,
            "signal_score_threshold": 60,
            "symbol_overrides": {},
        }
        t0 = int(datetime(2026, 12, 21, 10, 0, 0).timestamp() * 1000)
        buy = _sig(mod, kind="price_change", side="buy", score=70.0, ts_ms=t0)
        assert len(poller._score_and_gate([buy], cfg, now_ms=t0)) == 1
        key = ("600519.SH", "price_change", "buy")
        assert key in poller._gate.snapshot()["active"]

        again = _sig(mod, kind="price_change", side="buy", score=70.0, ts_ms=t0 + 60_000)
        assert poller._score_and_gate([again], cfg, now_ms=t0 + 60_000) == []
        assert key in poller._gate.snapshot()["active"]

    def test_mock_runtime_does_not_block_real_same_day_signal(
        self, fresh_module, monkeypatch
    ):
        """mock 回放耗尽日预算/置位闸门后，同日 real 信号仍应独立放行。"""
        mod, poller = self._poller(fresh_module, monkeypatch)
        cfg = {
            **mod.load_config(),
            "cooldown_seconds": 0,
            "min_symbol_interval_sec": 180,
            "max_daily_signals_per_symbol": 1,
            "symbol_overrides": {},
        }
        t0 = int(datetime(2026, 12, 22, 10, 50, 0).timestamp() * 1000)
        mock_sig = _sig(mod, kind="grid", side="buy", score=80.0, ts_ms=t0, source="mock")
        assert len(poller._score_and_gate([mock_sig], cfg, now_ms=t0, source="mock")) == 1
        # 同日 60s 后 real 同标的: 既在 mock 的最小间隔内, mock 日预算也已耗尽
        real_sig = _sig(mod, kind="grid", side="buy", score=80.0, ts_ms=t0 + 60_000)
        accepted = poller._score_and_gate([real_sig], cfg, now_ms=t0 + 60_000, source="real")
        assert len(accepted) == 1
        assert poller._mock.symbol_day_budget["2026-12-22|600519.SH"] == 1
        assert poller._real.symbol_day_budget["2026-12-22|600519.SH"] == 1


# ── OutcomeTracker: 前向收益标注 + 胜率降权 ──────────────────


class TestOutcomeTracker:
    def _bars_at(self, mod, sig_ts, offset_min, price, volume=None):
        store = mod.IntradayKlineStore()
        store.append("600519.SH", sig_ts + offset_min * 60_000, price, volume)
        return store

    def test_settle_marks_hit_for_buy(self, fresh_module, tmp_data_dir):
        mod = fresh_module
        tracker = mod.OutcomeTracker(tmp_data_dir)
        base = int(datetime.now(mod.CN_TZ).replace(hour=11, minute=0).timestamp() * 1000) - 3600_000
        tracker.track(_sig(mod, kind="vwap_revert", side="buy", ts_ms=base, price=10.0).to_dict())
        store = self._bars_at(mod, base, 15, 10.1)  # +15 分钟价 10.1 → +1%
        tracker.settle(store, now_ms=base + 17 * 60_000)
        stats = tracker.stats(days=5)
        assert len(stats) == 1
        st = stats[0]
        assert st["symbol"] == "600519.SH"
        assert st["kind"] == "vwap_revert"
        assert st["n"] == 1 and st["wins"] == 1
        assert st["hit_rate"] == pytest.approx(1.0)
        assert st["avg_r15"] == pytest.approx(1.0)

    def test_settle_marks_miss_for_sell(self, fresh_module, tmp_data_dir):
        """卖出信号 +15 分钟价格上涨 → miss。"""
        mod = fresh_module
        tracker = mod.OutcomeTracker(tmp_data_dir)
        base = int(datetime.now(mod.CN_TZ).replace(hour=11, minute=0).timestamp() * 1000) - 3600_000
        tracker.track(_sig(mod, kind="price_change", side="sell", ts_ms=base, price=10.0).to_dict())
        store = self._bars_at(mod, base, 15, 10.05)
        tracker.settle(store, now_ms=base + 17 * 60_000)
        st = tracker.stats(days=5)[0]
        assert st["n"] == 1 and st["wins"] == 0

    def test_neutral_side_excluded_from_stats(self, fresh_module, tmp_data_dir):
        """无方向信号 (量比) 不参与胜率。"""
        mod = fresh_module
        tracker = mod.OutcomeTracker(tmp_data_dir)
        base = int(datetime.now(mod.CN_TZ).replace(hour=11, minute=0).timestamp() * 1000) - 3600_000
        tracker.track(_sig(mod, kind="volume_surge", side="", ts_ms=base).to_dict())
        store = self._bars_at(mod, base, 15, 10.5)
        tracker.settle(store, now_ms=base + 17 * 60_000)
        assert tracker.stats(days=5) == []

    def test_pending_not_settled_before_15min(self, fresh_module, tmp_data_dir):
        mod = fresh_module
        tracker = mod.OutcomeTracker(tmp_data_dir)
        base = int(datetime.now(mod.CN_TZ).replace(hour=11, minute=0).timestamp() * 1000)
        tracker.track(_sig(mod, side="buy", ts_ms=base).to_dict())
        store = self._bars_at(mod, base, 5, 10.2)  # 只有 +5 分钟 bar
        tracker.settle(store, now_ms=base + 6 * 60_000)
        assert tracker.stats(days=5) == []  # 未 settle

    def test_low_hit_rate_damps_weight(self, fresh_module, tmp_data_dir):
        """8 次全 miss → weight 0.3 (自动降权); 重启后仍生效 (持久化)。"""
        mod = fresh_module
        tracker = mod.OutcomeTracker(tmp_data_dir)
        now = datetime.now(mod.CN_TZ).replace(hour=11, minute=0)
        for i in range(8):
            ts = int((now - timedelta(minutes=5 * (i + 1))).timestamp() * 1000)
            tracker.track(_sig(mod, kind="vwap_revert", side="buy", ts_ms=ts).to_dict())
            store = self._bars_at(mod, ts, 15, 9.9)  # 下跌 → buy 全 miss
            tracker.settle(store, now_ms=ts + 17 * 60_000)
        assert tracker.weight("600519.SH", "vwap_revert") == 0.3
        # 持久化: 重建 tracker 后权重仍在
        tracker2 = mod.OutcomeTracker(tmp_data_dir)
        assert tracker2.weight("600519.SH", "vwap_revert") == 0.3
        # 其他组合不受影响
        assert tracker2.weight("600519.SH", "price_change") == 1.0

    def test_high_hit_rate_boosts_weight(self, fresh_module, tmp_data_dir):
        mod = fresh_module
        tracker = mod.OutcomeTracker(tmp_data_dir)
        now = datetime.now(mod.CN_TZ).replace(hour=11, minute=0)
        for i in range(8):
            ts = int((now - timedelta(minutes=5 * (i + 1))).timestamp() * 1000)
            tracker.track(_sig(mod, kind="range_break", side="buy", ts_ms=ts).to_dict())
            store = self._bars_at(mod, ts, 15, 10.5)  # 上涨 → buy 全 hit
            tracker.settle(store, now_ms=ts + 17 * 60_000)
        assert tracker.weight("600519.SH", "range_break") == pytest.approx(1.15)


# ── 评估器打分 + 语境叠加 ────────────────────────────────────


class TestEvaluatorScoring:
    def test_price_change_score_at_threshold(self, fresh_module):
        mod = fresh_module
        ev = mod.SignalEvaluator()
        quotes = {"600519.SH": {"name": "X", "now": 10.35, "close": 10.0}}
        cfg = {**mod.DEFAULT_CONFIG, "strategies": [mod.KIND_PRICE]}
        sigs = ev.evaluate(quotes, cfg, now_ms=1)
        s = next(s for s in sigs if s.kind == mod.KIND_PRICE)
        assert s.score == pytest.approx(3.5 / 3.0 * 60.0)

    def test_evaluator_with_bar_store_applies_session_and_flow(self, fresh_module, monkeypatch):
        """bar 预热后: 时段加权与主动买卖流生效; 冷启动 (bar 不足) 不干预。"""
        mod = fresh_module
        store = mod.IntradayKlineStore()
        ev = mod.SignalEvaluator(bar_store=store)
        # 冷启动: 无 bar → 时段加权不生效 (score 保持 60 级别, 不被 9:31-10:00 ×0.8)
        quotes = {"600519.SH": {"name": "X", "now": 10.35, "close": 10.0}}
        cfg = {**mod.DEFAULT_CONFIG, "strategies": [mod.KIND_PRICE]}
        sigs = ev.evaluate(quotes, cfg, now_ms=1)
        assert sigs[0].score == pytest.approx(70.0)

    def test_true_volume_ratio_used_when_history_available(self, tmp_data_dir, fresh_module):
        """有 5 日同时段分钟历史 → 用真量比; detail 标注「真量比」。"""
        mod = fresh_module
        path = tmp_data_dir / "user_data" / "t_minute_bars" / "600519.SH.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        # 历史日 10:30 分钟量均 100 手
        lines = []
        for i, day in enumerate(["2026-12-15", "2026-12-16", "2026-12-17"]):
            ts = int(datetime(2026, 12, 15 + i, 10, 30, 0).timestamp() * 1000)
            lines.append(json.dumps({
                "d": day, "ts_ms": ts, "o": 10.0, "h": 10.0, "l": 10.0, "c": 10.0, "v": 100.0,
            }))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        store = mod.IntradayKlineStore(tmp_data_dir)
        ev = mod.SignalEvaluator(bar_store=store)
        # 今日 10:30, 本分钟量 600 手 (累计量差分) → 真量比 6x ≥ 5x 阈值
        ts_prev = int(datetime(2026, 12, 18, 10, 29, 30).timestamp() * 1000)
        ts = int(datetime(2026, 12, 18, 10, 30, 0).timestamp() * 1000)
        store.append("600519.SH", ts_prev, 10.0, 100.0)
        store.append("600519.SH", ts, 10.0, 700.0)   # 分钟量 = 700 - 100 = 600
        quotes = {"600519.SH": {
            "name": "X", "now": 10.0, "close": 10.0, "volume": 700.0, "amount": 700.0 * 100 * 10.0,
        }}
        cfg = {**mod.DEFAULT_CONFIG, "strategies": [mod.KIND_VOLUME]}
        sigs = ev.evaluate(quotes, cfg, now_ms=ts)
        vol_sigs = [s for s in sigs if s.kind == mod.KIND_VOLUME]
        assert len(vol_sigs) == 1
        assert "真量比" in vol_sigs[0].detail


# ── 配置缓存 + 新键校验 ──────────────────────────────────────


class TestConfigCacheAndValidation:
    def test_external_file_change_detected(self, fresh_module, tmp_data_dir):
        """外部直接改配置文件 (mtime 变化) → 下次 load 立即生效。"""
        mod = fresh_module
        path = tmp_data_dir / "user_data" / "t_signal_config.json"
        mod.save_config({"auto_push_to_feishu": False})
        assert mod.load_config()["auto_push_to_feishu"] is False
        # 外部覆盖
        path.write_text(json.dumps({**json.loads(path.read_text()), "auto_push_to_feishu": True}),
                        encoding="utf-8")
        assert mod.load_config()["auto_push_to_feishu"] is True

    def test_new_keys_validated(self, fresh_module):
        mod = fresh_module
        with pytest.raises(ValueError, match="signal_score_threshold"):
            mod.save_config({"signal_score_threshold": 101})
        with pytest.raises(ValueError, match="signal_score_threshold"):
            mod.save_config({"signal_score_threshold": -1})
        with pytest.raises(ValueError, match="regime_filter"):
            mod.save_config({"regime_filter": "yes"})
        with pytest.raises(ValueError, match="session_weight"):
            mod.save_config({"session_weight": 1})
        cfg = mod.save_config({"signal_score_threshold": 70})
        assert cfg["signal_score_threshold"] == 70

    def test_new_keys_have_defaults(self, fresh_module):
        mod = fresh_module
        cfg = mod.load_config()
        assert cfg["signal_score_threshold"] == 60
        assert cfg["regime_filter"] is True
        assert cfg["session_weight"] is True


# ── 双链路互斥 ───────────────────────────────────────────────


class TestDualPathMutex:
    def _client(self, fresh_module):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(fresh_module.router)
        return TestClient(app)

    def test_start_409_when_scheduler_takes_over(self, fresh_module, monkeypatch):
        mod = fresh_module
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        r = self._client(mod).post("/api/custom/t-signal/start")
        assert r.status_code == 409
        assert mod.POLLER.running is False

    def test_start_ok_when_scheduler_disabled(self, fresh_module, monkeypatch):
        mod = fresh_module
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: False)
        r = self._client(mod).post("/api/custom/t-signal/start")
        assert r.status_code == 200
        mod.POLLER.stop()

    def test_scheduler_feed_stops_fallback_thread(self, fresh_module, monkeypatch):
        """调度器喂数据时自动停掉 /start 兜底自轮询线程。"""
        import polars as pl


        mod = fresh_module
        poller = mod.POLLER
        poller.start()
        assert poller.running is True
        # 空 df → 互斥停线程发生在 emptiness 检查之后? 顺序: 先查 empty 再互斥,
        # 因此这里需要非空 df
        row = {
            "symbol": "600519.SH", "name": "贵州茅台", "asset_type": "stock",
            "last_price": 10.0, "open": 10.0, "prev_close": 10.0,
            "high": 10.0, "low": 10.0, "change_pct": 0.0,
            "volume": 100.0, "amount": 1000.0,
            "bid1_price": 10.0, "ask1_price": 10.0,
            "bid1_volume": 1.0, "ask1_volume": 1.0,
            "source": "sina", "ts_ms": 1, "trade_date": datetime.now().date(),
        }
        df = pl.DataFrame([row], schema=__import__(
            "app.data_providers.free_realtime.schemas", fromlist=["FREE_REALTIME_SCHEMA"]
        ).FREE_REALTIME_SCHEMA)
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: False)
        poller.on_realtime_df(df, source="real")
        assert poller.running is False


# ── 推送失败回滚 ─────────────────────────────────────────────


class TestPushRollback:
    def test_push_fail_restores_gate(self, fresh_module, monkeypatch):
        """推送失败 → 闸门快照回滚, 条件仍成立时下一轮重新放行。"""
        mod = fresh_module
        mod.save_config({"cooldown_seconds": 0, "strategies": ["price_change"], "auto_push_to_feishu": True})
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        poller = mod.POLLER
        monkeypatch.setattr(poller._positions, "list_enabled_symbols", lambda: ["600519.SH"])
        monkeypatch.setattr(poller, "_count_signals", lambda n: None)
        monkeypatch.setattr(poller._pusher, "push", lambda sigs: None)  # 模拟推送丢失

        def _df(change_pct: float):
            import polars as pl

            from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA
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

        # 第一轮触发 (闸门置位, pending_rollback 待推送)
        poller.on_realtime_df(_df(-3.6), source="mock")
        gate_before = poller._mock.gate.snapshot()
        assert ("600519.SH", "price_change", "buy") in gate_before["active"] or \
               ("600519.SH", "price_change", "sell") in gate_before["active"]
        # 模拟推送失败回调
        poller._on_push_fail([])
        gate_after = poller._mock.gate.snapshot()
        assert gate_after["active"] == {}  # 快照回滚 → 闸门复位
        # 第二轮同条件 → 重新 fire
        poller.on_realtime_df(_df(-3.6), source="mock")
        # on_realtime_df 不返回值, 用 gate 状态确认已重新放行
        snap = poller._mock.gate.snapshot()
        assert len(snap["active"]) == 1

    def test_push_fail_noop_without_pending(self, fresh_module):
        mod = fresh_module
        mod.POLLER._pending_rollback = None
        # 不应抛异常
        mod.POLLER._on_push_fail([])


# ── /stats 端点 ──────────────────────────────────────────────


class TestStatsEndpoint:
    def test_stats_empty(self, fresh_module):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(fresh_module.router)
        client = TestClient(app)
        r = client.get("/api/custom/t-signal/stats")
        assert r.status_code == 200
        body = r.json()
        assert body["items"] == [] and body["count"] == 0

    def test_recent_today_filter(self, fresh_module):
        """?today=1 过滤非当日信号 (服务端下推过滤)。"""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        mod = fresh_module
        app = FastAPI()
        app.include_router(mod.router)
        client = TestClient(app)
        store = mod.POLLER.signal_store()
        store.append(mod.TSignal(kind="price_change", symbol="600519.SH", name="X",
                                 ts_ms=int(datetime.now().timestamp() * 1000),
                                 price=10.0, prev_close=9.5, change_pct=5.0,
                                 detail="today", severity="high"))
        store.append(mod.TSignal(kind="price_change", symbol="600519.SH", name="X",
                                 ts_ms=1000,  # 1970 → 非今日
                                 price=10.0, prev_close=9.5, change_pct=5.0,
                                 detail="old", severity="high"))
        body = client.get("/api/custom/t-signal/recent?today=1").json()
        assert body["count"] == 1
        assert body["items"][0]["detail"] == "today"
        body_all = client.get("/api/custom/t-signal/recent").json()
        assert body_all["count"] == 2

    def test_recent_filters_by_source(self, fresh_module):
        """?source=real|mock 隔离真实与测试页 mock 信号。"""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        mod = fresh_module
        app = FastAPI()
        app.include_router(mod.router)
        client = TestClient(app)
        store = mod.POLLER.signal_store()
        store.append(mod.TSignal(kind="price_change", symbol="600519.SH", name="X",
                                 ts_ms=1000, price=10.0, prev_close=9.5, change_pct=5.0,
                                 detail="real-one", severity="high", source="real"))
        store.append(mod.TSignal(kind="price_change", symbol="600519.SH", name="X",
                                 ts_ms=2000, price=20.0, prev_close=19.0, change_pct=5.0,
                                 detail="mock-one", severity="high", source="mock"))
        body_real = client.get("/api/custom/t-signal/recent?source=real").json()
        assert body_real["count"] == 1 and body_real["items"][0]["detail"] == "real-one"
        body_mock = client.get("/api/custom/t-signal/recent?source=mock").json()
        assert body_mock["count"] == 1 and body_mock["items"][0]["detail"] == "mock-one"
        body_all = client.get("/api/custom/t-signal/recent").json()
        assert body_all["count"] == 2

    def test_recent_today_uses_mock_replay_session_day(self, fresh_module, monkeypatch):
        """mock 回放 18 号时 ?today=1 按回放交易日过滤, 不按挂钟今天。"""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.custom import free_realtime_ext

        mod = fresh_module
        monkeypatch.setitem(free_realtime_ext._test_state, "mock_running", True)
        monkeypatch.setitem(
            free_realtime_ext._test_state,
            "config",
            {"mode": "real", "replay_date": "2026-12-18"},
        )
        app = FastAPI()
        app.include_router(mod.router)
        client = TestClient(app)
        store = mod.POLLER.signal_store()
        ts_18 = int(datetime(2026, 12, 18, 10, 0).timestamp() * 1000)
        ts_21 = int(datetime(2026, 12, 21, 10, 0).timestamp() * 1000)
        store.append(mod.TSignal(kind="price_change", symbol="02513.HK", name="智谱",
                                 ts_ms=ts_18, price=500.0, prev_close=475.8,
                                 change_pct=5.0, detail="replay-18", severity="high",
                                 source="mock"))
        store.append(mod.TSignal(kind="price_change", symbol="02513.HK", name="智谱",
                                 ts_ms=ts_21, price=520.0, prev_close=510.0,
                                 change_pct=2.0, detail="today-21", severity="high"))
        body = client.get("/api/custom/t-signal/recent?today=1").json()
        assert body["count"] == 1
        assert body["items"][0]["detail"] == "replay-18"


# ── mock 测试数据清理 + 语境层跳过 + mock 累计量口径 ───────────


class TestMockCleanup:
    def test_purge_source_signals(self, fresh_module):
        """SignalStore.purge_source 删 mock 留 real (内存 + 落盘)。"""
        mod = fresh_module
        store = mod.POLLER.signal_store()
        store.append(_sig(mod, source="mock"))
        store.append(_sig(mod, source="real"))
        store.append(_sig(mod, source="mock"))
        removed = store.purge_source("mock")
        assert removed == 2
        left = store.list_recent(50)
        assert len(left) == 1 and left[0]["source"] == "real"
        # 落盘也清了
        lines = (mod.POLLER.signal_store()._path).read_text(encoding="utf-8").splitlines()
        assert all(json.loads(ln).get("source") != "mock" for ln in lines if ln.strip())

    def test_purge_source_outcomes(self, fresh_module):
        mod = fresh_module
        tracker = mod.POLLER.outcomes()
        tracker.track({"ts_ms": 1, "symbol": "600519.SH", "kind": "price_change", "source": "mock"})
        tracker.track({"ts_ms": 2, "symbol": "600519.SH", "kind": "price_change", "source": "real"})
        removed = tracker.purge_source("mock")
        assert removed == 1
        assert all(r.get("source") != "mock" for r in tracker._records)
        assert all(rec.get("source") != "mock" for rec in tracker._pending.values())

    def test_clear_mock_decrements_today_counter(self, fresh_module):
        """清空 mock 测试数据时同步扣减今日信号计数，避免状态栏与列表数量不一致。"""
        mod = fresh_module
        poller = mod.POLLER
        store = poller.signal_store()
        store.append(_sig(mod, source="mock"))
        store.append(_sig(mod, source="mock"))
        store.append(_sig(mod, source="real"))
        poller._signals_today = 5
        poller._signals_today_date = datetime.now().strftime("%Y-%m-%d")
        cleaned = poller.clear_mock_test_data()
        assert cleaned["signals"] == 2
        assert poller._signals_today == 3

    def test_clear_mock_resets_gate_same_day_refire(self, fresh_module, monkeypatch):
        """清理后同日重跑 mock: 残留闸门不再吞首报。"""
        mod = fresh_module
        mod.save_config({"cooldown_seconds": 0, "strategies": ["price_change"]})
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        poller = mod.POLLER
        monkeypatch.setattr(poller._positions, "list_enabled_symbols", lambda: ["600519.SH"])
        monkeypatch.setattr(poller, "_count_signals", lambda n: None)
        monkeypatch.setattr(poller._pusher, "push", lambda sigs: None)

        def _df():
            import polars as pl

            from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA
            now = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
            row = {
                "symbol": "600519.SH", "name": "贵州茅台", "asset_type": "stock",
                "last_price": 10.4, "open": 10.0, "prev_close": 10.0,
                "high": 10.4, "low": 9.9, "change_pct": 0.04,
                "volume": 100000.0, "amount": 1.5e9,
                "bid1_price": 10.4, "ask1_price": 10.4,
                "bid1_volume": 100.0, "ask1_volume": 100.0,
                "source": "mock", "ts_ms": int(now.timestamp() * 1000),
                "trade_date": now.date(),
            }
            return pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA)

        poller.on_realtime_df(_df(), source="mock")
        assert len(poller._mock.gate.snapshot()["active"]) == 1
        # 清空 mock 测试数据 → 闸门复位 + mock 信号清除
        cleaned = poller.clear_mock_test_data()
        assert cleaned["signals"] >= 1
        assert poller._mock.gate.snapshot()["active"] == {}
        # 同日重跑 → 条件成立再次 fire
        poller.on_realtime_df(_df(), source="mock")
        assert len(poller._mock.gate.snapshot()["active"]) == 1

    def test_clear_mock_preserves_real_runtime_state(self, fresh_module, monkeypatch):
        """清空 mock 只复位 mock 运行态, 不影响 real 闸门/预算/分钟 bar。"""
        mod = fresh_module
        mod.save_config({"cooldown_seconds": 0, "strategies": ["price_change"]})
        poller = mod.TSignalPoller()
        cfg = {
            **mod.load_config(),
            "cooldown_seconds": 0,
            "min_symbol_interval_sec": 180,
            "max_daily_signals_per_symbol": 1,
            "symbol_overrides": {},
        }
        t0 = int(datetime(2026, 12, 22, 10, 0, 0).timestamp() * 1000)
        real_sig = _sig(mod, kind="price_change", side="buy", score=80.0, ts_ms=t0)
        assert len(poller._score_and_gate([real_sig], cfg, now_ms=t0, source="real")) == 1
        poller._real.intraday.append("600519.SH", t0, 10.0, 1000.0)
        poller._mock.intraday.append("600519.SH", t0, 99.0, 1000.0)
        cleaned = poller.clear_mock_test_data()
        assert cleaned["memory_bars"] == 1
        assert len(poller._real.intraday.list_today("600519.SH")) == 1
        assert poller._real.symbol_day_budget["2026-12-22|600519.SH"] == 1
        assert len(poller._real.gate.snapshot()["active"]) == 1
        assert poller._mock.intraday.list_today("600519.SH") == []
        assert poller._mock.symbol_day_budget == {}
        assert poller._mock.gate.snapshot()["active"] == {}

    def test_clear_mock_purges_signals_file(self, fresh_module, monkeypatch):
        """t_signals.jsonl 中的 mock 记录被物理删除, real 记录保留。"""
        mod = fresh_module
        mod.save_config({"cooldown_seconds": 0, "strategies": ["price_change"]})
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        poller = mod.POLLER
        monkeypatch.setattr(poller._positions, "list_enabled_symbols", lambda: ["600519.SH"])
        monkeypatch.setattr(poller, "_count_signals", lambda n: None)
        monkeypatch.setattr(poller._pusher, "push", lambda sigs: None)
        # 先放一条 real 信号
        poller.signal_store().append(_sig(mod, source="real"))
        # 再触发一条 mock 信号
        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA
        now = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
        row = {
            "symbol": "600519.SH", "name": "贵州茅台", "asset_type": "stock",
            "last_price": 10.4, "open": 10.0, "prev_close": 10.0,
            "high": 10.4, "low": 9.9, "change_pct": 0.04,
            "volume": 100000.0, "amount": 1.5e9,
            "bid1_price": 10.4, "ask1_price": 10.4,
            "bid1_volume": 100.0, "ask1_volume": 100.0,
            "source": "mock", "ts_ms": int(now.timestamp() * 1000),
            "trade_date": now.date(),
        }
        poller.on_realtime_df(pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA), source="mock")
        poller.clear_mock_test_data()
        lines = poller.signal_store()._path.read_text(encoding="utf-8").splitlines()
        sources = [json.loads(ln).get("source") for ln in lines if ln.strip()]
        assert "mock" not in sources
        assert "real" in sources


class TestContextSkipForMock:
    def test_mock_skips_regime_suppression(self, fresh_module, tmp_data_dir):
        """context=False (mock) 时 regime/时段/买卖流不再压分: 阈值处 60 分候选原样保留。"""
        mod = fresh_module
        store = mod.IntradayKlineStore(tmp_data_dir)
        ev = mod.SignalEvaluator(bar_store=store)
        # 预置 20 根持续下跌的阴线分钟 bar (v>0) → regime=trend_down, 买卖流为负
        base_ts = int(datetime(2026, 12, 20, 10, 0, 0).timestamp() * 1000)
        for i in range(20):
            p_hi = 10.0 - i * 0.01
            ts = base_ts + i * 60_000
            store.append("600519.SH", ts, p_hi, 5000.0 + i * 100.0, persist=False)
            store.append("600519.SH", ts + 30_000, p_hi - 0.005,
                         5000.0 + i * 100.0 + 50.0, persist=False)  # 同分钟收低 → 阴线
        quotes = {"600519.SH": {
            "name": "X", "now": 9.8, "close": 10.0,
            "volume": 20000.0, "amount": 20000.0 * 100 * 9.8,
            "bid1_volume": 1000.0, "ask1_volume": 400.0,  # 失衡度 0.6 = 阈值 → buy 候选 60 分
        }}
        cfg = {**mod.DEFAULT_CONFIG, "strategies": [mod.KIND_BIG_ORDER]}
        cfg["big_order_imbalance_threshold"] = 0.6
        # context=True: 负买卖流压 buy 候选 → <60
        with_ctx = ev.evaluate(dict(quotes), cfg, base_ts + 21 * 60_000, context=True)
        without_ctx = ev.evaluate(dict(quotes), cfg, base_ts + 21 * 60_000, context=False)
        buy_with = [s for s in with_ctx if s.side == "buy" and s.kind == "big_order_imbalance"]
        buy_without = [s for s in without_ctx if s.side == "buy" and s.kind == "big_order_imbalance"]
        assert buy_without and buy_without[0].score == pytest.approx(60.0)
        if buy_with:
            assert buy_with[0].score < 60.0


class TestMockCumulativeVolume:
    def test_volume_is_cumulative_and_vwap_consistent(self):
        """mock volume 逐 tick 递增 (当日累计口径), VWAP ≈ 日内均价而非现价。"""
        from app.data_providers.free_realtime.mock import MockProvider

        p = MockProvider({"base_prices": {"600000.SH": 10.0}, "seed": 7,
                          "interval_seconds": 3.0})
        vols = []
        for _ in range(5):
            df = p.get_realtime(["600000.SH"])
            row = df.to_dicts()[0]
            vols.append(row["volume"])
            # VWAP = amount/(volume*100) 应落在价格合理区间 (自洽)
            vwap = row["amount"] / (row["volume"] * 100.0)
            assert 10.0 * 0.9 <= vwap <= 10.0 * 1.1
        assert all(b > a for a, b in itertools.pairwise(vols)), "volume 应单调递增"

    def test_volume_resets_across_days(self):
        from datetime import date as _date

        from app.data_providers.free_realtime.mock import MockProvider

        p = MockProvider({"base_prices": {"600000.SH": 10.0}, "seed": 7,
                          "interval_seconds": 3.0})
        df1 = p.get_realtime(["600000.SH"])
        v1 = df1.to_dicts()[0]["volume"]
        # 强制换日: 篡改内部累计的 trade_date
        sym = "600000.SH"
        old = p._cum_volume[sym]
        p._cum_volume[sym] = (_date(2020, 1, 1), old[1], old[2])
        df2 = p.get_realtime(["600000.SH"])
        v2 = df2.to_dicts()[0]["volume"]
        assert v2 < v1, "跨日后累计量应重新从零开始"

    def test_amount_is_true_cumulative_turnover(self):
        """amount 必须 = Σ(price×Δ量×100), VWAP ≠ 现价 (VWAP 回归策略依赖)。"""
        from app.data_providers.free_realtime.mock import MockProvider

        p = MockProvider({"base_prices": {"600000.SH": 10.0}, "seed": 42,
                          "volatility_pct": 0.02, "interval_seconds": 3.0})
        # 跑出一段有涨有跌的价格路径后, VWAP 应介于价格路径 min/max 之间,
        # 且与最新价不同 (若 amount=现价×累计量, VWAP≡现价, 该断言失败)
        prices = []
        for _ in range(60):
            row = p.get_realtime(["600000.SH"]).to_dicts()[0]
            prices.append(row["last_price"])
            vwap = row["amount"] / (row["volume"] * 100.0)
            assert min(prices) * 0.99 <= vwap <= max(prices) * 1.01
        assert any(abs(vwap - pr) > 1e-6 for pr in prices[-10:]), \
            "VWAP 应为量加权均价而非恒等于现价"


# ── 跨方向最小间隔 + 日预算 ──────────────────────────────────


class TestSymbolIntervalAndBudget:
    def test_cross_side_interval_blocks_churn(self, fresh_module, monkeypatch):
        """buy 放行后 min_symbol_interval_sec 内的同标的 sell 被抑制。"""
        mod = fresh_module
        mod.save_config({"strategies": [mod.KIND_PRICE],
                         "cooldown_seconds": 0, "min_symbol_interval_sec": 300,
                         "max_daily_signals_per_symbol": 0, "signal_score_threshold": 0})
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        poller = mod.POLLER
        monkeypatch.setattr(poller._positions, "list_enabled_symbols", lambda: ["600519.SH"])
        monkeypatch.setattr(poller, "_count_signals", lambda n: None)
        monkeypatch.setattr(poller._pusher, "push", lambda sigs: None)

        def _row(price):
            import polars as pl

            from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA
            now = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
            return pl.DataFrame([{
                "symbol": "600519.SH", "name": "贵州茅台", "asset_type": "stock",
                "last_price": price, "open": 10.0, "prev_close": 10.0,
                "high": max(10.0, price), "low": min(10.0, price),
                "change_pct": (price - 10.0) / 10.0,
                "volume": 100000.0, "amount": 1.5e9,
                "bid1_price": price, "ask1_price": price,
                "bid1_volume": 100.0, "ask1_volume": 100.0,
                "source": "mock", "ts_ms": int(now.timestamp() * 1000),
                "trade_date": now.date(),
            }], schema=FREE_REALTIME_SCHEMA)

        # 第一轮: 大跌 → buy 放行 (验证信号库)
        poller.on_realtime_df(_row(9.5), source="mock")
        recent = poller.signal_store().list_recent(10)
        assert any(r.get("side") == "buy" for r in recent)
        n_before = len(recent)
        # 第二轮 (间隔内): 大涨 → sell 候选应被跨方向间隔挡掉
        poller.on_realtime_df(_row(10.5), source="mock")
        recent2 = poller.signal_store().list_recent(10)
        assert all(r.get("side") != "sell" for r in recent2)
        assert len(recent2) == n_before

    def test_daily_budget_caps_signal_count(self, fresh_module, monkeypatch):
        """max_daily_signals_per_symbol 到顶后同标的不再放行。"""
        mod = fresh_module
        mod.save_config({"cooldown_seconds": 0, "min_symbol_interval_sec": 0,
                         "max_daily_signals_per_symbol": 2, "signal_score_threshold": 0})
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        poller = mod.POLLER
        monkeypatch.setattr(poller._positions, "list_enabled_symbols", lambda: ["600519.SH"])
        monkeypatch.setattr(poller, "_count_signals", lambda n: None)
        monkeypatch.setattr(poller._pusher, "push", lambda sigs: None)

        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA
        for _ in range(5):
            now = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
            row = pl.DataFrame([{
                "symbol": "600519.SH", "name": "贵州茅台", "asset_type": "stock",
                "last_price": 9.5, "open": 10.0, "prev_close": 10.0,
                "high": 10.0, "low": 9.5, "change_pct": -0.05,
                "volume": 100000.0, "amount": 1.5e9,
                "bid1_price": 9.5, "ask1_price": 9.5,
                "bid1_volume": 100.0, "ask1_volume": 100.0,
                "source": "mock", "ts_ms": int(now.timestamp() * 1000),
                "trade_date": now.date(),
            }], schema=FREE_REALTIME_SCHEMA)
            poller.on_realtime_df(row, source="mock")
        # 边沿闸门: 条件持续成立时不重复 fire, 预算上限不会被突破
        fired = [r for r in poller.signal_store().list_recent(50) if r.get("side") == "buy"]
        assert len(fired) <= 2


# ── mock 虚拟时钟收盘钳制 ────────────────────────────────────


class TestMockSessionEnd:
    def test_generation_stops_at_close(self):
        """虚拟时钟越过 end_time (默认15:00) 后不再产生新数据。"""
        from zoneinfo import ZoneInfo

        from app.data_providers.free_realtime.mock import MockProvider

        p = MockProvider({"base_prices": {"600000.SH": 10.0}, "seed": 7,
                          "interval_seconds": 3600.0, "start_time": "09:15"})
        tz = ZoneInfo("Asia/Shanghai")
        non_empty = 0
        for _ in range(10):
            df = p.get_realtime(["600000.SH"])
            if not df.is_empty():
                non_empty += 1
        # 09:15 起步 1h/tick: 10:15/11:15/13:00(12:15 落午休被跳过)/14:00 共 4 根,
        # 15:00 触发收盘 (午休跳过: 11:30-13:00 不再以真实时间空转)
        assert non_empty == 4
        assert p._session_ended is True
        assert p.get_realtime(["600000.SH"]).is_empty()
        clock = p.mock_clock()
        assert clock is not None and clock.astimezone(tz).time() >= \
            datetime(2026, 1, 1, 15, 0).time()

    def test_lunch_break_skipped(self):
        """虚拟时钟落在 A股午休 11:30-13:00 时直接跳到 13:00。"""
        from zoneinfo import ZoneInfo

        from app.data_providers.free_realtime.mock import MockProvider

        p = MockProvider({"base_prices": {"600000.SH": 10.0}, "seed": 7,
                          "interval_seconds": 600.0, "start_time": "11:00"})
        tz = ZoneInfo("Asia/Shanghai")
        seen: list = []
        for _ in range(15):
            df = p.get_realtime(["600000.SH"])
            if not df.is_empty():
                seen.append(p.mock_clock().astimezone(tz).strftime("%H:%M"))
            if p._session_ended:
                break
        # 11:10/11:20/11:30→跳13:00/13:10/.../14:50/15:00 收盘
        assert seen[0] == "11:10"
        assert seen[2] == "13:00"          # 11:30 起不再有空转的午休 tick
        assert all(not ("11:40" <= t < "13:00") for t in seen)
        assert p._session_ended is True

    def test_hk_session_end_and_lunch(self):
        """全港股标的: 午休窗口为 12:00-13:00, 默认收盘 16:00。"""
        from zoneinfo import ZoneInfo

        from app.data_providers.free_realtime.mock import MockProvider

        p = MockProvider({"base_prices": {"00700.HK": 300.0}, "seed": 7,
                          "interval_seconds": 3300.0, "start_time": "09:30"})
        tz = ZoneInfo("Asia/Shanghai")
        assert p._session_end_time(["00700.HK"]) == datetime(2026, 1, 1, 16, 0).time()
        assert p._session_end_time(["600000.SH"]) == datetime(2026, 1, 1, 15, 0).time()
        # 混合标的最晚收盘 16:00 (A 股 15:00 后逐标的停更, 港股继续到 16:00)
        assert p._session_end_time(["600000.SH", "00700.HK"]) == \
            datetime(2026, 1, 1, 16, 0).time()
        seen: list = []
        for _ in range(12):
            df = p.get_realtime(["00700.HK"])
            if not df.is_empty():
                seen.append(p.mock_clock().astimezone(tz).strftime("%H:%M"))
            if p._session_ended:
                break
        # 10:00/10:55/11:50/12:25(在 12:00-13:00 午休窗口内)→跳 13:05/...
        assert "12:25" not in seen
        assert any(t.startswith("13:") for t in seen)

    def test_backfill_clamped_to_close(self):
        """backfill 的 to_dt 超过收盘时刻时被钳制, 最后一个 tick < 15:00。"""
        from zoneinfo import ZoneInfo

        from app.data_providers.free_realtime.mock import MockProvider

        p = MockProvider({"base_prices": {"600000.SH": 10.0}, "seed": 7,
                          "interval_seconds": 600.0, "start_time": "09:15"})
        tz = ZoneInfo("Asia/Shanghai")
        from_dt = datetime(2026, 12, 21, 9, 15, tzinfo=tz)
        df = p.backfill(["600000.SH"], from_dt=from_dt,
                        to_dt=from_dt.replace(hour=18, minute=0), interval_sec=600)
        assert not df.is_empty()
        last = datetime.fromtimestamp(df["ts_ms"].max() / 1000, tz=tz)
        assert last.time() < datetime(2026, 1, 1, 15, 0).time()


# ── vwap/rsi 档位升级重报 (分批 BS) ──────────────────────────


    def test_mixed_markets_follow_each_session(self):
        """混合标的逐票按市场时段: A 股午休/15:00 停更, 港股继续到 16:00。"""
        from zoneinfo import ZoneInfo

        from app.data_providers.free_realtime.mock import MockProvider

        p = MockProvider({
            "base_prices": {"600000.SH": 10.0, "00700.HK": 300.0},
            "seed": 7, "interval_seconds": 600.0, "start_time": "11:00",
        })
        tz = ZoneInfo("Asia/Shanghai")
        seen: dict[str, list[str]] = {}
        for _ in range(100):
            df = p.get_realtime(["600000.SH", "00700.HK"])
            if not df.is_empty():
                seen[p.mock_clock().astimezone(tz).strftime("%H:%M")] = \
                    df["symbol"].to_list()
            if p._session_ended:
                break
        assert seen["11:10"] == ["600000.SH", "00700.HK"]
        # 11:30-12:00 A 股午休, 港股仍交易: 只出港股; 12:00 后才整体跳午休
        assert seen["11:30"] == ["00700.HK"]
        assert seen["11:50"] == ["00700.HK"]
        assert "12:00" not in seen
        assert seen["13:00"] == ["600000.SH", "00700.HK"]
        # 15:00 A 股收盘后只出港股, 直到 16:00 收盘
        assert seen["15:00"] == ["00700.HK"]
        assert seen["15:50"] == ["00700.HK"]
        assert "16:00" not in seen
        assert p._session_ended is True
        assert p.get_realtime(["600000.SH", "00700.HK"]).is_empty()

    def test_backfill_mixed_markets_per_symbol_sessions(self):
        """混合 backfill: 最晚钳制 16:00, A 股最后 tick <15:00, 港股延续到 15 点后。"""
        from zoneinfo import ZoneInfo

        from app.data_providers.free_realtime.mock import MockProvider

        p = MockProvider({
            "base_prices": {"600000.SH": 10.0, "00700.HK": 300.0},
            "seed": 7, "interval_seconds": 600.0, "start_time": "09:15",
        })
        tz = ZoneInfo("Asia/Shanghai")
        from_dt = datetime(2026, 12, 21, 9, 15, tzinfo=tz)
        df = p.backfill(
            ["600000.SH", "00700.HK"], from_dt=from_dt,
            to_dt=from_dt.replace(hour=18, minute=0), interval_sec=600,
        )
        assert not df.is_empty()
        cn_ts = df.filter(df["symbol"] == "600000.SH")["ts_ms"].max()
        hk_ts = df.filter(df["symbol"] == "00700.HK")["ts_ms"].max()
        cn_last = datetime.fromtimestamp(cn_ts / 1000, tz=tz)
        hk_last = datetime.fromtimestamp(hk_ts / 1000, tz=tz)
        assert cn_last.time() < datetime(2026, 1, 1, 15, 0).time()
        assert datetime(2026, 1, 1, 15, 0).time() <= hk_last.time() < \
            datetime(2026, 1, 1, 16, 0).time()
        # A 股 11:30-12:00 午休时段: 该区间不应有 A 股行
        cn_lunch = [
            r for r in df.filter(df["symbol"] == "600000.SH").iter_rows(named=True)
            if "11:30" <= datetime.fromtimestamp(r["ts_ms"] / 1000, tz=tz)
            .strftime("%H:%M") < "13:00"
        ]
        assert cn_lunch == []


class TestSymbolSessionTime:
    def test_session_factor_uses_symbol_market(self):
        """时段权重按标的市场: 港股尾盘 15:30-16:00 才加权, A 股 15:00 后不再加权。"""
        from zoneinfo import ZoneInfo

        from app.custom import easyquotation_t_signal as mod

        tz = ZoneInfo("Asia/Shanghai")

        def ts(h: int, m: int) -> int:
            return int(datetime(2026, 12, 21, h, m, tzinfo=tz).timestamp() * 1000)

        assert mod.SignalEvaluator._session_factor(ts(14, 40), "600000.SH") == 1.1
        assert mod.SignalEvaluator._session_factor(ts(14, 40), "00700.HK") == 1.0
        assert mod.SignalEvaluator._session_factor(ts(15, 40), "00700.HK") == 1.1
        assert mod.SignalEvaluator._session_factor(ts(15, 40), "600000.SH") == 1.0

    def test_hk_accepts_unified_quote_keys(self):
        """港股评估兼容统一行情 schema 的 now/prev_close (mock 与调度器链路)。"""
        from app.custom import easyquotation_t_signal as mod

        ev = mod.SignalEvaluator()
        quotes = {"02513.HK": {"name": "智谱", "now": 417.96, "close": 400.0}}
        cfg = {**mod.DEFAULT_CONFIG, "strategies": [mod.KIND_PRICE]}
        sigs = ev.evaluate(quotes, cfg, now_ms=1)
        assert len(sigs) == 1
        assert sigs[0].kind == mod.KIND_PRICE
        assert sigs[0].symbol == "02513.HK"


    def test_us_premarket_ignores_stale_cumulative_vwap(self):
        """美股盘前/夜盘累计量额是上一交易日遗留值, 不能当当日 VWAP 判定方向。"""
        from app.custom import easyquotation_t_signal as mod

        cfg = {**mod.DEFAULT_CONFIG, "strategies": [mod.KIND_VWAP_REVERT]}
        quote = {
            "name": "英伟达",
            "now": 140.24,
            "close": 140.81,
            "volume": 2_005_055.56,
            "amount": 27_630_220_920.45,  # 遗留 VWAP≈137.8, 现价 +1.77%
        }
        # 美东 08:30 EST = 北京 21:30 → 盘前
        pre_ms = int(datetime(2026, 12, 24, 13, 30, tzinfo=timezone.utc).timestamp() * 1000)
        pre_sigs = mod.SignalEvaluator().evaluate({"NVDA.US": quote}, cfg, now_ms=pre_ms, context=False)
        assert not any(s.kind == mod.KIND_VWAP_REVERT for s in pre_sigs)

        # 常规时段 (美东 10:00 EST) 同一份累计量额属于当日数据, 仍正常产出 VWAP 回归
        reg_ms = int(datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc).timestamp() * 1000)
        reg_sigs = mod.SignalEvaluator().evaluate({"NVDA.US": quote}, cfg, now_ms=reg_ms, context=False)
        assert any(s.kind == mod.KIND_VWAP_REVERT and s.side == "sell" for s in reg_sigs)

    def test_hk_opt_in_grid_and_vwap_revert(self):
        """港股显式开启后应评估网格/VWAP 等共用策略, 仍跳过盘口与量比。"""
        from app.custom import easyquotation_t_signal as mod

        ev = mod.SignalEvaluator()
        now_ms = int(datetime(2026, 12, 21, 10, 5, 0).timestamp() * 1000)
        quotes = {"02513.HK": {
            "name": "智谱",
            "now": 500.0,
            "close": 520.0,
            "open": 520.0,
            "high": 521.0,
            "low": 499.0,
            "volume": 1000.0,
            "amount": 51_500_000.0,  # vwap=515, 现价偏离 -2.9%
            "bid1_volume": 900.0,
            "ask1_volume": 100.0,
        }}
        cfg = {**mod.DEFAULT_CONFIG, "strategies": [
            mod.KIND_GRID, mod.KIND_VWAP_REVERT, mod.KIND_VOLUME, mod.KIND_BIG_ORDER,
        ]}
        sigs = ev.evaluate(quotes, cfg, now_ms=now_ms, context=False)
        kinds = {s.kind for s in sigs if s.symbol == "02513.HK"}
        assert mod.KIND_GRID in kinds
        assert mod.KIND_VWAP_REVERT in kinds
        assert mod.KIND_VOLUME not in kinds
        assert mod.KIND_BIG_ORDER not in kinds


class TestMockNamesAndPushTitle:
    def test_mock_provider_set_names_fills_missing(self):
        """mock 行情的 name 可动态补齐中文名, 且不覆盖已有配置名。"""
        from app.data_providers.free_realtime.mock import MockProvider

        p = MockProvider({
            "base_prices": {"600000.SH": 10.0, "300308.SZ": 100.0},
            "names": {"600000.SH": "浦发银行"},
            "seed": 7, "interval_seconds": 60.0, "start_time": "09:15",
        })
        p.set_names({"600000.SH": "别覆盖", "300308.SZ": "中际旭创"})
        df = p.get_realtime(["600000.SH", "300308.SZ"])
        names = dict(zip(df["symbol"].to_list(), df["name"].to_list(), strict=True))
        assert names == {"600000.SH": "浦发银行", "300308.SZ": "中际旭创"}

    def test_feishu_title_includes_chinese_name(self, fresh_module, monkeypatch):
        """飞书 T 信号标题带中文名: 名称 (代码), 名称缺失时避免重复代码。"""
        import app.services.preferences as prefs
        import app.services.webhook_adapter as wa

        captured: list[str] = []
        monkeypatch.setattr(prefs, "get_feishu_webhook_url", lambda: "https://example.invalid")
        monkeypatch.setattr(prefs, "get_feishu_webhook_secret", lambda: "")
        monkeypatch.setattr(
            wa, "send_feishu_card",
            lambda url, title, subtitle, body, secret="": captured.append(title) or True,
        )
        mod = fresh_module
        pusher = mod.FeishuPusher()
        named = mod.TSignal(
            kind=mod.KIND_PRICE, symbol="300308.SZ", name="中际旭创", ts_ms=1000,
            price=452.3, prev_close=452.0, change_pct=0.07, detail="d",
            severity="high", source="mock", side="buy", score=62.0,
        )
        pusher._send_group("300308.SZ", [named])
        assert captured[-1] == "[MOCK] [T 信号] 买入 中际旭创 (300308.SZ) +0.07%"
        unnamed = mod.TSignal(
            kind=mod.KIND_PRICE, symbol="300308.SZ", name="300308.SZ", ts_ms=1000,
            price=452.3, prev_close=452.0, change_pct=0.07, detail="d",
            severity="high", source="mock", side="buy", score=62.0,
        )
        pusher._send_group("300308.SZ", [unnamed])
        assert captured[-1] == "[MOCK] [T 信号] 买入 300308.SZ +0.07%"
        sold = mod.TSignal(
            kind=mod.KIND_RSI_EXTREME, symbol="03308.HK", name="中际旭创", ts_ms=1000,
            price=436.6, prev_close=441.0, change_pct=-1.00, detail="d",
            severity="high", source="real", side="sell", score=77.0,
        )
        pusher._send_group("03308.HK", [sold])
        assert captured[-1] == "[T 信号] 卖出 中际旭创 (03308.HK) -1.00%"


class TestVwapEscalation:
    def test_deepening_dip_refires_per_level(self, fresh_module, monkeypatch):
        """持续深跌: 首次 fire → 同档静默 → 再深一档 escalate 重报。"""
        mod = fresh_module
        mod.save_config({"cooldown_seconds": 0, "min_symbol_interval_sec": 90,
                         "max_daily_signals_per_symbol": 0, "signal_score_threshold": 0,
                         "strategies": ["vwap_revert"]})
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        poller = mod.POLLER
        monkeypatch.setattr(poller._positions, "list_enabled_symbols", lambda: ["600519.SH"])
        monkeypatch.setattr(poller, "_count_signals", lambda n: None)
        monkeypatch.setattr(poller._pusher, "push", lambda sigs: None)

        def _row(price):
            import polars as pl

            from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA
            # 固定在 10:30 避开开盘 30 分钟静默窗口, 避免测试随本机时钟在 9:30-10:00 失败
            now = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
            return pl.DataFrame([{
                "symbol": "600519.SH", "name": "贵州茅台", "asset_type": "stock",
                "last_price": price, "open": 10.0, "prev_close": 10.0,
                "high": 10.0, "low": min(price, 9.7),
                "change_pct": (price - 10.0) / 10.0,
                "volume": 100000.0, "amount": 1.0e8,  # vwap = 10.0
                "bid1_price": price, "ask1_price": price,
                "bid1_volume": 100.0, "ask1_volume": 100.0,
                "source": "mock", "ts_ms": int(now.timestamp() * 1000),
                "trade_date": now.date(),
            }], schema=FREE_REALTIME_SCHEMA)

        poller.on_realtime_df(_row(9.82), source="mock")   # dev -1.8% → level 1 fire
        assert len(poller.signal_store().list_recent(10)) == 1
        poller.on_realtime_df(_row(9.83), source="mock")   # dev -1.7% → 同档静默
        assert len(poller.signal_store().list_recent(10)) == 1
        poller.on_realtime_df(_row(9.70), source="mock")   # dev -3.0% → level 2 escalate
        recent = poller.signal_store().list_recent(10)
        assert len(recent) == 2

    def test_adaptive_threshold_capped(self, fresh_module):
        """自适应阈值封顶 2.5× 基准: 极端深跌始终能出候选。"""
        mod = fresh_module
        store = mod.IntradayKlineStore(Path("/tmp/_unused_t_bars"))
        ev = mod.SignalEvaluator(bar_store=store)
        base_ts = int(datetime(2026, 12, 20, 10, 0, 0).timestamp() * 1000)
        # 30 根剧烈震荡的 bar → std 大, 自适应阈值会想突破 2.5× 封顶
        for i in range(30):
            p = 10.0 + (0.5 if i % 2 else -0.5)
            store.append("600519.SH", base_ts + i * 60_000, p, 5000.0, persist=False)
        quotes = {"600519.SH": {
            "name": "X", "now": 9.55, "close": 10.0,
            "volume": 20000.0, "amount": 20000.0 * 100 * 10.0,  # vwap=10.0, dev -4.5%
        }}
        cfg = {**mod.DEFAULT_CONFIG, "strategies": [mod.KIND_VWAP_REVERT]}
        sigs = ev.evaluate(dict(quotes), cfg, base_ts + 31 * 60_000, context=False)
        vwap = [s for s in sigs if s.kind == "vwap_revert" and s.side == "buy"]
        assert vwap, "极端深跌必须产生候选 (阈值封顶生效)"


# ── 真实分时回放 (mode="real") ───────────────────────────────


def _replay_day_fixture() -> dict:
    """两根 1 分钟 bar: 09:31 (571) 与 09:32 (572), 模拟上涨分钟。"""
    return {
        "date": "2026-12-18",
        "pre_close": 10.0,
        "bars": [
            {"m": 571, "o": 10.0, "c": 10.2, "h": 10.3, "l": 9.9, "v": 100.0, "amt": 100000.0},
            {"m": 572, "o": 10.2, "c": 10.4, "h": 10.5, "l": 10.1, "v": 150.0, "amt": 160000.0},
        ],
    }


def _replay_provider(fresh_module):
    from app.data_providers.free_realtime.mock import MockProvider

    p = MockProvider({
        "symbols": ["600000.SH"], "mode": "real", "replay_date": "2026-12-18",
        "start_time": "09:30", "interval_seconds": 30.0,
        "base_prices": {"600000.SH": 10.0}, "names": {"600000.SH": "浦发银行"},
    })
    p._replay_days[("600000.SH", "2026-12-18")] = _replay_day_fixture()
    return p


class TestRealReplay:
    def test_parse_tencent_mkline(self):
        from app.data_providers.free_realtime.replay import parse_tencent_mkline

        raw = [
            ["202612180931", "41.50", "41.80", "41.90", "41.30", "1200", {}, "0.14"],
            ["202612180932", "41.80", "41.60", "42.00", "41.55", "900", {}, "0.11"],
            ["202612171500", "41.00", "41.20", "41.30", "40.90", "800", {}, "0.10"],
        ]
        day = parse_tencent_mkline(raw, "2026-12-18", 1)
        assert len(day["bars"]) == 2
        assert day["bars"][0]["m"] == 571 and day["bars"][0]["c"] == 41.80
        assert day["bars"][0]["v"] == 1200.0
        assert day["bars"][0]["span"] == 1
        # prev_close = 前一交易日 (12-17) 末根收盘
        assert day["pre_close"] == 41.20
        # 腾讯无成交额 → 典型价×量近似
        assert day["bars"][0]["amt"] > 0

    def test_parse_sina_kline_volume_unit(self):
        from app.data_providers.free_realtime.replay import parse_sina_kline

        rows = [
            {"day": "2026-12-18 09:35:00", "open": "35.47", "high": "35.48",
             "low": "35.44", "close": "35.44", "volume": "119700",
             "amount": "4244162.99"},
            {"day": "2026-12-18 09:40:00", "open": "35.44", "high": "35.46",
             "low": "35.44", "close": "35.46", "volume": "112600",
             "amount": "3998000.00"},
            {"day": "2026-12-17 15:00:00", "open": "35.50", "high": "35.52",
             "low": "35.49", "close": "35.52", "volume": "90000",
             "amount": "3190000.00"},
        ]
        day = parse_sina_kline(rows, "2026-12-18", 5)
        assert len(day["bars"]) == 2
        # 新浪 volume 单位=股 → 手 (119700 股 = 1197 手)
        assert day["bars"][0]["v"] == 1197.0
        assert day["bars"][0]["m"] == 575  # 09:35
        assert day["bars"][0]["span"] == 5  # 5 分钟 bar
        assert day["pre_close"] == 35.52

    def test_replay_interpolation_and_cumulative(self, fresh_module):
        """分钟内 o→c 插值 + 量额分钟累计 + 日期重置到 replay_date。"""
        p = _replay_provider(fresh_module)
        # 09:30:00 起步 → 第一次 get_realtime 推进到 09:30:30
        # 09:30:30 落在首根 bar 覆盖窗口 [570,571) 内 f=0.5 → 价格插值中点
        df = p.get_realtime(["600000.SH"])
        r = df.to_dicts()[0]
        assert r["trade_date"].isoformat() == "2026-12-18"  # 日期重置到回放日
        assert 9.95 <= r["last_price"] <= 10.25  # o~c 插值区间
        assert r["volume"] == 0.0  # 首根 bar 未走完, 累计量仍为 0
        # 下一 tick 09:31:00 → f=1 → 首根 bar 收盘价, 累计量 100 手
        df2 = p.get_realtime(["600000.SH"])
        r2 = df2.to_dicts()[0]
        assert r2["last_price"] == 10.2
        assert r2["volume"] == 100.0 and r2["amount"] == 100000.0
        # 再推进 30s × 2 → 09:32:00 → 第二根 bar 收盘, 累计 250 手
        p.get_realtime(["600000.SH"])
        df3 = p.get_realtime(["600000.SH"])
        r3 = df3.to_dicts()[0]
        assert r3["last_price"] == 10.4
        assert r3["volume"] == 250.0 and r3["amount"] == 260000.0
        assert r3["high"] == 10.5 and r3["low"] == 9.9  # 日内高低累计

    def test_replay_clock_rebased_by_set_mock_clock(self, fresh_module):
        """set_mock_clock 用「今日」重置时, 日期统一回 replay_date。"""
        p = _replay_provider(fresh_module)
        today = datetime.now()
        p.set_mock_clock(today.replace(hour=9, minute=30, second=0))
        assert p.mock_clock().date().isoformat() == "2026-12-18"

    def test_replay_fallback_to_random(self, fresh_module):
        """标的拉不到真实数据时逐标的回退随机游走 (不产生空帧)。"""
        p = _replay_provider(fresh_module)
        p._replay_days.clear()  # 无数据且禁用网络: monkeypatch fetch 返回 None
        import app.data_providers.free_realtime.mock as mp

        orig = mp.MockProvider._load_replay_day
        mp.MockProvider._load_replay_day = lambda self, sym: None
        try:
            df = p.get_realtime(["600000.SH"])
            assert not df.is_empty()
            assert df.to_dicts()[0]["symbol"] == "600000.SH"
        finally:
            mp.MockProvider._load_replay_day = orig

    def test_session_end_still_applies(self, fresh_module):
        """回放模式同样受 15:00 收盘钳制。"""
        p = _replay_provider(fresh_module)
        p.set_mock_clock(datetime(2026, 12, 18, 14, 59, 50))
        p.get_realtime(["600000.SH"])  # 15:00:20 → 越界 → 收盘
        assert p._session_ended is True
        assert p.get_realtime(["600000.SH"]).is_empty()


# ── 新增策略: 网格/布林/开盘区间/日内高低点/量价背离 + 分钟 bar 迁移 ──


def _cfg(mod, *kinds: str) -> dict:
    return {**mod.DEFAULT_CONFIG, "strategies": list(kinds)}


def _seed_closes(store, symbol, start: datetime, closes, vol_steps=None):
    """每分钟一根单 tick bar (o=h=l=c=close); vol_steps 为每分钟累计量增量。"""
    cum = 0.0
    for i, c in enumerate(closes):
        ts = int((start + timedelta(minutes=i)).timestamp() * 1000)
        if vol_steps is not None:
            cum += float(vol_steps[i])
            store.append(symbol, ts, float(c), cum)
        else:
            store.append(symbol, ts, float(c))


class TestOpeningMomentumGuard:
    SYMBOL = "02513.HK"

    @staticmethod
    def _ms(hour: int, minute: int, second: int = 0) -> int:
        return int(datetime(2026, 12, 21, hour, minute, second).timestamp() * 1000)

    def _guard(
        self, mod, prices: list[float], side: str,
        now_ms: int, kind: str | None = None, ev=None, symbol: str | None = None,
    ) -> list:
        symbol = symbol or self.SYMBOL
        ev = ev or mod.SignalEvaluator()
        ev._price_history[symbol] = deque(prices, maxlen=ev.RANGE_LOOKBACK)
        sig = _sig(
            mod, kind=kind or mod.KIND_GRID, side=side,
            ts_ms=now_ms, price=prices[-1],
        )
        out = [sig]
        ev._apply_opening_momentum_guard(symbol, now_ms, out)
        return out

    def test_premarket_no_signal_and_no_intraday_bar(
        self, fresh_module, monkeypatch
    ):
        """9:15-9:30 竞价时段不评估信号, 也不攒分钟 bar (避免首根占位价触发开盘卖)。"""
        mod = fresh_module
        mod.save_config({
            "strategies": [mod.KIND_PRICE, mod.KIND_GRID],
            "price_change_pct_threshold": 2.0,
            "min_symbol_interval_sec": 0,
            "max_daily_signals_per_symbol": 0,
            "cooldown_seconds": 0,
            "signal_score_threshold": 0,
        })
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        poller = mod.POLLER
        monkeypatch.setattr(poller._positions, "list_enabled_symbols", lambda: [self.SYMBOL])
        monkeypatch.setattr(poller, "_count_signals", lambda n: None)
        monkeypatch.setattr(poller._pusher, "push", lambda sigs: None)

        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA
        now = datetime(2026, 12, 21, 9, 15, 0)
        row = {
            "symbol": self.SYMBOL, "name": "智谱", "asset_type": "stock",
            "last_price": 524.0, "open": 524.0, "prev_close": 510.0,
            "high": 524.0, "low": 524.0, "change_pct": 0.0275,
            "volume": 0.0, "amount": 0.0,
            "bid1_price": 523.99, "ask1_price": 524.01,
            "bid1_volume": 100.0, "ask1_volume": 100.0,
            "source": "mock", "ts_ms": int(now.timestamp() * 1000),
            "trade_date": now.date(),
        }
        poller.on_realtime_df(
            pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA), source="mock"
        )
        assert poller.intraday().list_today(self.SYMBOL) == []
        assert poller.signal_store().list_recent(10) == []

    def test_rising_trend_suppresses_sell_until_pullback(self, fresh_module):
        """单边拉升途中逆势卖被抑制; 自高点回撤确认拐头后才放行。"""
        mod = fresh_module
        now = self._ms(9, 35)
        ev = mod.SignalEvaluator()
        rising = [524.0, 532.0, 544.0, 553.0, 559.0]
        assert self._guard(mod, rising, "sell", now, ev=ev) == []
        # 拉升途中给卖出候选也不应放行
        assert self._guard(mod, rising[:-1], "sell", now, ev=ev) == []
        # 自高点回撤 ≥ 0.3% → 确认拐头, 允许卖出
        pulled = [*rising, 557.2]
        kept = self._guard(mod, pulled, "sell", now, ev=ev)
        assert [s.side for s in kept] == ["sell"]
        # 同方向确认后不再因短线噪声反复过滤
        assert len(self._guard(mod, [*pulled, 557.6], "sell", now, ev=ev)) == 1

    def test_falling_trend_does_not_confirm_sell(self, fresh_module):
        """开盘一路下跌时不能把'继续下跌'当成拐头, 仍抑制逆势卖。"""
        mod = fresh_module
        now = self._ms(9, 35)
        assert self._guard(mod, [559.0, 554.0, 548.0, 542.0], "sell", now) == []

    def test_rising_trend_does_not_confirm_buy(self, fresh_module):
        """开盘拉升时不能把'继续上涨'当成买点确认, 仍抑制追高式买入。"""
        mod = fresh_module
        now = self._ms(9, 35)
        assert self._guard(mod, [524.0, 530.0, 540.0, 550.0], "buy", now) == []

    def test_fall_then_bounce_allows_buy(self, fresh_module):
        """先下跌再有 ≥ 0.3% 反弹才确认买点。"""
        mod = fresh_module
        now = self._ms(9, 35)
        ev = mod.SignalEvaluator()
        assert self._guard(mod, [559.0, 554.0, 548.0, 542.0], "buy", now, ev=ev) == []
        kept = self._guard(mod, [559.0, 554.0, 548.0, 542.0, 544.0], "buy", now, ev=ev)
        assert [s.side for s in kept] == ["buy"]

    def test_non_mean_revert_and_after_1000_unaffected(self, fresh_module):
        """涨跌幅等非均值回归类开盘不受限; 10:00 后停用开盘确认。"""
        mod = fresh_module
        t_open = self._ms(9, 35)
        # 涨跌幅类 (非均值回归) 在开盘拉升途中仍保留
        kept = self._guard(
            mod, [524.0, 530.0, 540.0], "sell", t_open, kind=mod.KIND_PRICE
        )
        assert len(kept) == 1
        # 10:00 后网格卖出直接放行 (即便无短线回撤)
        t_1000 = self._ms(10, 0)
        assert len(self._guard(mod, [524.0, 530.0, 540.0], "sell", t_1000)) == 1

    def test_opening_grid_resumes_after_1000(self, fresh_module):
        """10:00 后不再受开盘确认约束 (旧静默窗口已移除)。"""
        mod = fresh_module
        ev = mod.SignalEvaluator()
        quote = {"02513.HK": {"name": "智谱", "now": 524.0, "close": 510.0}}
        cfg_grid = _cfg(mod, mod.KIND_GRID)
        t_open = self._ms(9, 35)
        opening = ev.evaluate(dict(quote), cfg_grid, now_ms=t_open, context=False)
        assert not [s for s in opening if s.kind == mod.KIND_GRID]
        t_1000 = self._ms(10, 0)
        resumed = ev.evaluate(dict(quote), cfg_grid, now_ms=t_1000, context=False)
        assert any(s.kind == mod.KIND_GRID and s.side == "sell" for s in resumed)


class TestExtraStrategies:
    def test_new_kinds_have_labels_severity_and_default_selection(self, fresh_module):
        mod = fresh_module
        new_kinds = (
            mod.KIND_GRID, mod.KIND_BOLL_REVERT, mod.KIND_ORB,
            mod.KIND_DAY_EXTREME, mod.KIND_VOL_DIVERGENCE,
        )
        for kind in new_kinds:
            assert kind in mod.STRATEGY_KINDS
            assert kind in mod.KIND_LABELS
            assert kind in mod.KIND_SEVERITY
        assert mod.DEFAULT_CONFIG["strategies"] == ["vwap_z", "vwap_pullback"]
        cfg = mod.save_config({"strategies": list(mod.STRATEGY_KINDS)})
        assert len(cfg["strategies"]) == len(mod.STRATEGY_KINDS)

    def test_grid_levels_and_direction(self, fresh_module):
        mod = fresh_module
        ev = mod.SignalEvaluator()
        cfg = _cfg(mod, mod.KIND_GRID)
        buy = ev.evaluate({"600519.SH": {"name": "X", "now": 9.92, "close": 10.0}}, cfg, now_ms=1)
        g = [s for s in buy if s.kind == mod.KIND_GRID]
        assert len(g) == 1 and g[0].side == "buy"
        assert g[0].score == pytest.approx(60.0)
        assert g[0].gate_level == 1
        sell = ev.evaluate({"600519.SH": {"name": "X", "now": 10.24, "close": 10.0}}, cfg, now_ms=2)
        g = [s for s in sell if s.kind == mod.KIND_GRID]
        assert len(g) == 1 and g[0].side == "sell"
        assert g[0].gate_level == 3
        assert g[0].score == pytest.approx(100.0)  # 3 档 → 封顶
        calm = ev.evaluate({"600519.SH": {"name": "X", "now": 10.05, "close": 10.0}}, cfg, now_ms=3)
        assert not [s for s in calm if s.kind == mod.KIND_GRID]

    def test_grid_step_widens_with_volatility(self, fresh_module):
        mod = fresh_module
        store = mod.IntradayKlineStore()
        ev = mod.SignalEvaluator(bar_store=store)
        base = datetime(2026, 12, 21, 10, 0, 0)
        for i in range(10):
            ts = int((base + timedelta(minutes=i)).timestamp() * 1000)
            store.append("600519.SH", ts, 11.0)
            store.append("600519.SH", ts + 20_000, 9.0)   # 振幅 ~22% → 档距封顶 2.0%
        cfg = _cfg(mod, mod.KIND_GRID)
        sigs = ev.evaluate(
            {"600519.SH": {"name": "X", "now": 9.85, "close": 10.0}}, cfg, now_ms=1, context=False,
        )
        # 偏离 -1.5% 超过基准 0.8% 但未达自适应档距 2.0% → 不触发
        assert not [s for s in sigs if s.kind == mod.KIND_GRID]

    def test_boll_revert_upper_lower_and_neutral(self, fresh_module):
        mod = fresh_module
        store = mod.IntradayKlineStore()
        ev = mod.SignalEvaluator(bar_store=store)
        base = datetime(2026, 12, 21, 10, 0, 0)
        _seed_closes(store, "600519.SH", base, [9.9 if i % 2 == 0 else 10.1 for i in range(20)])
        cfg = _cfg(mod, mod.KIND_BOLL_REVERT)
        up = ev.evaluate({"600519.SH": {"name": "X", "now": 10.25, "close": 10.0}}, cfg, now_ms=1, context=False)
        b = [s for s in up if s.kind == mod.KIND_BOLL_REVERT]
        assert len(b) == 1 and b[0].side == "sell"
        assert b[0].score == pytest.approx(75.0)   # z = 2.5 → 2.5 / 2 * 60
        assert b[0].gate_level == 1
        dn = ev.evaluate({"600519.SH": {"name": "X", "now": 9.75, "close": 10.0}}, cfg, now_ms=2, context=False)
        b = [s for s in dn if s.kind == mod.KIND_BOLL_REVERT]
        assert len(b) == 1 and b[0].side == "buy"
        mid = ev.evaluate({"600519.SH": {"name": "X", "now": 10.15, "close": 10.0}}, cfg, now_ms=3, context=False)
        assert not [s for s in mid if s.kind == mod.KIND_BOLL_REVERT]

    def test_opening_range_breakout_and_breakdown(self, fresh_module):
        mod = fresh_module
        store = mod.IntradayKlineStore()
        ev = mod.SignalEvaluator(bar_store=store)
        base = datetime(2026, 12, 21, 9, 31, 0)
        for i in range(15):
            ts = int((base + timedelta(minutes=i)).timestamp() * 1000)
            store.append("600519.SH", ts, 10.2)
            store.append("600519.SH", ts + 20_000, 9.8)   # 开盘区间 9.8-10.2
        cfg = _cfg(mod, mod.KIND_ORB)
        early = ev.evaluate(
            {"600519.SH": {"name": "X", "now": 10.3, "close": 10.0}}, cfg,
            now_ms=int(datetime(2026, 12, 21, 9, 50).timestamp() * 1000), context=False,
        )
        assert not [s for s in early if s.kind == mod.KIND_ORB]   # 10:00 前不评估

        ts1005 = int(datetime(2026, 12, 21, 10, 5).timestamp() * 1000)
        up = ev.evaluate({"600519.SH": {"name": "X", "now": 10.3, "close": 10.0}}, cfg, now_ms=ts1005, context=False)
        o = [s for s in up if s.kind == mod.KIND_ORB]
        assert len(o) == 1 and o[0].side == "buy"
        assert "开盘 30 分钟" in o[0].detail
        assert o[0].score == pytest.approx(100.0)
        # 仅超出 +0.05% 未达缓冲区 0.1% → 不触发
        touch = ev.evaluate({"600519.SH": {"name": "X", "now": 10.205, "close": 10.0}}, cfg, now_ms=ts1005, context=False)
        assert not [s for s in touch if s.kind == mod.KIND_ORB]
        down = ev.evaluate(
            {"600519.SH": {"name": "X", "now": 9.69, "close": 10.0}}, cfg, now_ms=ts1005, context=False,
        )
        o = [s for s in down if s.kind == mod.KIND_ORB]
        assert len(o) == 1 and o[0].side == "sell"
        assert "跌破" in o[0].detail

    def test_day_extreme_zones(self, fresh_module):
        mod = fresh_module
        ev = mod.SignalEvaluator()
        cfg = _cfg(mod, mod.KIND_DAY_EXTREME)
        low = ev.evaluate(
            {"600519.SH": {"name": "X", "now": 9.55, "close": 10.0, "high": 10.5, "low": 9.5}},
            cfg, now_ms=1, context=False,
        )
        d = [s for s in low if s.kind == mod.KIND_DAY_EXTREME]
        assert len(d) == 1 and d[0].side == "buy"
        assert d[0].score == pytest.approx(70.0)
        high = ev.evaluate(
            {"600519.SH": {"name": "X", "now": 10.45, "close": 10.0, "high": 10.5, "low": 9.5}},
            cfg, now_ms=2, context=False,
        )
        d = [s for s in high if s.kind == mod.KIND_DAY_EXTREME]
        assert len(d) == 1 and d[0].side == "sell"
        mid = ev.evaluate(
            {"600519.SH": {"name": "X", "now": 10.0, "close": 10.0, "high": 10.5, "low": 9.5}},
            cfg, now_ms=3, context=False,
        )
        assert not [s for s in mid if s.kind == mod.KIND_DAY_EXTREME]
        flat = ev.evaluate(
            {"600519.SH": {"name": "X", "now": 10.01, "close": 10.0, "high": 10.02, "low": 10.0}},
            cfg, now_ms=4, context=False,
        )
        assert not [s for s in flat if s.kind == mod.KIND_DAY_EXTREME]   # 窄幅横盘不提示

    def test_volume_divergence_top_bottom_and_no_shrink(self, fresh_module):
        mod = fresh_module
        cfg = _cfg(mod, mod.KIND_VOL_DIVERGENCE)
        base = datetime(2026, 12, 21, 10, 0, 0)
        eval_ts = int(datetime(2026, 12, 21, 10, 13).timestamp() * 1000)
        closes = [10.0 + 0.01 * i for i in range(13)]   # 10.00 .. 10.12
        vols = [1000.0] * 11 + [300.0, 300.0]           # bar v: 前 10 根 1000, 末 3 根 300

        store = mod.IntradayKlineStore()
        ev = mod.SignalEvaluator(bar_store=store)
        _seed_closes(store, "600519.SH", base, closes, vol_steps=vols)
        bars = store.list_today("600519.SH")
        assert len(bars) == 13
        assert [b["v"] for b in bars[-3:]] == [300.0, 300.0, 300.0]
        assert all(b["v"] == 1000.0 for b in bars[:10])
        sigs = ev.evaluate({"600519.SH": {"name": "X", "now": 10.2, "close": 10.0}}, cfg, now_ms=eval_ts, context=False)
        d = [s for s in sigs if s.kind == mod.KIND_VOL_DIVERGENCE]
        assert len(d) == 1 and d[0].side == "sell"
        assert "顶背离" in d[0].detail
        assert d[0].score == pytest.approx(60.0 + (0.7 - 0.3) / 0.7 * 40.0)

        store2 = mod.IntradayKlineStore()
        ev2 = mod.SignalEvaluator(bar_store=store2)
        _seed_closes(store2, "600519.SH", base, [10.12 - 0.01 * i for i in range(13)], vol_steps=vols)
        sigs2 = ev2.evaluate({"600519.SH": {"name": "X", "now": 9.8, "close": 10.0}}, cfg, now_ms=eval_ts, context=False)
        d2 = [s for s in sigs2 if s.kind == mod.KIND_VOL_DIVERGENCE]
        assert len(d2) == 1 and d2[0].side == "buy"
        assert "底背离" in d2[0].detail

        store3 = mod.IntradayKlineStore()
        ev3 = mod.SignalEvaluator(bar_store=store3)
        _seed_closes(store3, "600519.SH", base, closes, vol_steps=[1000.0] * 13)
        sigs3 = ev3.evaluate({"600519.SH": {"name": "X", "now": 10.2, "close": 10.0}}, cfg, now_ms=eval_ts, context=False)
        assert not [s for s in sigs3 if s.kind == mod.KIND_VOL_DIVERGENCE]

    def test_rsi_prefers_minute_bars(self, fresh_module):
        mod = fresh_module
        store = mod.IntradayKlineStore()
        ev = mod.SignalEvaluator(bar_store=store)
        base = datetime(2026, 12, 21, 10, 0, 0)
        _seed_closes(store, "600519.SH", base, [10.0 - 0.01 * i for i in range(15)])
        cfg = _cfg(mod, mod.KIND_RSI_EXTREME)
        sigs = ev.evaluate({"600519.SH": {"name": "X", "now": 9.86, "close": 10.0}}, cfg, now_ms=1, context=False)
        r = [s for s in sigs if s.kind == mod.KIND_RSI_EXTREME]
        assert len(r) == 1 and r[0].side == "buy"
        assert "1分钟bar" in r[0].detail

    def test_rsi_falls_back_to_poll_rounds_without_bars(self, fresh_module):
        mod = fresh_module
        ev = mod.SignalEvaluator()
        cfg = _cfg(mod, mod.KIND_RSI_EXTREME)
        last = []
        for i in range(ev.RSI_PERIOD + 1):
            last = ev.evaluate(
                {"600519.SH": {"name": "X", "now": 10.0 - 0.01 * i, "close": 10.0}},
                cfg, now_ms=1, context=False,
            )
        r = [s for s in last if s.kind == mod.KIND_RSI_EXTREME]
        assert len(r) == 1 and r[0].side == "buy"
        assert "轮次报价" in r[0].detail

    def test_range_break_prefers_minute_bars(self, fresh_module):
        mod = fresh_module
        store = mod.IntradayKlineStore()
        ev = mod.SignalEvaluator(bar_store=store)
        base = datetime(2026, 12, 21, 10, 0, 0)
        _seed_closes(store, "600519.SH", base, [10.0 if i % 2 == 0 else 10.02 for i in range(31)])
        cfg = _cfg(mod, mod.KIND_RANGE_BREAK)
        sigs = ev.evaluate({"600519.SH": {"name": "X", "now": 10.12, "close": 10.0}}, cfg, now_ms=1, context=False)
        rb = [s for s in sigs if s.kind == mod.KIND_RANGE_BREAK]
        assert len(rb) == 1 and rb[0].side == "buy"
        assert "近 30 分钟" in rb[0].detail

    def test_regime_and_flow_context_apply_to_grid(self, fresh_module):
        mod = fresh_module
        store = mod.IntradayKlineStore()
        ev = mod.SignalEvaluator(bar_store=store)
        base = datetime(2026, 12, 21, 10, 0, 0)
        cum = 0.0
        for i in range(20):
            ts = int((base + timedelta(minutes=i)).timestamp() * 1000)
            p = 10.0 + 0.01 * i
            cum += 1000.0
            store.append("600519.SH", ts, p, cum)
            cum += 1000.0
            store.append("600519.SH", ts + 30_000, p + 0.005, cum)
        cfg = _cfg(mod, mod.KIND_GRID)
        now_ms = int((base + timedelta(minutes=21)).timestamp() * 1000)
        quote = {"600519.SH": {"name": "X", "now": 10.08, "close": 10.0}}
        without_ctx = ev.evaluate(dict(quote), cfg, now_ms=now_ms, context=False)
        with_ctx = ev.evaluate(dict(quote), cfg, now_ms=now_ms, context=True)
        g_without = [s for s in without_ctx if s.kind == mod.KIND_GRID]
        g_with = [s for s in with_ctx if s.kind == mod.KIND_GRID]
        # trend_up 日逆势卖出网格直接过滤 (不再只靠 0.5 降权, 避免一路卖飞)
        assert not g_without and not g_with


class TestStrategyOptimizations:
    """2026-12-21 信号策略优化: 网格趋势过滤/VWAP中轴、止跌确认、反向滞回、高分推送。"""

    def test_grid_uses_vwap_center_when_available(self, fresh_module):
        mod = fresh_module
        ev = mod.SignalEvaluator()
        cfg = _cfg(mod, mod.KIND_GRID)
        # 昨收 10.0 偏离仅 +0.5% (<0.8% 档距); 当日均价 9.9 偏离 +1.5% → 触发 sell grid
        quote = {
            "name": "X", "now": 10.05, "close": 10.0,
            "volume": 1000.0, "amount": 990_000.0,  # vwap = 9.9
        }
        sigs = ev.evaluate({"600519.SH": quote}, cfg, now_ms=1, context=False)
        g = [s for s in sigs if s.kind == mod.KIND_GRID]
        assert len(g) == 1 and g[0].side == "sell"
        assert "当日均价" in g[0].detail

    def test_post_open_falling_buy_requires_bounce(self, fresh_module):
        """10:00 后下跌途中 (创新低) 的均值回归买入被止跌确认过滤, 反弹后才放行。"""
        mod = fresh_module
        store = mod.IntradayKlineStore()
        ev = mod.SignalEvaluator(bar_store=store)
        base = datetime(2026, 12, 18, 10, 30)
        for i in range(4):
            ts = int((base + timedelta(minutes=i)).timestamp() * 1000)
            store.append("600519.SH", ts, 10.0 - 0.05 * i, 1000.0 * (i + 1), persist=False)
        cfg = _cfg(mod, mod.KIND_VWAP_REVERT)
        # vwap=10.4, now 9.85 = 近 5 分钟新低 → 接飞刀买入被拦
        q_low = {
            "name": "X", "now": 9.85, "close": 10.0,
            "volume": 10000.0, "amount": 10.4 * 10000.0 * 100.0,
        }
        t_low = int(datetime(2026, 12, 18, 10, 34).timestamp() * 1000)
        sigs = ev.evaluate({"600519.SH": dict(q_low)}, cfg, now_ms=t_low, context=False)
        assert not [s for s in sigs if s.kind == mod.KIND_VWAP_REVERT and s.side == "buy"]
        # 自低点反弹 0.5% → 止跌确认通过, 买入放行
        q_bounce = {**q_low, "now": 9.90}
        t_bounce = int(datetime(2026, 12, 18, 10, 35).timestamp() * 1000)
        sigs2 = ev.evaluate({"600519.SH": q_bounce}, cfg, now_ms=t_bounce, context=False)
        assert [s for s in sigs2 if s.kind == mod.KIND_VWAP_REVERT and s.side == "buy"]

    def test_reverse_side_hysteresis(self, fresh_module):
        """反向翻转需价格顺新方向走出自适应波段 (无 bar 时回退 0.5%) 或分数高出 15 分。"""
        mod = fresh_module
        poller = mod.TSignalPoller()
        cfg = {
            **mod.DEFAULT_CONFIG,
            "cooldown_seconds": 0,
            "min_symbol_interval_sec": 0,
            "max_daily_signals_per_symbol": 0,
            "signal_score_threshold": 60,
            "symbol_overrides": {},
        }
        t0 = int(datetime(2026, 12, 21, 10, 0).timestamp() * 1000)
        buy = _sig(mod, kind="price_change", side="buy", score=70, price=10.0, ts_ms=t0)
        assert len(poller._score_and_gate([buy], cfg, now_ms=t0)) == 1
        # 买入后仅涨 0.3% (未达回退波段 0.5%) → 反向 sell 滞回拦截
        sell_small = _sig(mod, kind="grid", side="sell", score=70, price=10.03, ts_ms=t0 + 300_000)
        assert poller._score_and_gate([sell_small], cfg, now_ms=t0 + 300_000) == []
        # 涨 0.6% → 允许翻空
        sell_big = _sig(mod, kind="grid", side="sell", score=70, price=10.06, ts_ms=t0 + 360_000)
        assert len(poller._score_and_gate([sell_big], cfg, now_ms=t0 + 360_000)) == 1
        # 价格仅回落 0.1%, 但分数 90 ≥ 70+15 → 允许翻多
        buy_strong = _sig(
            mod, kind="rsi_extreme", side="buy", score=90, price=10.05, ts_ms=t0 + 420_000,
        )
        assert len(poller._score_and_gate([buy_strong], cfg, now_ms=t0 + 420_000)) == 1

    def test_reverse_side_hysteresis_adapts_for_low_vol_etf(self, fresh_module):
        """低波 ETF 反向翻转随 ATR 放宽到 0.3% 下限, 不被固定 1.5% 锁死。"""
        mod = fresh_module
        poller = mod.TSignalPoller()
        cfg = {
            **mod.DEFAULT_CONFIG,
            "cooldown_seconds": 0,
            "min_symbol_interval_sec": 0,
            "max_daily_signals_per_symbol": 0,
            "signal_score_threshold": 60,
            "symbol_overrides": {},
        }
        base = datetime(2026, 12, 21, 10, 0)
        for i in range(20):
            ts = int((base + timedelta(minutes=i)).timestamp() * 1000)
            p = 3.75 + (0.0005 if i % 2 == 0 else -0.0005)
            cum = 1000.0 * (i + 1)
            poller._intraday.append("513310.SH", ts, p, cum)
            poller._intraday.append("513310.SH", ts + 30_000, p, cum + 100.0)
        t0 = int((base + timedelta(minutes=21)).timestamp() * 1000)
        sell = _sig(
            mod, kind="boll_revert", side="sell", score=70, symbol="513310.SH",
            price=3.75, ts_ms=t0,
        )
        assert len(poller._score_and_gate([sell], cfg, now_ms=t0)) == 1
        # 回落 0.2% (< 0.3% 下限) 仍拦截
        buy_small = _sig(
            mod, kind="volume_divergence", side="buy", score=70, symbol="513310.SH",
            price=3.7425, ts_ms=t0 + 300_000,
        )
        assert poller._score_and_gate([buy_small], cfg, now_ms=t0 + 300_000) == []
        # 回落 0.4% (≥ 自适应 0.3%) → 放行
        buy_ok = _sig(
            mod, kind="volume_divergence", side="buy", score=70, symbol="513310.SH",
            price=3.735, ts_ms=t0 + 360_000,
        )
        assert len(poller._score_and_gate([buy_ok], cfg, now_ms=t0 + 360_000)) == 1

    def test_same_side_requires_swing_excursion(self, fresh_module):
        """同向重复提示需价格顺方向再走出一个波段, 价格没动不重复 BS。"""
        mod = fresh_module
        poller = mod.TSignalPoller()
        cfg = {
            **mod.DEFAULT_CONFIG,
            "cooldown_seconds": 0,
            "min_symbol_interval_sec": 0,
            "max_daily_signals_per_symbol": 0,
            "signal_score_threshold": 60,
            "symbol_overrides": {},
        }
        t0 = int(datetime(2026, 12, 21, 10, 0).timestamp() * 1000)
        buy = _sig(mod, kind="price_change", side="buy", score=70, price=10.0, ts_ms=t0)
        assert len(poller._score_and_gate([buy], cfg, now_ms=t0)) == 1
        # 同向买入但价格几乎没跌 (仅 -0.2%) → 拦截
        flat = _sig(mod, kind="grid", side="buy", score=70, price=9.98, ts_ms=t0 + 300_000)
        assert poller._score_and_gate([flat], cfg, now_ms=t0 + 300_000) == []
        # 继续下跌 1% 走出波段 → 放行
        deep = _sig(mod, kind="grid", side="buy", score=70, price=9.9, ts_ms=t0 + 360_000)
        assert len(poller._score_and_gate([deep], cfg, now_ms=t0 + 360_000)) == 1

    def test_trend_day_softens_counter_trend_mean_revert(self, fresh_module):
        """趋势日对逆势均值回归只降权不硬删, 高分机会仍可做T。"""
        mod = fresh_module
        base = datetime(2026, 12, 21, 10, 0, 0)
        now_ms = int((base + timedelta(minutes=21)).timestamp() * 1000)

        up_store = mod.IntradayKlineStore()
        up_ev = mod.SignalEvaluator(bar_store=up_store)
        down_store = mod.IntradayKlineStore()
        down_ev = mod.SignalEvaluator(bar_store=down_store)
        for i in range(20):
            ts = int((base + timedelta(minutes=i)).timestamp() * 1000)
            up_p = 10.0 + 0.01 * i
            up_store.append("600519.SH", ts, up_p, 1000.0 * (i + 1))
            up_store.append("600519.SH", ts + 30_000, up_p + 0.005, 1000.0 * (i + 1) + 500)
            dn_p = 10.0 - 0.01 * i
            down_store.append("600519.SH", ts, dn_p, 1000.0 * (i + 1))
            down_store.append("600519.SH", ts + 30_000, dn_p - 0.005, 1000.0 * (i + 1) + 500)
        vwap_cfg = _cfg(mod, mod.KIND_VWAP_REVERT)
        up_q = {"600519.SH": {
            "name": "X", "now": 10.36, "close": 10.0,
            "volume": 10000.0, "amount": 10.19 * 10000.0 * 100.0,
        }}
        assert up_ev._regime("600519.SH") == "trend_up"
        up_sigs = up_ev.evaluate(up_q, vwap_cfg, now_ms=now_ms, context=False)
        up_sell = [s for s in up_sigs if s.kind == mod.KIND_VWAP_REVERT and s.side == "sell"]
        assert up_sell  # 不再硬过滤: 仍保留候选, 只是降权到阈值线下
        assert 0 < up_sell[0].score < 60
        # 高分逆势候选降权后仍在 60 分阈值之上
        hot_sell = _sig(mod, kind=mod.KIND_VWAP_REVERT, side="sell", score=100, ts_ms=now_ms)
        keep_buy = _sig(mod, kind=mod.KIND_VWAP_REVERT, side="buy", score=100, ts_ms=now_ms)
        up_ev._apply_regime_guard("600519.SH", now_ms, [hot_sell, keep_buy])
        assert hot_sell.score == pytest.approx(100 * mod.INTRADAY_COUNTER_PENALTY)
        assert hot_sell.score >= 60
        assert keep_buy.score == pytest.approx(100.0)

        assert down_ev._regime("600519.SH") == "trend_down"
        hot_buy = _sig(mod, kind=mod.KIND_VWAP_REVERT, side="buy", score=100, ts_ms=now_ms)
        down_ev._apply_regime_guard("600519.SH", now_ms, [hot_buy])
        assert hot_buy.score == pytest.approx(100 * mod.INTRADAY_COUNTER_PENALTY)
        assert hot_buy.score >= 60  # 高分逆势低吸降权后仍可做T

    def test_virtual_time_rewind_does_not_block_interval(self, fresh_module):
        """回放切到更早交易日时, 上一轮未来时间戳不能把新一轮信号全部挡在间隔外。"""
        mod = fresh_module
        poller = mod.TSignalPoller()
        cfg = {
            **mod.DEFAULT_CONFIG,
            "cooldown_seconds": 0,
            "min_symbol_interval_sec": 180,
            "max_daily_signals_per_symbol": 0,
            "signal_score_threshold": 60,
            "symbol_overrides": {},
        }
        t_later = int(datetime(2026, 12, 21, 15, 0).timestamp() * 1000)
        t_earlier = int(datetime(2026, 12, 18, 10, 0).timestamp() * 1000)
        first = _sig(mod, kind="price_change", side="sell", score=80, ts_ms=t_later)
        assert len(poller._score_and_gate([first], cfg, now_ms=t_later)) == 1
        rewind = _sig(mod, kind="price_change", side="buy", score=80, ts_ms=t_earlier)
        assert len(poller._score_and_gate([rewind], cfg, now_ms=t_earlier)) == 1

    def test_mock_clock_rewind_resets_runtime_state(self, fresh_module, monkeypatch):
        """mock 虚拟时钟回退 (切换回放日/重新回放) 自动复位闸门与间隔状态。"""
        import polars as pl

        from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA

        mod = fresh_module
        monkeypatch.setattr(mod.fr_config, "get_module_enabled", lambda m: m == "position_t")
        poller = mod.TSignalPoller()
        monkeypatch.setattr(poller._positions, "list_enabled_symbols", lambda: ["02513.HK"])
        future = int(datetime(2026, 12, 21, 15, 0).timestamp() * 1000)
        earlier = int(datetime(2026, 12, 18, 10, 0).timestamp() * 1000)
        poller._mock.last_mock_now_ms = future
        poller._mock.last_symbol_fire["02513.HK"] = future / 1000.0
        poller._mock.gate.feed(("02513.HK", "grid", "sell"), True, level=3,
                               now=future / 1000.0, day="2026-12-21")
        row = {
            "symbol": "02513.HK", "name": "智谱", "asset_type": "stock",
            "last_price": 10.0, "open": 10.0, "prev_close": 10.0,
            "high": 10.0, "low": 10.0, "change_pct": 0.0,
            "volume": 1000.0, "amount": 10000.0,
            "bid1_price": 10.0, "ask1_price": 10.01,
            "bid1_volume": 100.0, "ask1_volume": 100.0,
            "source": "mock", "ts_ms": earlier, "trade_date": datetime(2026, 12, 18).date(),
        }
        poller.on_realtime_df(pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA), source="mock")
        assert poller._mock.last_mock_now_ms == earlier
        assert poller._mock.last_symbol_fire == {}
        assert poller._mock.gate.snapshot()["active"] == {}

    def test_pushworthy_only_high_score_or_resonance(self, fresh_module):
        mod = fresh_module
        poller = mod.TSignalPoller()
        assert not poller._pushworthy(_sig(mod, score=70.0))
        assert poller._pushworthy(_sig(mod, score=75.0))
        resonance = mod.TSignal(
            kind="grid", symbol="600519.SH", name="X", ts_ms=1, price=10.0,
            prev_close=10.0, change_pct=1.0, detail="d", severity="medium",
            side="buy", score=65.0, kinds=["grid", "vwap_revert"],
        )
        assert poller._pushworthy(resonance)


# ── 单标的配置覆盖: 全局 + 每标的覆盖, 单标的优先 ────────────


class TestSymbolOverrides:
    def test_save_load_normalize_and_merge(self, fresh_module):
        mod = fresh_module
        cfg = mod.save_config({
            "symbol_overrides": {
                " 588330.sh ": {
                    "price_change_pct_threshold": 1.5,
                    "strategies": ["grid"],
                    "interval_sec": 99,   # 全局运行级字段, 不允许覆盖 → 丢弃
                },
            },
        })
        assert cfg["symbol_overrides"] == {
            "588330.SH": {"price_change_pct_threshold": 1.5, "strategies": ["grid"]},
        }
        assert mod.load_config()["symbol_overrides"]["588330.SH"]["price_change_pct_threshold"] == 1.5

        # 局部更新全局字段不抹掉已有单票覆盖
        mod.save_config({"cooldown_seconds": 30})
        cfg = mod.load_config()
        assert cfg["cooldown_seconds"] == 30
        assert cfg["symbol_overrides"]["588330.SH"]["strategies"] == ["grid"]

    def test_override_validation(self, fresh_module):
        mod = fresh_module
        with pytest.raises(ValueError, match="symbol_overrides"):
            mod.save_config({"symbol_overrides": {"588330.SH": "bad"}})
        with pytest.raises(ValueError, match="symbol_overrides"):
            mod.save_config({"symbol_overrides": {"not-a-symbol": {"cooldown_seconds": 1}}})
        with pytest.raises(ValueError, match=r"symbol_overrides\[588330\.SH\]\.price_change_pct_threshold"):
            mod.save_config({"symbol_overrides": {"588330.SH": {"price_change_pct_threshold": 0}}})
        with pytest.raises(ValueError, match=r"symbol_overrides\[588330\.SH\]\.strategies"):
            mod.save_config({"symbol_overrides": {"588330.SH": {"strategies": ["nope"]}}})
        with pytest.raises(ValueError, match=r"symbol_overrides\[588330\.SH\]\.cooldown_seconds"):
            mod.save_config({"symbol_overrides": {"588330.SH": {"cooldown_seconds": 9999}}})
        with pytest.raises(ValueError, match=r"symbol_overrides\[588330\.SH\]\.auto_push_to_feishu"):
            mod.save_config({"symbol_overrides": {"588330.SH": {"auto_push_to_feishu": "no"}}})

    def test_evaluator_threshold_override_priority(self, fresh_module):
        mod = fresh_module
        ev = mod.SignalEvaluator()
        cfg = {
            **mod.DEFAULT_CONFIG,
            "strategies": [mod.KIND_PRICE],
            "price_change_pct_threshold": 3.0,
            "symbol_overrides": {"588330.SH": {"price_change_pct_threshold": 1.0}},
        }
        quotes = {
            "588330.SH": {"name": "ETF", "now": 10.15, "close": 10.0},   # +1.5%
            "600519.SH": {"name": "STK", "now": 10.15, "close": 10.0},   # +1.5%
        }
        sigs = ev.evaluate(quotes, cfg, now_ms=1, context=False)
        price_syms = [s.symbol for s in sigs if s.kind == mod.KIND_PRICE]
        assert price_syms == ["588330.SH"]

    def test_evaluator_strategies_override_priority_and_empty_disables(self, fresh_module):
        mod = fresh_module
        ev = mod.SignalEvaluator()
        cfg = {
            **mod.DEFAULT_CONFIG,
            "strategies": [mod.KIND_PRICE],
            "price_change_pct_threshold": 3.0,
            "symbol_overrides": {"588330.SH": {"strategies": [mod.KIND_GRID]}},
        }
        quotes = {
            "588330.SH": {"name": "ETF", "now": 10.4, "close": 10.0},    # +4%
            "600519.SH": {"name": "STK", "now": 10.4, "close": 10.0},    # +4%
        }
        sigs = ev.evaluate(quotes, cfg, now_ms=1, context=False)
        etf_kinds = {s.kind for s in sigs if s.symbol == "588330.SH"}
        assert mod.KIND_GRID in etf_kinds
        assert mod.KIND_PRICE not in etf_kinds           # 单票策略覆盖掉全局策略
        assert [s.symbol for s in sigs if s.kind == mod.KIND_PRICE] == ["600519.SH"]

        # 单票 strategies=[] 表示该标的全部策略关闭 (不回退全量)
        cfg2 = {
            **mod.DEFAULT_CONFIG,
            "strategies": [mod.KIND_PRICE],
            "price_change_pct_threshold": 3.0,
            "symbol_overrides": {"588330.SH": {"strategies": []}},
        }
        sigs2 = ev.evaluate({"588330.SH": quotes["588330.SH"]}, cfg2, now_ms=2, context=False)
        assert not [s for s in sigs2 if s.symbol == "588330.SH"]

    def test_gate_threshold_and_interval_override_priority(self, fresh_module):
        mod = fresh_module
        poller = mod.TSignalPoller()
        cfg = {
            **mod.DEFAULT_CONFIG,
            "strategies": [mod.KIND_PRICE],
            "cooldown_seconds": 0,
            "signal_score_threshold": 60,
            "min_symbol_interval_sec": 300,
            "max_daily_signals_per_symbol": 0,
            "symbol_overrides": {
                "588330.SH": {"signal_score_threshold": 50, "min_symbol_interval_sec": 0},
            },
        }
        # 全局: 600519 首报通过, 跨方向翻转被 300s 间隔挡住
        out = poller._score_and_gate(
            [_sig(mod, kind=mod.KIND_PRICE, side="buy", score=70, symbol="600519.SH", change_pct=3.5)], cfg,
        )
        assert [s.symbol for s in out] == ["600519.SH"]
        blocked = poller._score_and_gate(
            [_sig(mod, kind=mod.KIND_PRICE, side="sell", score=70, symbol="600519.SH", change_pct=-3.5)], cfg,
        )
        assert blocked == []

        # 单票: 55 分低于全局 60 但高于单票 50 → 放行; 间隔覆盖为 0 → 翻转不被挡
        out = poller._score_and_gate(
            [_sig(mod, kind=mod.KIND_PRICE, side="buy", score=55, symbol="588330.SH", change_pct=3.5)], cfg,
        )
        assert [s.symbol for s in out] == ["588330.SH"]
        out = poller._score_and_gate(
            [_sig(mod, kind=mod.KIND_PRICE, side="sell", score=55, symbol="588330.SH", change_pct=-3.5)], cfg,
        )
        assert [s.symbol for s in out] == ["588330.SH"]
        # 45 分低于单票阈值 50 → 拦下 (此时新 key 未在 active 中)
        low = poller._score_and_gate(
            [_sig(mod, kind=mod.KIND_RSI_EXTREME, side="buy", score=45, symbol="588330.SH", change_pct=0)], cfg,
        )
        assert low == []

        # 单票预算覆盖为 1: 当日仅放行 1 条; 全局不限的 600519 不受影响
        cfg_budget = {
            **cfg,
            "min_symbol_interval_sec": 0,
            "symbol_overrides": {
                "588330.SH": {
                    "signal_score_threshold": 0,
                    "min_symbol_interval_sec": 0,
                    "max_daily_signals_per_symbol": 1,
                },
            },
        }
        # 闸门/冷却状态现已持久化(重启恢复): 这里模拟「全新状态」先清掉状态文件
        (mod.settings.data_dir / "user_data" / "t_signal_runtime_state.json").unlink(
            missing_ok=True
        )
        p2 = mod.TSignalPoller()
        assert len(p2._score_and_gate(
            [_sig(mod, kind=mod.KIND_PRICE, side="buy", score=60, symbol="588330.SH", change_pct=3.5)], cfg_budget,
        )) == 1
        assert p2._score_and_gate(
            [_sig(mod, kind=mod.KIND_PRICE, side="sell", score=60, symbol="588330.SH", change_pct=-3.5)], cfg_budget,
        ) == []
        assert len(p2._score_and_gate(
            [_sig(mod, kind=mod.KIND_PRICE, side="buy", score=60, symbol="600519.SH", change_pct=3.5)], cfg_budget,
        )) == 1
        assert len(p2._score_and_gate(
            [_sig(mod, kind=mod.KIND_PRICE, side="sell", score=60, symbol="600519.SH", change_pct=-3.5)], cfg_budget,
        )) == 1

    def test_auto_push_override_saved_and_validated(self, fresh_module):
        mod = fresh_module
        cfg = mod.save_config({
            "auto_push_to_feishu": True,
            "symbol_overrides": {
                "588330.SH": {"auto_push_to_feishu": False},
                "600519.SH": {"auto_push_to_feishu": True},
            },
        })
        assert cfg["symbol_overrides"]["588330.SH"]["auto_push_to_feishu"] is False
        loaded = mod.load_config()
        assert loaded["symbol_overrides"]["600519.SH"]["auto_push_to_feishu"] is True
        assert mod.resolve_symbol_config(loaded, "588330.SH")["auto_push_to_feishu"] is False
        assert mod.resolve_symbol_config(loaded, "600519.SH")["auto_push_to_feishu"] is True
        # 未覆盖标的跟随全局
        assert mod.resolve_symbol_config(loaded, "000001.SZ")["auto_push_to_feishu"] is True

    def test_select_push_signals_respects_per_symbol_toggle(self, fresh_module):
        mod = fresh_module
        poller = mod.TSignalPoller()
        cfg = {
            **mod.DEFAULT_CONFIG,
            "auto_push_to_feishu": True,
            "symbol_overrides": {
                "588330.SH": {"auto_push_to_feishu": False},
                "02513.HK": {"auto_push_to_feishu": True},
            },
        }
        accepted = [
            _sig(mod, symbol="588330.SH", score=90.0, source="real"),
            _sig(mod, symbol="600519.SH", score=90.0, source="real"),
        ]
        pushed = poller._select_push_signals(accepted, cfg)
        assert [s.symbol for s in pushed] == ["600519.SH"]

        # 全局关闭 + 单票开启: 只有显式开启的标的推送 (单票覆盖全局)
        cfg_off = {**cfg, "auto_push_to_feishu": False}
        accepted2 = [
            _sig(mod, symbol="02513.HK", score=90.0, source="real"),
            _sig(mod, symbol="600519.SH", score=90.0, source="real"),
        ]
        pushed2 = poller._select_push_signals(accepted2, cfg_off)
        assert [s.symbol for s in pushed2] == ["02513.HK"]

        # 低分信号即使允许推送也不推送
        low = [_sig(mod, symbol="600519.SH", score=10.0, source="real")]
        assert poller._select_push_signals(low, cfg) == []

    def test_auto_push_override_endpoint_roundtrip(self, fresh_module):
        mod = fresh_module
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(mod.router)
        client = TestClient(app)

        mod.POLLER.positions().add("588330.SH")
        url = "/api/custom/t-signal/positions/588330.SH/config"
        r = client.put(url, json={"auto_push_to_feishu": False})
        assert r.status_code == 200
        assert r.json()["symbol_overrides"]["588330.SH"]["auto_push_to_feishu"] is False

        # 非 bool → 400, 原覆盖保持不变
        r = client.put(url, json={"auto_push_to_feishu": "off"})
        assert r.status_code == 400
        assert mod.load_config()["symbol_overrides"]["588330.SH"]["auto_push_to_feishu"] is False

        # 传 {} 清除覆盖 → 跟随全局
        r = client.put(url, json={})
        assert r.status_code == 200
        assert "588330.SH" not in r.json()["symbol_overrides"]

    def test_position_config_endpoint(self, fresh_module):
        mod = fresh_module
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(mod.router)
        client = TestClient(app)

        url = "/api/custom/t-signal/positions/588330.SH/config"
        # 标的不在持仓列表 → 404
        assert client.put(url, json={"price_change_pct_threshold": 1.5}).status_code == 404

        mod.POLLER.positions().add("588330.SH")
        r = client.put(url, json={"price_change_pct_threshold": 1.5, "strategies": ["grid"]})
        assert r.status_code == 200
        body = r.json()
        assert body["symbol_overrides"]["588330.SH"] == {
            "price_change_pct_threshold": 1.5, "strategies": ["grid"],
        }

        # 非法值 → 400, 原覆盖保持不变
        r = client.put(url, json={"price_change_pct_threshold": -1})
        assert r.status_code == 400
        assert mod.load_config()["symbol_overrides"]["588330.SH"]["price_change_pct_threshold"] == 1.5

        # 全局 PUT 局部更新不抹掉单票覆盖
        r = client.put("/api/custom/t-signal/config", json={"cooldown_seconds": 30})
        assert r.status_code == 200
        cfg = r.json()
        assert cfg["cooldown_seconds"] == 30
        assert cfg["symbol_overrides"]["588330.SH"]["strategies"] == ["grid"]

        # 传 {} 清除覆盖 → 跟随全局
        r = client.put(url, json={})
        assert r.status_code == 200
        assert "588330.SH" not in r.json()["symbol_overrides"]

    def test_reset_config_endpoint_restores_defaults(self, fresh_module):
        mod = fresh_module
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(mod.router)
        client = TestClient(app)

        mod.save_config({
            "cooldown_seconds": 15,
            "min_symbol_interval_sec": 0,
            "max_daily_signals_per_symbol": 99,
            "strategies": ["price_change"],
            "symbol_overrides": {"588330.SH": {"price_change_pct_threshold": 1.5}},
        })
        r = client.post("/api/custom/t-signal/config/reset")
        assert r.status_code == 200
        cfg = r.json()
        assert cfg == mod.DEFAULT_CONFIG
        assert cfg["symbol_overrides"] == {}
        assert mod.load_config() == mod.DEFAULT_CONFIG
        # 内存中的默认值未被污染
        assert mod.DEFAULT_CONFIG["symbol_overrides"] == {}
        assert mod.DEFAULT_CONFIG["strategies"] == ["vwap_z", "vwap_pullback"]
        assert cfg["min_symbol_interval_sec"] == 300
        assert cfg["max_daily_signals_per_symbol"] == -1
        assert cfg["auto_push_to_feishu"] is False


# ── 日线定调: 行情性质与盘中方向偏置 ──────────────────────────


def _daily_df(closes, end_date, later=None):
    import polars as pl

    dates = [end_date - timedelta(days=len(closes) - 1 - i) for i in range(len(closes))]
    rows = [{"date": d, "close": float(c)} for d, c in zip(dates, closes, strict=True)]
    if later:
        rows.extend({"date": d, "close": float(c)} for d, c in later)
    df = pl.DataFrame(rows)
    df = df.with_columns(pl.col("date").cast(pl.Date))
    return df


class _FakeDailyRepo:
    def __init__(self, daily_df=None, raw_df=None, raise_error=False):
        self.daily_df = daily_df
        self.raw_df = raw_df
        self.raise_error = raise_error
        self.calls: list[tuple[str, str]] = []

    def get_daily(self, symbol, start, end, columns=None):
        self.calls.append(("enriched", symbol))
        if self.raise_error:
            raise RuntimeError("boom")
        import polars as pl
        return self.daily_df if self.daily_df is not None else pl.DataFrame()

    def get_daily_raw(self, symbol, start, end, columns=None):
        self.calls.append(("raw", symbol))
        if self.raise_error:
            raise RuntimeError("boom")
        import polars as pl
        return self.raw_df if self.raw_df is not None else pl.DataFrame()


class _FakeEtfRepo(_FakeDailyRepo):
    def __init__(self, etf_df=None, raw_df=None):
        super().__init__(raw_df=raw_df)
        self.etf_df = etf_df

    def resolve_asset_type(self, symbol):
        return "etf"

    def get_etf_daily(self, symbol, start, end, columns=None):
        self.calls.append(("etf", symbol))
        import polars as pl
        return self.etf_df if self.etf_df is not None else pl.DataFrame()

    def get_daily_raw(self, symbol, start, end, columns=None, asset_type="stock"):
        self.calls.append((f"raw:{asset_type}", symbol))
        import polars as pl
        return self.raw_df if self.raw_df is not None else pl.DataFrame()


class TestDailyRegime:
    def test_classify_trend_up_down_range_strength(self, fresh_module):
        mod = fresh_module
        from datetime import date

        end = date(2026, 12, 17)
        strong_up = mod._classify_daily_regime(
            "600519.SH", "2026-12-18", [100.0] * 15 + [110.0] * 5, end
        )
        assert strong_up["regime"] == "trend_up"
        assert strong_up["strength"] == "strong"
        assert strong_up["preferred_side"] == "buy"
        assert "日线单边上涨" in strong_up["summary"]

        normal_up = mod._classify_daily_regime(
            "600519.SH", "2026-12-18", [100.0] * 15 + [102.0] * 5, end
        )
        assert normal_up["regime"] == "trend_up"
        assert normal_up["strength"] == "normal"

        strong_down = mod._classify_daily_regime(
            "600519.SH", "2026-12-18", [100.0] * 15 + [90.0] * 5, end
        )
        assert strong_down["regime"] == "trend_down"
        assert strong_down["strength"] == "strong"
        assert strong_down["preferred_side"] == "sell"
        assert "日线单边下跌" in strong_down["summary"]

        normal_down = mod._classify_daily_regime(
            "600519.SH", "2026-12-18", [100.0] * 15 + [98.0] * 5, end
        )
        assert normal_down["regime"] == "trend_down"
        assert normal_down["strength"] == "normal"

        range_info = mod._classify_daily_regime(
            "600519.SH", "2026-12-18", [100.0] * 20, end
        )
        assert range_info["regime"] == "range"
        assert range_info["strength"] == ""
        assert range_info["preferred_side"] == ""

        short_info = mod._classify_daily_regime(
            "600519.SH", "2026-12-18", [100.0] * 19, end
        )
        assert short_info["regime"] == "unknown"

    def test_threshold_adapts_to_20d_volatility(self, fresh_module):
        mod = fresh_module
        from datetime import date

        end = date(2026, 12, 17)
        # 低波动小幅抬升: 0.9% 偏离高于自适应阈值 0.75% → 判上涨
        low_vol = mod._classify_daily_regime(
            "600519.SH", "2026-12-18", [100.0] * 15 + [101.2] * 5, end
        )
        assert low_vol["regime"] == "trend_up"
        assert low_vol["strength"] == "normal"
        assert low_vol["trend_threshold_pct"] == pytest.approx(0.75)
        assert low_vol["vol20_pct"] < 0.5

        # 高波动股 2.1% 偏离: 旧固定 1% 会误判单边, 自适应阈值 >3% → 仍为震荡
        high_vol_closes = [
            100.0 if i % 2 == 0 else 104.5 for i in range(15)
        ] + [103.0, 104.0, 105.0, 106.0, 107.0]
        high_vol = mod._classify_daily_regime(
            "300308.SZ", "2026-12-18", high_vol_closes, end
        )
        assert high_vol["regime"] == "range"
        assert high_vol["spread_pct"] == pytest.approx(2.12, abs=0.02)
        assert high_vol["trend_threshold_pct"] > 2.5
        assert high_vol["strong_threshold_pct"] > high_vol["trend_threshold_pct"]

    def test_momentum5_and_position60_refine_action_hint(self, fresh_module):
        mod = fresh_module
        from datetime import date

        end = date(2026, 12, 17)
        # 60 日窗口内低位拉起后加速: 强上涨 + 60 日高位
        closes_high = [100.0] * 40 + [102.0] * 15 + [120.0] * 5
        high = mod._classify_daily_regime("600519.SH", "2026-12-18", closes_high, end)
        assert high["regime"] == "trend_up" and high["strength"] == "strong"
        assert high["momentum5_pct"] == pytest.approx(17.65, abs=0.02)
        assert high["position60_pct"] == pytest.approx(100.0)
        assert "60日位置偏高" in high["action"]
        assert "已累积较大涨幅" in high["action"]
        assert "避免追涨" in high["summary"]

        # 20 日仍是强上涨, 但 5 日动能明显转弱 → 提示等回踩企稳
        closes_weak = [80.0] * 14 + [200.0, 180.0, 170.0, 160.0, 150.0, 140.0]
        weak = mod._classify_daily_regime("600519.SH", "2026-12-18", closes_weak, end)
        assert weak["regime"] == "trend_up"
        assert weak["momentum5_pct"] < -10
        assert "5日动能转弱" in weak["action"]

        # 60 日低位下跌: 仍提示别急于抄底; 短线反弹时提示优先反弹减仓
        closes_low = [100.0 - 0.4 * i for i in range(60)]
        low = mod._classify_daily_regime("600519.SH", "2026-12-18", closes_low, end)
        assert low["regime"] == "trend_down"
        assert low["position60_pct"] == pytest.approx(0.0)
        assert "60日位置虽偏低" in low["action"]
        assert "下跌趋势未改" in low["action"]
        assert "一次性重仓抄底" in low["action"]

        closes_bounce = [100.0] * 54 + [80.0, 82.0, 84.0, 86.0, 88.0, 90.0]
        bounce = mod._classify_daily_regime(
            "600519.SH", "2026-12-18", closes_bounce, end
        )
        assert bounce["regime"] == "trend_down"
        assert bounce["momentum5_pct"] > 10
        assert "5日出现反弹动能" in bounce["action"]

    def test_as_of_filters_future_bars(self, fresh_module):
        """回放 12-18 时严格只用 < 12-18 日线, 当日及之后大阳线不能影响定调。"""
        mod = fresh_module
        from datetime import date

        df = _daily_df(
            [100.0] * 15 + [90.0] * 5,
            date(2026, 12, 17),
            later=[(date(2026, 12, 18), 500.0), (date(2026, 12, 21), 999.0)],
        )
        repo = _FakeDailyRepo(daily_df=df)
        info = mod.daily_regime_for_symbol("600519.SH", date(2026, 12, 18), repo)
        assert info["regime"] == "trend_down"
        assert info["last_date"] == "2026-12-17"
        # 同标的下一交易日会纳入 12-18 的大阳线, 定调切换
        info_next = mod.daily_regime_for_symbol("600519.SH", date(2026, 12, 21), repo)
        assert info_next["last_date"] == "2026-12-18"

    def test_hk_uses_raw_and_cn_prefers_enriched(self, fresh_module):
        mod = fresh_module
        from datetime import date

        end = date(2026, 12, 17)
        up_df = _daily_df([100.0] * 15 + [110.0] * 5, end)
        repo = _FakeDailyRepo(daily_df=up_df, raw_df=up_df)
        mod.daily_regime_for_symbol("600519.SH", date(2026, 12, 18), repo)
        assert ("enriched", "600519.SH") in repo.calls

        repo.calls.clear()
        mod.daily_regime_for_symbol("02513.HK", date(2026, 12, 18), repo)
        assert ("raw", "02513.HK") in repo.calls
        assert ("enriched", "02513.HK") not in repo.calls

    def test_insufficient_stale_and_error_return_unknown(self, fresh_module):
        mod = fresh_module
        from datetime import date

        repo_short = _FakeDailyRepo(
            daily_df=_daily_df([100.0] * 12, date(2026, 12, 17))
        )
        assert mod.daily_regime_for_symbol(
            "600519.SH", date(2026, 12, 18), repo_short
        )["regime"] == "unknown"

        stale_repo = _FakeDailyRepo(
            daily_df=_daily_df([100.0] * 20, date(2026, 11, 20))
        )
        assert mod.daily_regime_for_symbol(
            "600519.SH", date(2026, 12, 18), stale_repo
        )["regime"] == "unknown"

        err_repo = _FakeDailyRepo(raise_error=True)
        info = mod.daily_regime_for_symbol(
            "600519.SH", date(2026, 12, 18), err_repo
        )
        assert info["regime"] == "unknown"
        assert "日线数据不足" in info["label"]

    def test_evaluator_bias_normal_and_strong_without_context(self, fresh_module):
        mod = fresh_module
        from datetime import date

        ts = int(datetime(2026, 12, 18, 10, 30).timestamp() * 1000)

        # 普通日线下跌: 逆势 buy 轻降权 (×0.85), sell 不变, 写入提示文案
        normal_down = _FakeDailyRepo(
            daily_df=_daily_df([100.0] * 15 + [98.0] * 5, date(2026, 12, 17))
        )
        ev = mod.SignalEvaluator(daily_repo=normal_down)
        buy = _sig(mod, kind=mod.KIND_PRICE, side="buy", score=80)
        sell = _sig(mod, kind=mod.KIND_PRICE, side="sell", score=80)
        out = [buy, sell]
        ev._apply_daily_regime_bias("600519.SH", ts, out)
        assert len(out) == 2
        assert buy.score == pytest.approx(80 * mod.DAILY_COUNTER_PENALTY)
        assert sell.score == pytest.approx(80.0)
        assert buy.daily_regime == "trend_down"
        assert "日线单边下跌" in buy.daily_hint

        # 强日线下跌: 逆势 buy 更深降权 (×0.7) 但不硬删, 高分仍可做T
        strong_down = _FakeDailyRepo(
            daily_df=_daily_df([100.0] * 15 + [90.0] * 5, date(2026, 12, 17))
        )
        ev2 = mod.SignalEvaluator(daily_repo=strong_down)
        out2 = [
            _sig(mod, kind=mod.KIND_PRICE, side="buy", score=100),
            _sig(mod, kind=mod.KIND_PRICE, side="sell", score=100),
        ]
        ev2._apply_daily_regime_bias("600519.SH", ts, out2)
        assert [s.side for s in out2] == ["buy", "sell"]
        buy2, sell2 = out2
        assert buy2.score == pytest.approx(100 * mod.DAILY_STRONG_COUNTER_PENALTY)
        assert buy2.score >= 60
        assert sell2.score == pytest.approx(100.0)

        # 强日线上涨: 逆势 sell 降权但保留, 高分仍可在趋势中做T高抛
        strong_up = _FakeDailyRepo(
            daily_df=_daily_df([100.0] * 15 + [110.0] * 5, date(2026, 12, 17))
        )
        ev3 = mod.SignalEvaluator(daily_repo=strong_up)
        out3 = [
            _sig(mod, kind=mod.KIND_PRICE, side="buy", score=100),
            _sig(mod, kind=mod.KIND_PRICE, side="sell", score=100),
        ]
        ev3._apply_daily_regime_bias("600519.SH", ts, out3)
        assert [s.side for s in out3] == ["buy", "sell"]
        buy3, sell3 = out3
        assert buy3.score == pytest.approx(100.0)
        assert sell3.score == pytest.approx(100 * mod.DAILY_STRONG_COUNTER_PENALTY)
        assert sell3.score >= 60
        assert buy3.daily_regime == "trend_up"

        # 震荡: 不改分, 仍带日线提示
        range_repo = _FakeDailyRepo(
            daily_df=_daily_df([100.0] * 20, date(2026, 12, 17))
        )
        ev4 = mod.SignalEvaluator(daily_repo=range_repo)
        r_buy = _sig(mod, kind=mod.KIND_PRICE, side="buy", score=80)
        out4 = [r_buy]
        ev4._apply_daily_regime_bias("600519.SH", ts, out4)
        assert out4 == [r_buy]
        assert r_buy.score == pytest.approx(80.0)
        assert r_buy.daily_regime == "range"
        assert "区间震荡" in r_buy.daily_hint

    def test_evaluate_applies_daily_bias_even_context_false(self, fresh_module):
        mod = fresh_module
        from datetime import date

        strong_down = _FakeDailyRepo(
            daily_df=_daily_df([100.0] * 15 + [90.0] * 5, date(2026, 12, 17))
        )
        ev = mod.SignalEvaluator(daily_repo=strong_down)
        cfg = _cfg(mod, mod.KIND_PRICE)
        now_ms = int(datetime(2026, 12, 18, 10, 30).timestamp() * 1000)
        # 上涨 +3.5% → price_change 反向 side=sell, 强日线下跌允许 sell
        sigs = ev.evaluate(
            {"600519.SH": {"name": "X", "now": 10.35, "close": 10.0}},
            cfg, now_ms=now_ms, context=False,
        )
        assert sigs and sigs[0].side == "sell"
        assert sigs[0].daily_regime == "trend_down"
        assert sigs[0].daily_hint

        # 下跌 -3.5% → price_change side=buy 降权到阈值线下, 但不再硬删除
        sigs2 = ev.evaluate(
            {"600519.SH": {"name": "X", "now": 9.65, "close": 10.0}},
            cfg, now_ms=now_ms + 60_000, context=False,
        )
        buys2 = [s for s in sigs2 if s.kind == mod.KIND_PRICE and s.side == "buy"]
        assert buys2 and buys2[0].score < 60

    def test_evaluate_isolates_daily_bias_per_symbol(self, fresh_module, monkeypatch):
        """多标的同轮评估: 后评估标的的守卫/日线定调不得污染前一个标的。"""
        mod = fresh_module
        regimes = {
            "600519.SH": {
                "regime": "trend_down",
                "summary": "日线单边下跌",
                "strength": "normal",
            },
            "00700.HK": {
                "regime": "trend_up",
                "summary": "日线单边上涨",
                "strength": "normal",
            },
        }
        monkeypatch.setattr(
            mod, "daily_regime_for_symbol",
            lambda symbol, asof, repo=None, now_ts=None: dict(regimes[symbol]),
        )
        ev = mod.SignalEvaluator(daily_repo=object())
        cfg = _cfg(mod, mod.KIND_PRICE)
        now_ms = int(datetime(2026, 12, 18, 10, 30).timestamp() * 1000)
        quotes = {
            # 下跌日 + 上涨: 卖侧顺势, 不被后一个上涨日标的惩罚
            "600519.SH": {"name": "A", "now": 10.35, "close": 10.0},
            "00700.HK": {"name": "B", "price": "415.0", "lastPrice": "400.0"},
        }
        sigs = ev.evaluate(quotes, cfg, now_ms=now_ms, context=False)
        by_symbol = {s.symbol: s for s in sigs if s.kind == mod.KIND_PRICE}
        a = by_symbol["600519.SH"]
        b = by_symbol["00700.HK"]
        assert a.side == "sell" and b.side == "sell"
        assert a.daily_regime == "trend_down"
        assert "日线单边下跌" in a.daily_hint
        assert a.score > b.score  # B 被自身 trend_up 逆势惩罚, A 保持原分
        assert b.daily_regime == "trend_up"
        assert "日线单边上涨" in b.daily_hint

    def test_aggregate_keeps_daily_fields(self, fresh_module):
        mod = fresh_module
        p = mod.TSignalPoller()
        t0 = int(datetime(2026, 12, 18, 10, 30).timestamp() * 1000)
        s = _sig(mod, kind=mod.KIND_PRICE, side="buy", score=75, ts_ms=t0, price=10.0)
        s.daily_regime = "trend_up"
        s.daily_hint = "日线单边上涨，当前更适合低吸回补"
        out = p._score_and_gate(
            [s], {**mod.load_config(), "signal_score_threshold": 0}, now_ms=t0
        )
        assert len(out) == 1
        assert out[0].daily_regime == "trend_up"
        assert out[0].daily_hint == "日线单边上涨，当前更适合低吸回补"

    def test_etf_daily_routes_to_etf_daily_and_raw_fallback(self, fresh_module):
        """588330.SH 等 ETF 必须走 get_etf_daily / kline_etf_daily, 不能只查股票目录。"""
        mod = fresh_module
        from datetime import date

        end = date(2026, 12, 17)
        up_df = _daily_df([100.0] * 15 + [110.0] * 5, end)
        repo = _FakeEtfRepo(etf_df=up_df)
        info = mod.daily_regime_for_symbol("588330.SH", date(2026, 12, 18), repo)
        assert info["regime"] == "trend_up"
        assert ("etf", "588330.SH") in repo.calls
        assert ("enriched", "588330.SH") not in repo.calls

        # ETF enriched 为空时回退原始 ETF 日线目录
        repo_raw = _FakeEtfRepo(raw_df=up_df)
        info_raw = mod.daily_regime_for_symbol("588330.SH", date(2026, 12, 18), repo_raw)
        assert info_raw["regime"] == "trend_up"
        assert ("raw:etf", "588330.SH") in repo_raw.calls

    def test_repository_get_daily_raw_reads_etf_dir(self, tmp_path):
        from datetime import date
        from types import SimpleNamespace

        import polars as pl

        from app.tickflow.repository import KlineRepository

        path = tmp_path / "kline_etf_daily" / "date=2026-12-17" / "part.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            "symbol": ["588330.SH"],
            "date": [date(2026, 12, 17)],
            "close": [0.767],
        }).write_parquet(path)
        repo = KlineRepository.__new__(KlineRepository)
        repo.store = SimpleNamespace(data_dir=tmp_path)
        out = repo.get_daily_raw(
            "588330.SH", date(2026, 12, 10), date(2026, 12, 18),
            columns=["date", "close"], asset_type="etf",
        )
        assert out.height == 1
        assert float(out["close"][0]) == pytest.approx(0.767)

    def test_daily_regime_endpoint(self, fresh_module, monkeypatch):
        mod = fresh_module
        from datetime import date

        repo = _FakeDailyRepo(
            raw_df=_daily_df([100.0] * 15 + [110.0] * 5, date(2026, 12, 17))
        )
        monkeypatch.setattr(mod, "_get_repo_from_app", lambda: repo)
        monkeypatch.setattr(mod, "_signal_session_day", lambda *a, **k: "2026-12-18")
        info = mod.get_position_daily_regime("02513.hk")
        assert info["symbol"] == "02513.HK"
        assert info["as_of"] == "2026-12-18"
        assert info["regime"] == "trend_up"
        assert info["label"] == "日线单边上涨"
        assert "低吸" in info["action"]

    def test_repository_get_daily_raw_reads_market_dir(self, tmp_path):
        from datetime import date
        from types import SimpleNamespace

        import polars as pl

        from app.tickflow.repository import KlineRepository

        path = tmp_path / "kline_daily_hk" / "date=2026-12-17" / "part.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            "symbol": ["02513.HK", "00700.HK"],
            "date": [date(2026, 12, 17), date(2026, 12, 17)],
            "close": [500.0, 300.0],
        }).write_parquet(path)
        repo = KlineRepository.__new__(KlineRepository)
        repo.store = SimpleNamespace(data_dir=tmp_path)
        out = repo.get_daily_raw(
            "02513.HK", date(2026, 12, 10), date(2026, 12, 18), columns=["date", "close"]
        )
        assert out.height == 1
        assert float(out["close"][0]) == pytest.approx(500.0)


class TestKospiExtrema:
    def _rows(self, prices: list[float]) -> list[dict]:
        return [
            {
                "time": f"09:{i:02d}",
                "ts_ms": 1700000000000 + i * 60000,
                "price": p,
                "avg_price": p,
                "high": p,
                "low": p,
                "volume": 0.0,
            }
            for i, p in enumerate(prices)
        ]

    def test_detects_bottom_then_top_with_external_wording(self, fresh_module):
        mod = fresh_module
        rows = self._rows([100.0, 99.5, 99.0, 98.5, 99.0, 99.8, 100.5, 101.2, 102.0, 101.5, 101.0])
        marks = mod._detect_kospi_extrema(rows, 100.0, finalize=True)
        kinds = [m["kind"] for m in marks]
        # 开盘 100 一路下行 → 开盘即当日首个高点，随后 98.5 低点、102 高点
        assert kinds[:3] == ["top", "bottom", "top"]
        bottom = next(m for m in marks if m["kind"] == "bottom")
        top = next(m for m in marks if m["kind"] == "top" and m["price"] > 100)
        assert bottom["side"] == "buy" and bottom["signal"] == "外盘拉升"
        assert top["side"] == "sell" and top["signal"] == "外盘下跌"
        assert bottom["time"] == "09:03" and bottom["price"] == pytest.approx(98.5)
        assert top["time"] == "09:08" and top["price"] == pytest.approx(102.0)
        for m in marks:
            assert "买" not in m["reason"] and "卖" not in m["reason"]
            assert m["move_pct"] > 0 and 55 <= m["score"] <= 96

    def test_live_mode_does_not_paint_unconfirmed_tail(self, fresh_module):
        mod = fresh_module
        rows = self._rows([100.0, 99.5, 99.0, 98.5, 99.0, 99.8, 100.5, 101.2, 102.0, 101.5])
        live = mod._detect_kospi_extrema(rows, 100.0, finalize=False)
        assert [m["price"] for m in live] == [100.0, 98.5]
        closed = mod._detect_kospi_extrema(rows, 100.0, finalize=True)
        assert [m["price"] for m in closed] == [100.0, 98.5, 102.0]

    def test_fetch_intraday_attaches_marks(self, fresh_module, monkeypatch):
        mod = fresh_module
        rows = self._rows([100.0, 99.5, 99.0, 98.5, 99.0, 99.8, 100.5, 101.2, 102.0, 101.5])
        monkeypatch.setattr(mod, "_fetch_kospi_naver", lambda: {
            "symbol": "KS11", "name": "韩国KOSPI", "date": "2026-12-24",
            "prev_close": 100.0, "latest": 101.5, "high": 102.0, "low": 98.5,
            "avg_price": 100.0, "change_pct": 1.5, "rows": rows, "count": len(rows),
            "trading": False, "fetched_at_ms": 0,
        })
        out = mod._fetch_kospi_intraday()
        assert "外盘拉升" in [m["signal"] for m in out["marks"]]
        assert "外盘下跌" in [m["signal"] for m in out["marks"]]
