# 任务 2199 — 纸面期权柜：微笑估值 + 承诺管理

一个零第三方依赖（Python 3.11 标准库）的可运行练习系统，回答题面核心问题：

> **远期跳到新档后，上午给甲的期权确定报价要替交易台占多久？**
>
> 在本作业选定的 **Path 1（按原锚出售有效期内确定报价）** 下：报价 `CMT-20261204-0003`
> 于 **10:00 发行、有效期至当日 12:00，即占用交易台唯一承诺名额与风险 120 分钟**；
> 11:00 市场跳档（新锚域 99–121，甲的 K=90 失去新带支持）不影响已发报价——其曲面片
> `SV-20261218-V1` 被永久留存、可复算、哈希可验；甲 11:40 回头仍可按锁定价成交，
> 未在 12:00 前确认则报价准时失效、占用释放；12:05 乙凭原询价谱系以**新到期日
> `2027-01-15`** 的终条命令成交 `CMT-20261204-0006`，并可按承诺编号查到版本
> `SV-20270115-V2`。完整对账见 [`artifacts/RECONCILIATION.md`](artifacts/RECONCILIATION.md)。

系统同时实现并运行了备选服务 **Path 2（先收意向、等当时曲面有据再签）**，证据见
`artifacts/intent_path_summary.json`。题面允许二选一，主流水采用 Path 1，因为它直接
检验"更正后保留旧曲面片"与"报价占用时长/释放"两条主线。

## 一键复现

```bash
bash run_demo.sh
#  -> artifacts/transcript.txt      全流程流水（含 9 个单元测试）
#  -> artifacts/RECONCILIATION.md   两张回单对账与结论
#  -> artifacts/final_book.json     终条命令的真实 CLI 输出
#  -> artifacts/final_version.json  按承诺编号查版本的输出
#  -> artifacts/receipts/*.json      八张回单逐张存档
#  -> artifacts/run_summary.json    承诺/占用/回单总台账
```

单独跑测试：

```bash
python3 -m unittest discover -s tests -v
```

## 代码结构

| 模块 | 职责 |
| --- | --- |
| `desk/pricing.py` | 常规看涨估值式（Black-76：`C=e^-rT(F·N(d1)−K·N(d2))`），纯 `math.erf` 实现正态 CDF；锚间线性插值；域错误 |
| `desk/model.py` | 时区/时间、规范 JSON 与补丁 SHA-256、JSON 事件存储、状态机常量 |
| `desk/market.py` | **微笑模块**：按到期日发布不可变曲面版本（每档行权价双边波幅 + 各自生效时间 + 来源）；提供**可用域 / 价带（bid-mid-ask）/ 单独冲击用量**；按 `(合约, 曲面版本, 当时市场时间)` 估值；锚内可校准、翼外拒绝外推；补丁哈希校验 |
| `desk/risk.py` | **风险交易员侧**：盘内风险线（额度/余额）、持有名额（slot）、占用台账（HELD/RELEASED/CONVERTED）、余额见底与名额门、改量调占用 |
| `desk/commitments.py` | **承诺管理**：询价、确定报价（发行即占用）、带条件挂起（不占用）、意向（不占用）、客户确认→成交、到期失效、改量、幂等重放、旧询价谱系重问、回单、按承诺编号查版本 |
| `desk/cli.py` | 命令行：`valuation / market / risk / inquiry / quote / intent / commitment / receipt` |
| `desk/scenario.py` | 脚本化情景（全部时间显式传入，确定性可重跑）：`setup` / `reconcile` / `intent` / `all` |
| `tests/test_desk.py` | 9 个测试：公式数值、锚/插值/翼外、期限绑定、哈希不可变、完整 A/B 生命周期、CLI 版本查询 |

数据存储为 `data/desk/`（Path 1 主台账）与 `data/intent_demo/`（Path 2 对照）下的
JSON 文档；`run_demo.sh` 每次重置重建。**报价带、客户、成交均为练习数据。**

## 核心业务规则（与题面逐条对应）

1. **曲面片可检查、只在锚间报价**：每张版本含到期日、远期、利率/计息约定、
   `[{strike, bid_vol, ask_vol, effective_at, tier}]` 与来源；估值返回所用波幅腿、
   插值段（或 `anchor`）、`d1/d2/T` 与完整价带。`K` 超出 `[最低锚, 最高锚]` 抛
   `OUTSIDE_CALIBRATION_DOMAIN`；把 A 期限的补丁绑到 B 到期日抛
   `SURFACE_EXPIRY_MISMATCH`。系统不向翼外补猜数。
2. **更正后旧依据不消失**：曲面版本只追加、不修改；新版本仅把旧版本标记
   `SUPERSEDED`（活跃查询用最新，钉版本估值仍可复算）。每张报价/成交的承诺记录
   `surface_version_id + patch_hash + band_snapshot`；`commitment version --id <承诺号>`
   重算哈希并返回当时整片。测试 `test_patch_hash_verifies_and_versions_immutable`
   验证旧版本字节不变。
3. **估值三件套**：`valuation` 一次返回 `domain`（可用域）、`band_unit/band_total`
   （价带）、`impact_usage`（`risk_units = |Δ_mid|·F·qty·multiplier` 等单独冲击用量）。
4. **承诺生命周期与占用**：确定报价发行即经风险门预留风险单位 + 1 个名额；客户确认
   把占用转为成交持仓收费；有效期满或撤销释放。带条件报价/意向不占用。风险门同时检查
   余额与名额，任一不过即拒绝并给出结构化原因。
5. **第一次记账永远找得回**：创建/接受均支持幂等键；重复接受（同键重放或新键重复）
   返回首次承诺；改量追加 `QTY_AMENDED` 事件并调整占用，`original_booking` 与
   `commitment history` 保留 qty=1 的首单状态与原价。
6. **A/B 冲突（2026-12-04）**：
   - 09:00 原档：`2026-12-18` 远期 100，锚 90/100/110（V1）；远月 `2027-01-15`
     锚 96/105/114（V1，错期限演练用）。
   - 09:10 中档 K=100 + 充足许可 `LIC-DRILL` 办成 `CMT-20261204-0001`；
     09:20 改量 1→2；重复接受验证幂等。
   - 09:25 相同锚移到错期限：期限绑定 + 域双重拦截，无承诺号。
   - 09:32 拿回原带 V1（K=100 价带合理），仅把 `LIC-EMPTY` 余额置 0：
     `RISK_BUDGET_EXHAUSTED`，同等承诺挂不出。
   - 09:45 甲询 K=90 → 10:00 发确定报价 `CMT-20261204-0003` / 回单 `RCPT-...-0003`，
     锁 V1 卖价 **10.023559**，有效期至 12:00，占用 `LIC-DAY-ONE`
     （容量 100 / 名额 1）风险 **98.5464**、名额 1/1。
   - 11:00 跳档：`2026-12-18` 与 `2027-01-15` 新版 V2 锚域均为 **99–121**、
     远期分别 110 / 108；K=90 新域无支持，K=121 为新高档锚。
   - 11:05 乙询新到期日 K=121（V2_NEW，价带 ask 0.34523，风险 8.4522）；
     11:08 确定报价尝试同时触发 `SLOT_FULL` 与 `RISK_BUDGET_EXHAUSTED`；
     11:09 改发带条件挂起 `CMT-20261204-0005` / 回单 `RCPT-...-0004`（不占用）。
   - 11:40 甲旧询价重问（回单 `RCPT-...-0005`）：找回首单与锁定价，剩余 1200 秒；
     当前 K=90 估值返回域外错误。
   - 12:00 甲报价到期 → `CMT-...-0003` EXPIRED、OCC-0002 RELEASED，名额/风险归还。
   - 12:05–12:06 终条 CLI 命令（新到期日 `2027-01-15` + 乙确认）→
     `CMT-20261204-0006` FILLED，版本 `SV-20270115-V2`，哈希校验通过。

## 常用 CLI 示例

```bash
# 按曲面版本+当时时间给价带（钉版本复算旧报价依据）
python3 -m desk.cli --store data/desk valuation band \
  --expiry 2026-12-18 --strike 90 --surface SV-20261218-V1 \
  --at 2026-12-04T11:01:00+08:00

# 翼外请求 -> 退出码 1 + 结构化 DomainError
python3 -m desk.cli --store data/desk valuation band \
  --expiry 2026-12-18 --strike 90 --at 2026-12-04T11:01:00+08:00

# 按承诺编号查版本（题面最后一个动作）
python3 -m desk.cli --store data/desk commitment version --id CMT-20261204-0006

# 第一次记账状态 / 事件流
python3 -m desk.cli --store data/desk commitment history --id CMT-20261204-0001

# 风险余额见底（只改余额）
python3 -m desk.cli --store data/desk risk set-balance --line LIC-EMPTY --remaining 0
```

## 设计说明

- **确定性时钟**：情景内所有动作时间由 `--at` / 服务参数显式给定，不依赖墙钟；
  报价有效期、到期释放、重问剩余秒数都可复算。
- **练习数据**：客户（甲/乙/丁）、客群（GRP_A/GRP_B/GRP_DRILL/GRP_DESK_DAY）、
  远期与波幅、风险额度均为脚本内置练习数据；数值公式透明可查。
- **无外部依赖**：仅用 Python 标准库；`run_demo.sh` 会先跑 `unittest` 再跑情景。
- 若环境无 `python3`，等价地可用 `python -m ...`。
