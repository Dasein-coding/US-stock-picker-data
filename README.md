# 美股选股器（数据与计算）
公开网页：https://dasein-coding.github.io/US-stock-picker-data/
每个美股交易日收盘后自动运行一次：取数、计算、筛选，把结果写回本仓库。

- 选股池：标普500 + 纳指100 + 道指成分股
- 数据来源：SEC EDGAR（财务）、Yahoo Finance（行情、分析师预期、现金流量表核对），全部为公开免费数据
- 结果：`docs/data.json`（网页读取的数据）、`docs/index.html`（网页）、`data/picks_log.json`（历次推荐）
- 运行情况：网页“数据状态”页，或 `data/status.json`、`data/run_log.txt`

## 文件

| 文件 | 作用 |
|---|---|
| `run_daily.py` | 每日任务入口 |
| `sources.py` | 取数：成分股、SEC 财务数据、行情、报价、分析师预期 |
| `fundamentals.py` | 由 SEC 财务数据计算标准化的基本面指标和历史估值 |
| `technicals.py` | 技术指标、价格形态、支撑阻力 |
| `scoring.py` | 质量门槛、估值、暂时性、综合评分和筛选漏斗 |
| `plan.py` | 分批建仓计划（按目标仓位的百分比） |
| `pipeline.py` | 汇总、历次推荐跟踪、输出 |
| `normalize.py` | 把行情源的原始数据整理成统一格式 |
| `config.json` | 可调参数：每日上限、权重、是否发提醒、增删股票 |
| `.github/workflows/daily.yml` | 定时任务（北京/新加坡时间周二至周六 09:30） |

## 运行时间

定时任务在美股收盘后运行。也可以在 Actions 页手动运行（Run workflow）：

- 美股交易时段内运行：当日未走完的行情不采用，结果按上一交易日收盘计算，网页顶部会注明。
- 同一数据日期重复运行：重新生成当日名单；名单有变化时会再发一封标题带“（更新）”的提醒。

## 调整参数

改 `config.json` 后提交即可，下次运行生效。更多门槛（ROIC、杠杆、估值分位等）的默认值在 `scoring.py` 的 `DEFAULT_CONFIG` 里，把要改的项按同样的层级写进 `config.json` 就会覆盖默认值。

## 说明

结果由规则模型按公开数据计算，可能有错误或遗漏，仅作决策参考，不构成投资建议。本仓库是公开的，只放公开数据和代码。
