# 涨停监控页（盘中实时涨停池）

本文档为「涨停监控」新页面的设计与实施方案。对标豆包应用「A股涨停实时监控」的页面形态：涨跌停家数、封板率、封单总额等概览指标 + 可筛选的涨停明细表。与现有「连板梯队」（`/limit-ladder`）互补：连板梯队基于**收盘后每日富集数据**（parquet pipeline），本页基于**东方财富盘中实时接口**，解决"盘中现在谁在板上"的问题。

## 功能边界

做的：

- 盘中实时拉取东财专题股池（涨停池 / 炸板池 / 跌停池），前端定时轮询展示。
- 概览指标：涨停家数、跌停家数、炸板家数、封板率、封单总额、最高连板数、连板家数、一字板家数。
- 明细表：代码、名称、涨跌幅、最新价、成交额、流通市值、换手率、封板资金、首次/最后封板时间、炸板次数、连板数、涨停统计、所属行业。
- 筛选：关键字搜索（代码/名称/行业）、仅看连板（连板数 ≥ 2）、仅看一字板（首末封板时间均为 092500）、涨停/炸板/跌停三个池子切换。
- 排序：默认按最后封板时间降序（与对标页面一致），表头点击切换排序。

明确不做的：

- 不做「涨停原因」列——东财池无此字段（对标页面有，来源为开盘啦/同花顺系，免费源不稳定，砍掉）。
- 不落库、不进每日 pipeline、不参与富集计算——纯实时透传 + 内存缓存，与 QuoteService 的 parquet 写盘链路完全隔离，避免竞态。
- 不做告警/推送——告警统一走监控中心规则体系，本页只做展示。
- 不做历史回看 UI——接口本身支持传历史日期（`date=YYYYMMDD`），本期只暴露"当日"（默认取最近交易日），历史查询留作 API 能力。

## 数据源（已实测验证，2026-12-20）

东方财富专题股池接口，`quote.eastmoney.com/ztb` 页面盘中渲染的同一数据源：

| 池子 | 接口 |
|---|---|
| 涨停池 | `https://push2ex.eastmoney.com/getTopicZTPool` |
| 炸板池 | `https://push2ex.eastmoney.com/getTopicZBPool` |
| 跌停池 | `https://push2ex.eastmoney.com/getTopicDTPool` |

公共参数：

- `ut=7eea3edcaed734bea9cbfc24409ed989`（固定公开凭证）
- `dpt=wz.ztzt`（专题板块标识）
- `Pageindex=0`、`pagesize=10000`、`sort=fbt:asc`（**分页参数名是 `Pageindex`，不是 `page`**——写错时只返回 `tc` 总数、`pool` 明细为空，已踩坑）
- `date=YYYYMMDD`：盘中传当日返回实时池子；非交易日传入自动回退最近交易日（`qdate` 字段返回实际日期）；历史日期可查。

实测要点：

- CORS 放行（响应头回显 Origin），但本方案仍走**后端代理**：与项目"前端只调自家 `/api`"的既有架构一致（认证、错误口径统一），且后端可做 TTL 缓存，多开几个页面标签也不会重复打上游。
- 字段映射（涨停池，前缀含义自明）：

| 原始字段 | 含义 | 归一化后 |
|---|---|---|
| `c` / `m` | 代码 / 市场(0深1沪) | `symbol`（如 `002045.SZ`） |
| `n` | 名称 | `name` |
| `p` | 最新价（千分之一元） | `price`（元，÷1000，与 akshare 同口径） |
| `zdp` | 涨跌幅 % | `change_pct` |
| `amount` | 成交额（元） | `amount` |
| `ltsz` / `tshare` | 流通 / 总市值（元） | `float_mv` / `total_mv` |
| `hs` | 换手率 % | `turnover` |
| `lbc` | 连板数 | `boards` |
| `fbt` / `lbt` | 首次 / 最后封板时间（HHMMSS 整数，092500=09:25:00） | `first_seal_time` / `last_seal_time`（格式化 `HH:MM:SS`） |
| `fund` | 封板资金（元） | `seal_amount` |
| `zbc` | 炸板次数 | `reopen_count` |
| `zttj` | 涨停统计 `{days, ct}`（9天5板） | `zt_days` / `zt_count` |
| `hybk` | 所属行业 | `industry` |

跌停池字段结构相同；炸板池略有差异（`fbt`/`lbt` 为炸板时间口径），按同构处理、字段缺失置 null。

## 后端设计

新增两个文件，不改动任何既有模块逻辑：

1. `backend/app/services/zt_pool.py` — `ZtPoolService`（模块级单例）：
   - `fetch(date: str | None) -> dict`：并发（httpx 同步客户端依次请求三个池，总量小、延迟可接受；超时 5s）。
   - 进程内 TTL 缓存：key 为 `(date)`，TTL 5 秒（盘中 10s 轮询 → 最多 2 个标签页共享一次上游请求）。
   - `date` 缺省时：用 `app.market_time.cn_today()`；非交易日接口自动回退最近交易日（`qdate`），服务不自行推算交易日历。
   - 上游失败时：单池失败降级为空池 + `degraded` 标记，三池全失败抛 HTTP 502；缓存保留上一次成功结果供降级展示（TTL 放宽到 30s）。
   - 盘中判断复用 `app.market_time`（`is_trading_time`），随响应返回，前端据此调整轮询频率。
   - 概览统计在服务端计算：`seal_rate = zt_count / (zt_count + zb_count)`（对齐市场惯例口径）、`total_seal_amount = sum(涨停池 seal_amount)`、`max_boards`、连板家数（`boards ≥ 2`）、一字板家数（`fbt == lbt == 92500`）。

2. `backend/app/api/zt_pool.py` — 路由：

   `GET /api/zt-pool?date=YYYYMMDD&pool=summary|all`
   - `date` 可选（默认最近交易日）；`pool` 可选（默认 `all`，返回三池明细 + summary；`summary` 只返回概览，供低频场景）。
   - 响应：`{ as_of, fetched_at, is_trading_time, degraded, summary, pools: { zt: [], zb: [], dt: [] } }`。
   - 在 `app/main.py` 注册 `app.include_router(zt_pool.router)`（新增 import + 一行挂载）。

## 前端设计

新增一个页面，风格完全对齐现有页面（PageHeader / 语义色 token / h-7 操作按钮 / 全高布局表格区滚动 / React Query 轮询）：

1. `frontend/src/lib/api.ts`：`ZtPoolSummary`、`ZtPoolRow`、`ZtPoolResult` 类型 + `api.ztPool(date?)`。
2. `frontend/src/lib/queryKeys.ts`：`ztPool: (date?: string) => ['zt-pool', date ?? 'latest'] as const`（不进 SSE 失效列表，页面自轮询）。
3. `frontend/src/pages/ZtMonitor.tsx` — 页面结构：
   - **概览卡片行**：涨停 / 跌停 / 炸板家数（大数字 + 红涨绿跌语义色）、封板率、封单总额（亿格式化）、最高连板 / 连板家数 / 一字板家数。卡片为 `border-border bg-base rounded` 轻样式，与看板卡片一致。
   - **工具行**：池子切换（涨停池 / 炸板池 / 跌停池 tab）、搜索框、"仅看连板"、"仅看一字板"开关（对标页面的两个筛选）、手动刷新按钮（旋转动画指示 fetching）、数据时间戳 + 盘中/收盘状态提示。
   - **表格**：列见上文；涨跌幅 / 最新价用 `priceColorClass`（红涨绿跌）；封板时间格式 `HH:MM:SS`；连板数 ≥ 2 用 `Flame` 色强调；市值/金额 `fmt` 亿/万格式化；行点击打开 `StockPreviewDialog`（复用现有组件）。表头点击排序，默认最后封板时间降序。
   - **轮询**：`refetchInterval` 盘中 10s、收盘 120s（依据响应中的 `is_trading_time` 动态切换）；失败 toast 走 `request` 统一口径。
   - 空数据（非交易日且无缓存）显示 `EmptyState`。
4. `frontend/src/router.tsx`：lazy import + 路由 `zt-monitor`。
5. `frontend/src/components/Layout.tsx`：导航项「涨停监控」，置于「连板梯队」之后，图标 `Zap`。

## 测试

- 后端单测 `backend/tests/test_zt_pool.py`（对齐 `test_eastmoney_provider.py` 的 MagicMock 模式）：
  - 字段归一化正确性（价格分→元、时间 092500→09:25:00、symbol 市场后缀）。
  - summary 统计口径（封板率、封单总额、一字板判定 `fbt==lbt==92500`、连板家数）。
  - TTL 缓存命中（mock 上游只被调用一次）。
  - 单池失败降级、`Pageindex` 参数名断言（防踩坑回归）。
- 接口冒烟：本地起后端，curl `/api/zt-pool` 验证真实上游连通（周日应返回上周五快照 + `is_trading_time=false`）。
- 前端：`tsc -b` + vite build 通过；dev 起服务后浏览器实测页面渲染、筛选/排序/池子切换/自动轮询正常（截图留证）。

## 已知限制与风险

- 上游为网页逆向接口，无官方 SLA，改版即断：字段缺失已做 null 容错，`degraded` 标记 + 前端状态提示兜底；后续可按 `data_providers/free_realtime` 的 registry 模式扩展备源（如同花顺页面接口）。
- 休市期间数据为最近交易日收盘快照，非"实时"：前端明确展示 `as_of` 日期与收盘状态，避免误导。
- 免费接口的涨停口径与东财页面一致（收盘仍封死才算涨停池，盘中开口进炸板池），与本项目富集数据 `signal_limit_up` 口径可能有细微差异，两页数据不一致时以东财页面为准对账。
