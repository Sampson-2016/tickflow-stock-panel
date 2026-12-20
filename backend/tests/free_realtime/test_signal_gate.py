"""SignalGate（边沿触发推送闸门）单元测试。

覆盖产品决策：条件持续期间静默、恶化跨档才重报、解除不推送、防抖间隔。
"""
import pytest

from app.services.free_realtime.signal_gate import SignalGate


class TestSignalGate:
    def test_fire_on_enter_then_silent_while_persisting(self):
        g = SignalGate()
        assert g.feed("k", True, level=1, now=100.0) == "fire"
        # 条件持续、档位不变 → 静默（不再按冷却周期轰炸）
        for t in (101.0, 130.0, 200.0):
            assert g.feed("k", True, level=1, now=t) is None

    def test_escalate_only_on_new_deeper_level(self):
        g = SignalGate()
        assert g.feed("k", True, level=1, now=100.0) == "fire"
        # 档位回落再回到 1 → 不重报（max_level 只升不降）
        assert g.feed("k", True, level=0, now=101.0) is None
        assert g.feed("k", True, level=1, now=102.0) is None
        # 恶化跨新档: 防抖窗口内（距上次放行 < 60s）→ 静默, 窗口外补推
        assert g.feed("k", True, level=2, now=103.0) is None
        assert g.feed("k", True, level=2, now=161.0) == "escalate"
        assert g.feed("k", True, level=2, now=162.0) is None
        # 继续恶化第三档（防抖窗口内 → 静默；窗口外 → escalate）
        assert g.feed("k", True, level=3, now=163.0) is None
        assert g.feed("k", True, level=3, now=222.0) == "escalate"

    def test_release_resets_and_no_push(self):
        g = SignalGate()
        assert g.feed("k", True, level=1, now=100.0) == "fire"
        # 解除：不推送，状态复位
        assert g.feed("k", False, now=101.0) is None
        # 防抖窗口内再进入：静默建立状态
        assert g.feed("k", True, level=1, now=110.0) is None
        # 解除等过防抖窗口后再次进入：重新 fire
        assert g.feed("k", False, now=120.0) is None
        assert g.feed("k", True, level=1, now=200.0) == "fire"

    def test_zero_min_refire_always_allows(self):
        g = SignalGate()
        assert g.feed("k", True, level=1, now=100.0, min_refire_sec=0) == "fire"
        assert g.feed("k", False, now=100.1) is None
        assert g.feed("k", True, level=1, now=100.2, min_refire_sec=0) == "fire"

    def test_sweep_releases_absent_keys(self):
        g = SignalGate()
        assert g.feed("a", True, level=1, now=100.0) == "fire"
        assert g.feed("b", True, level=1, now=100.0) == "fire"
        # 本轮只有 a 出现 → b 解除复位
        g.sweep({"a"})
        assert g.feed("b", True, level=1, now=160.0) == "fire"
        assert g.feed("a", True, level=1, now=160.0) is None

    def test_level_zero_never_escalates(self):
        """无跨档概念的信号 (level 恒 0) 持续期间完全静默。"""
        g = SignalGate()
        assert g.feed("k", True, level=0, now=100.0) == "fire"
        for t in (101.0, 300.0):
            assert g.feed("k", True, level=0, now=t) is None

    @pytest.mark.parametrize("dev,thr,level", [
        (10.0, 5.0, 2),
        (10.4, 5.0, 2),
        (9.9, 5.0, 1),
        (-21.0, 10.0, 2),
    ])
    def test_level_formula_matches_push_layer(self, dev, thr, level):
        """档位口径与推送层 int(|偏离|/阈值) 一致（示例性校验）。"""
        assert int(abs(dev) / thr) == level


class TestSignalGateCrossDayAndRollback:
    """跨日重置 + 推送失败回滚（盘中问题修复）。"""

    def test_day_change_resets_state(self):
        """跨日：昨日 active/last_fire 清零，今日首条信号正常 fire。"""
        g = SignalGate()
        # 昨日 09:30 命中并 fire
        assert g.feed("k", True, level=1, now=100.0, day="2026-12-19") == "fire"
        # 今日 09:30（仅隔 1 秒，防抖窗口内）仍命中 → 因跨日重置应重新 fire
        assert g.feed("k", True, level=1, now=101.0, day="2026-12-20") == "fire"

    def test_same_day_keeps_state(self):
        """同一天：持续命中静默，防抖正常生效。"""
        g = SignalGate()
        assert g.feed("k", True, level=1, now=100.0, day="2026-12-20") == "fire"
        assert g.feed("k", True, level=1, now=200.0, day="2026-12-20") is None

    def test_snapshot_restore_rolls_back(self):
        """推送失败回滚：restore 后闸门回到放行前状态，下轮可重推。"""
        g = SignalGate()
        snap = g.snapshot()
        assert g.feed("k", True, level=1, now=100.0, day="2026-12-20") == "fire"
        assert "k" in g._active
        g.restore(snap)
        assert "k" not in g._active
        assert "k" not in g._last_fire
        # 回滚后再喂同一信号 → 重新 fire
        assert g.feed("k", True, level=1, now=101.0, day="2026-12-20") == "fire"
