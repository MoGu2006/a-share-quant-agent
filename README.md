# A-Share Quant Agent

![Python](https://img.shields.io/badge/Python-3.10%2B-4A6FA5?style=flat-square&logo=python&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero%20(Stdlib%20Only)-2E7D6B?style=flat-square)
![Market](https://img.shields.io/badge/Market-A--Share%20(CN)-C87D55?style=flat-square)
![CI](https://img.shields.io/github/actions/workflow/status/MoGu2006/a-share-quant-agent/ci.yml?style=flat-square&label=CI)
![License](https://img.shields.io/badge/License-Apache--2.0-5C6B73?style=flat-square)

**专为 10 万以内 A 股小资金（不免五 · 最低 5 元佣金）打造的零依赖纯 Python 量化工具箱与单 AI 投研早报引擎。**

> ⚠️ **免责声明**：本项目所有代码与研究工具**仅供量化研究、Python 工程学习与技术交流，不构成任何证券投资建议、荐股或收益承诺**。股市有风险，决策需自担。
>
> 📡 **接口调用声明**：脚本仅调用公开免费行情接口，定位为个人低频早报与盘后研究工具，请勿高频轮询或并发抓取。

---

## 核心亮点（`v0.1.0` 首发核心引擎）

1. **🎯 专为 10 万以内小资金（不免五）设计**：按万 2.5 计算，单笔低于 2 万元都会触发最低 5 元佣金（`3,000` 元实收高达**万 16.7**，是名义费率的 6.7 倍）。核心扫盘支持 `--budget` 按你的单笔预算（1 手 100 股 + 最低 5 元佣金）自动反推昨收价上限。
2. **💸 0 付费接口 & 0 第三方依赖**：不买 Wind / Tushare Pro，无需 `pip install`。全部代码仅用 **Python 3.10+ 标准库** + 四源公开行情交叉兜底，自动校验交易日期与收盘状态，Clone 下来直接跑。
3. **🧠 四重防作弊预测与收盘自动复盘机制**：内置 **`09:15` 硬时钟锁**（超时自动标为不计分）、**累计不确定率 `≤ 1/3` 警戒线**、**同期对照“无脑看多”基线**并强制区分错判归因（`反向对 / 跳空反杀 / 均错`），以及事件个股双口径复盘（`昨收→今收` vs `今开→今收`）。
4. **🌏 08:00 日韩亚太先导校验 + 强制全市场客观扫盘**：利用韩国 KOSPI / 日经 225 比 A 股早开盘 **1.5 小时**的时间差做零未来函数盘前信号分类（内置休市防呆）；并提供 5 模式全市场并发扫盘雷达，杜绝 AI 只追财经热搜。
5. **🔬 工程细节对齐实盘规则**：内置 `Decimal(..., ROUND_HALF_UP)` 避免 `10.95 × 1.10 = 12.045` 被 Python 原生 `round()` 错算为 `12.04`；支持不复权（`bfq`）/ 前复权（`qfq`）/ 后复权（`hfq`）三口径分离与 `is_day1_knife` 首刀放量破位大阴线过滤。

---

## 快速上手（无需 `pip install`）

只需要 **Python 3.10+**（Linux / macOS 将 `python` 替换为 `python3`）：

```bash
git clone https://github.com/MoGu2006/a-share-quant-agent.git
cd a-share-quant-agent

# 1. 交易日历状态 & 大盘量价/均线定锚（含 14:45 尾盘定量预警开关）
python market_tool.py status
python market_tool.py regime

# 2. 四源交叉精确行情校验 & 08:00 韩日亚太先导信号
python market_tool.py quotes 510300 512500 159516
python market_tool.py overseas

# 3. 沪深主板可申购新股日历
python market_tool.py ipo --days 3 --markets sz00,sh60

# 4. 全市场扫盘雷达（支持 --budget 自定义单笔预算，如 3000 / 5000 / 10000 元）
python market_tool.py scan --mode sectors
python market_tool.py scan --mode pullback --budget 5000
```

> 如需开启飞书交互卡片推送，通过环境变量配置 `FEISHU_WEBHOOK_URL`（可选 `FEISHU_SECRET`），不要将密钥写入代码。

---

## 核心命令一览（`market_tool.py`）

| 命令 | 功能说明 |
| :--- | :--- |
| `status` | 北京时间、星期、A 股法定休市拦截、`09:15` 时钟校验及待复盘日期 |
| `quotes <代码...>` | 四源交叉兜底拉取精确行情，校验日期与收盘状态 |
| `regime [追加代码...]` | 三大指数、沪深统一口径成交额、前复权 `MA20/MA60/EXPMA17/EXPMA55` 及 14:45 尾盘定量预警开关 |
| `overseas` | 隔夜纳指/费半 + 08:00 韩股 KOSPI / 日经 225 开盘跳空（带休市防呆与共振/背离分类） |
| `ipo` | 今日及未来 N 个交易日沪深主板可申购新股日历与一签缴款额提醒 |
| `scan` | 全市场扫盘雷达（`sectors` / `pullback` / `dip` / `noon` / `surge`），支持 `--budget` 与动态标杆阴线 |
| `record` | 校验并记录当日预测，动态重绘 `预测记录.md` |
| `review` | 拉取精确收盘价完成昨日复盘、错判归因与累计胜率核算（支持 `--quotes-file` 兜底） |
| `notify` | 通过飞书自定义机器人 Webhook 推送 Markdown 交互卡片 |

---

## 目录结构与单元测试

```text
a-share-quant-agent/
├─ .github/workflows/ci.yml   # GitHub Actions 零依赖自动测试
├─ market_tool.py             # 核心零依赖量化引擎（9 大子命令）
├─ tests/test_market_tool.py  # 12 项零依赖单元测试
├─ .gitignore                 # 自动屏蔽本地账本、预测日志与密钥
├─ LICENSE                    # Apache License 2.0
└─ README.md
```

运行零依赖单元测试（无需联网）：

```bash
python -m unittest discover -s tests -v
```

---

## 迭代路线图（Roadmap）

- [x] **`v0.1.0`**：零依赖核心引擎 `market_tool.py`（9 大子命令）、12 项单元测试与 GitHub Actions CI
- [ ] **`v0.2.0`**：独立研究套件 `research/`（11 秒全市场广度/恐慌/抱团温度计 + 沪深 300 低位蓝筹 6 标准筛选器）
- [ ] **`v0.3.0`**：策略与方法论文档 `docs/`（《Python A 股历史回测防坑硬铁律》+《不免五小资金策略与“防手痒”机动仓框架》）
- [ ] **`v1.0.0`**：AI Agent 每日早报与月度自省工作流模板 `agent-workflow/` + 空白持仓/日历示例

---

## 开源协议

本项目基于 [Apache License 2.0](LICENSE) 开源。欢迎交流、Star 与提交 Issue / PR；再次提醒：**本项目仅供量化研究与工程交流，不构成任何投资建议**。
