import numpy as np
import polars as pl
import pytest

from scripts.intraday.swing import CAPITAL, Panel, adjustment, metrics, simulate


def test_stock_ex_and_future_scaling():
    days = np.array(["2020-01-02", "2020-01-03"], dtype="datetime64[D]")
    records = [
        dict(d="1900-01-01", f="6"),
        dict(d="2020-01-03", f="3"),
        dict(d="2021-01-01", f="1"),
    ]
    close = np.array([20.0, 10.0])
    assert np.allclose(close * adjustment("600030.SH", days, close, records), 20.0)


def test_etf_split_effective_date_and_cash():
    days = np.array(["2022-08-26", "2022-08-29", "2024-05-17"], dtype="datetime64[D]")
    records = [
        dict(d="1900-01-01", s=2, u=0.1),
        dict(d="2022-08-26", s=1, u=0),
        dict(d="2022-08-29", s=1, u=0.1),
        dict(d="2024-05-17", s=1, u=0),
    ]
    close = np.array([10.0, 5.0, 4.9])
    assert np.allclose(close * adjustment("510500.SH", days, close, records), 10.0)


def panel(tmp_path, etf=False):
    n = 74
    close = np.full(n, 10.0)
    close[60:] = 10.2
    path = tmp_path / "daily.parquet"
    pl.DataFrame(
        dict(
            day=np.arange(n) + np.datetime64("2022-01-01"),
            close=close,
            open=close,
            vol=np.full(n, 1e6),
            amount=np.full(n, 1e8),
            factor=np.ones(n),
            etf=[etf] * n,
            symbol=["510300.SH" if etf else "600030.SH"] * n,
        )
    ).write_parquet(path)
    return Panel(path, etf)


def test_signal_next_session_defer_limit_exit_and_fees(tmp_path):
    p = panel(tmp_path)
    assert np.isfinite(p.score[60, 0]) and np.isnan(p.score[61, 0])
    p.op[63, 0] = 9.18
    nav, rows, extra = simulate(p, 61, 2)
    assert len(rows) == 1 and rows[0]["entry"] == str(p.days[61])
    assert rows[0]["days"] == 3 and extra["blocked"] == 1
    assert nav[-1] == pytest.approx(CAPITAL + rows[0]["pnl"])
    assert nav[-1] < CAPITAL - extra["fees"]
    assert metrics(p.days[61:], nav, rows, extra)["交易胜率"] == 0


def test_rotation_holds_between_reviews(tmp_path):
    p = panel(tmp_path, True)
    p.score[61:] = np.nan
    _, rows, _ = simulate(p, 61, 5)
    assert len(rows) == 1 and rows[0]["days"] == 5 and rows[0]["reason"] == "调出"


def test_passive_terminal_is_not_trade_win(tmp_path):
    p = panel(tmp_path)
    nav, rows, extra = simulate(p, 61, 0, reference=True)
    assert len(rows) == 1 and rows[0]["reason"] == "期末估值"
    assert metrics(p.days[61:], nav, rows, extra)["交易胜率"] is None
    assert np.allclose(
        nav[-1], CAPITAL * (1 - 0.0002) * (1 - 0.00059) / ((1 + 0.0002) * (1 + 0.00009))
    )


def test_trend_and_sizing_use_previous_close(tmp_path):
    from scripts.intraday.swing_risk import Rules

    p = panel(tmp_path)
    trend = np.ones(74, dtype=bool)
    trend[60] = False
    weight = np.ones(74)
    weight[60] = 0.5
    inputs = trend, weight, np.ones_like(p.price), ["券商"]
    assert not simulate(p, 61, 10, rules=Rules("大盘过滤", inputs))[1]
    normal = simulate(p, 61, 10)[1][0]
    scaled = simulate(p, 61, 10, rules=Rules("动态仓位", inputs))[1][0]
    assert 0.45 < scaled["pnl"] / normal["pnl"] < 0.55


def test_atr_exit_survives_blocked_open(tmp_path):
    from scripts.intraday.swing_risk import Rules

    p = panel(tmp_path)
    p.price[61, 0] = 9.85
    p.vol[62, 0] = 0
    p.score[62, 0] = 1
    atr = np.ones_like(p.price)
    atr[60, 0] = 0.1
    rules = Rules("ATR止损", (None, None, atr, None))
    _, rows, _ = simulate(p, 61, 10, rules=rules)
    assert len(rows) == 1 and rows[0]["days"] == 2 and rows[0]["reason"] == "ATR止损"


def test_trailing_exit_and_sector_cap(tmp_path):
    from scripts.intraday.swing_risk import ALL, Rules

    p = panel(tmp_path)
    p.price[61:63, 0] = [10.5, 10.32]
    rules = Rules(ALL, (np.ones(74), np.ones(74), np.full_like(p.price, 0.1), ["A", "B", "A"]))
    assert not rules.permitted(2, {0: None})
    assert rules.permitted(1, {0: None})
    _, rows, _ = simulate(p, 61, 10, rules=rules)
    assert rows[0]["days"] == 2 and rows[0]["reason"] == "移动止盈"
