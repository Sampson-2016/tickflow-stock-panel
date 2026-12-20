# 超买超卖模块盘中问题修复

## 背景

超买超卖链路：调度器采集 → MA5 评估 → SignalGate 边沿触发闸门 → 飞书/企微推送。
算法口径（MA5 含当日实时价）本身无问题，盘中缺陷集中在**数据链路**与**闸门状态**。

原始基线测试 24 个全过，但下列 7 个场景零覆盖，本次补齐并修复。

## 七条问题与修复

| # | 问题 | 根因 | 修复 | 改动文件 |
|---|---|---|---|---|
| 1 | 超买超卖标的被 50 只上限截断、静默失效 | `SymbolCollector.collect()` 按注册顺序取前 50，持仓T+自选股占满后，最后注册的超买超卖一只都拿不到 | 超限时改为按模块 round-robin 轮流取，保证每个模块保底；限额内保持原顺序 | `scheduler.py` |
| 2 | 漏数据/停牌被当成"条件解除"，数据恢复后重复推送 | `sweep(seen)` 的 seen 只含本轮命中信号，没报价的标的也被解除，60s 防抖过后重新 fire | 推送层改用显式 `feed(False)`：只对"有报价但未命中"的标的解除；"没报价"的保留 active | `free_realtime_ext.py` |
| 3 | 跨日状态残留，吞掉今日首报 | 夜间 `_tick` 早退，`sweep` 不执行；昨日 active 留到今日，条件持续时只跨档才放行 | `SignalGate.feed()` 增加 `day` 参数，日期变化时清空 `active`/`last_fire`；推送层传当日日期 | `signal_gate.py`、`free_realtime_ext.py` |
| 4 | 集合竞价噪声连环推送 | 9:15-9:30 参考价多次跳变，条件频繁进出 | 新增 `is_auction_now()`，real 链路在 9:15-9:30 / 14:57-15:00 静默评估；mock 虚拟时钟不受影响 | `scheduler.py`、`free_realtime_ext.py` |
| 5 | 陈旧报价/节假日误抓快照被当作实时信号 | 评估前不校验 `ts_ms`；推送消息不显示行情时间 | `evaluate()` 增加 `max_quote_age_sec` 校验（缺失/未来/超龄跳过），默认 180s、可配置；推送内容带 `行情 HH:MM:SS` | `overbought_oversold.py`、`config.py`、`free_realtime_ext.py` |
| 6 | 除权除息日算出大幅假偏离 | 日K `raw_close` 未复权，实时价已除权，MA5 基准被污染 | 对比实时源 `prev_close` 与日K最近 `raw_close`，差异 >20%（超 A 股单日涨跌幅上限）判定疑似除权，跳过评估 | `overbought_oversold.py` |
| 7 | 长假日K容差误杀，长假后信号静默 | 容差用自然日 7 天，国庆/春节跨越 8~15 自然日 → 全部标的被判陈旧 | 改为工作日计算 `_business_days_between()`，容差 12 个工作日（覆盖最长法定假期） | `overbought_oversold.py` |

附带修复：推送全渠道失败时回滚闸门（原逻辑先更新 gate 再推送，推送失败信号被永久吞掉）。
`SignalGate` 增加 `snapshot()`/`restore()`，无渠道送达时回滚本轮放行。

## 向后兼容

- `SignalGate.feed()` 的 `day` 为可选参数：不传则永不跨日清空，持仓T模块行为不变。
- `evaluate()` 的 `max_quote_age_sec` 默认为 `None`（不校验）：mock 虚拟时钟与既有测试不受影响；仅 real 链路传入配置值。
- `sweep()` 保留供持仓T模块使用；超买超卖链路改用显式 `feed(False)`。

## 测试

- `test_signal_gate.py`：跨日重置、同日保持、快照回滚（+3）
- `test_scheduler.py`：模块保底配额（两模块/三模块）、集合竞价时段识别（+7）
- `test_overbought_oversold.py`：陈旧/未来/新鲜报价、除权跳过、正常工作日、工作日容差（+7）
- `test_overbought_push.py`（新建）：漏数据保留 active、有报价未命中解除、推送失败回滚、成功不回滚、跨日首报（+6）

`tests/free_realtime/` 全量 **197 passed**。持仓T模块 `test_easyquotation_t_signal.py` **89 passed**。
全量 `tests/` 有 13 个失败，均为既有基线问题（auth/config cache/mining/screener/factor rank），与本次改动无关。
