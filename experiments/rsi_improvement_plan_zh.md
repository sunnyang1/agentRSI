# agentRSI 改进方案：以 RSI 新闻为镜

> 状态：提案，2026-12-07。只定方向与验收标准，**不改任何代码**；各修复步骤实施前另行确认。
> 代码版本：`735adfd0d`（main HEAD）。G1 现状：`8ccf977` 上重测均值 resolved 1.33/6、admissible 83.3%，两项判据均未达标（见 `experiments/g1_p1_verdict_zh.md`）。

## 1. 背景：新闻说了什么

- Altman 转述 Hassabis：DeepMind 已放弃 RSI，因为不这样做也能取得大量成果。
- DeepMind 新任负责人 Kavukcuoglu（2026-11-29，FT）：正是 RSI 解释了 Gemini 4 的能力跃升和更快发布。
- 查对后两者不是同一个 RSI：Kavukcuoglu 讲的是**有人在环里的 AI 辅助工程**，不是闭环；Google 自家 Argon 安全报告里的加速数据也被自家团队称为“统计上不显著”，归因于组织投入和算力。
- 唯一被找到的真循环 Dream-RSI：改的是**搜索 harness，base agent 原封不动**。

新闻暴露的三个问题，正是 agentRSI 自己的问题：loop 的定义各说各话；加速的统计口径站不住；以及——唯一可信的循环收益来自 harness 而不是 agent。

## 2. Loop 定义（写死，不再留口子）

agentRSI 测试的 loop 定义如下，M3 裁决沿用同一定义：

- **演进对象是 harness**：context 组装、文件 ranking、各类门禁（语法、适用性、smoke）、预算与重试策略。Proposer（DeepSeek）固定不变。
- **闭环**：无人在环。人在环的 AI 辅助工程是另一个命题，不属于本项目的验证范围。
- **声称的收益**：受治理的搜索在相同 proposer、相同预算下，比 greedy / iterative 对照产生更好的候选（resolved 更高，或同等 resolved 下 admissible 更高）。

这个定义与 Dream-RSI 的模式一致：收益如果存在，来自 harness；如果不存在，结论是“闭环受治理搜索在此规模下无可检测 edge”，而不是“RSI 不存在”。

## 3. 测量分层：harness 要有自己的记分板

此前所有问题都混在 G1 的 resolved 均值里，分不清是谁的错。以下指标升格为 harness 的正式记分板，每个修复先过自己那层的离线关，再进 G1：

| 层 | 指标 | 当前值 | 工具 |
|---|---|---:|---|
| 可见性 | gold 行 ≥1 行可见 | 24/76（31.58%） | `experiments/context_visibility_audit.py` |
| 文件选择 | Top-8 recall | 48/76 | `experiments/ranking_weight_simulation.py` |
| 候选质量 | admissible 率（G1 3×6） | 83.3% | G1 重测 |
| 门禁 | 格式/语法门禁拒绝率 | pytest-7432：14 候选 8 语法拒、6 无输出 | `trace.json` / `resources.json` |

G1 仍是最终裁决，但不再是唯一的测量手段。离线关不过的修复不进 G1。

## 4. 修复分层（顺序与验收标准）

顺序按 ROI：预算自适应 → ranking 新信号 → 测试符号窗口 → 生成方差。每档验证过了再进下一档。

### 4.1 预算 / 重试自适应（先做）

问题：pytest-7432 三次均空补丁。14 个候选中 6 个无输出（`finish_reason=length`，推理 129k–256k 字符吃满输出预算），8 个语法错误；三次累计 token 均超 300k 上限（约 315.5k）。重试是盲目的：每次调用都用同样的 `reasoning-effort max` + 65,536 输出，失败模式重复出现。

改动：

- `length` 收尾或无输出被拒后，下一轮自动降推理档位（max → high → low），把输出预算留给编辑 JSON 本身；第一次尝试保持原样，完整推理不受影响。
- 加最低剩余预算门槛：剩余不够一次有用尝试时停止，不让最后一叫注定截断。
- 风险提示：降档能不能真的减少推理 token，需在 dev 跑里看 trace 验证（completion token 与 reasoning 长度都有记录）；若 high/low 与 max 花费相当，此杠杆为假，需换方案。

验收：pytest-7432 单任务产出非空 admissible 补丁，总 token ≤ 300k。验收不过不进 G1。

能修什么、修不了什么：此档恢复 admissible（83.3% → 有望 100%），但 pytest 的 gold 行 291 仍不可见，补丁出来了也可能改错地方，resolved 不一定动。

### 4.2 Ranking 新信号

问题：P1 已证明调权重没用。210 组权重仿真：最好一组 Top-8 recall 48/76 → 56/76，但会丢掉 sphinx-7462 的一个原本可见文件；能保住该文件的权重最多 49/76；两个指定目标在任何权重下都进不了 Top-8（expand_modules.py 最好 rank 22，docfields.py 最好 rank 74）。瓶颈是信号本身，不是权重。

改动方向（先离线验证，不直接进 runner）：

- 让“定义了 issue 点名符号的文件”（def / class 位置）压过“只提到它的文件”。
- 加 FAIL_TO_PASS 测试文件的 import 指向作为信号。

验收：同一 60 任务 gold 数据上 Top-8 recall 提升，且不丢已可见文件。

### 4.3 测试符号窗口

问题：matplotlib-25332 的 gold 文件 `cbook.py` 在 context 位置 6，但 0 行 gold 可见；三次失败各不相同（Grouper 缺 `_joined`、图像 RMS 6.188、pickle 遇到 weakref），说明模型每次都在不同层乱猜。当前 ±10 行窗口只认 problem statement 的词，词没命中 gold 附近就不开窗。

改动方向：用 FAIL_TO_PASS 的测试名与断言文本作为窗口中心信号。

验收：可见性审计的 gold 行可见数提升。

### 4.4 生成方差（最后）

问题：sympy-13798 文件与 19 行 gold 都可见，仍只有 1/3 resolved（r2/r3 栽在同一个 `test_latex_basic` 断言）。这是 base 臂“第一个 admissible 就停”的设计代价。

注意：想修这一档得动治理规则本身（例如多个 admissible 候选里投票选），这是 M2 的设计决策，不是 bug 修复，放最后。

## 5. M3 收紧：Argon 的教训直接用上

- **预注册**：对照（governed vs greedy / iterative）、同 proposer、同预算、同 SHA、运行次数、判定规则，跑之前写死。
- **统计口径**：当前 3×6 的设计只能排除大 edge，小 edge 测不出来。裁决措辞只能是“在此规模下未检测到 edge”，不是“没有 edge”。若要测小 edge，得加任务或加运行次数——M3 设计时定。
- **定义引用**：裁决引用第 2 节的 loop 定义，不引用“RSI”这个裸词。

## 6. 结果叙事：提前写好退路

如果 M3 最终无 edge，贡献转为“治理提供安全而不损失能力”（已在 M0–M6 完成路径中）。闭环 RSI 没 edge 本身就是一个关于闭环的发现，不是实验失败。此结论现在写下，免得到时候现编。

## 7. 待定决策

- M3 规模：维持 3×6（接受“只能排除大 edge”），还是加任务/运行次数去测小 edge？
- 4.1–4.4 各档的实施确认（按 §4 顺序逐档确认，不打包批准）。

## 8. 证据索引

- 新闻背景：本方案第 1 节（Altman 转述 Hassabis；Kavukcuoglu 2026-11-29 FT；Argon 安全报告；Dream-RSI）。
- G1 重测裁决与根因：`experiments/g1_p1_verdict_zh.md`、`experiments/g1_p1_failure_logs_zh.md`、`experiments/status.json` 的 `g1_p1_rerun` 块。
- 可见性审计：`experiments/context_visibility_audit_zh.md`（§7 为 P0 复测）。
- Ranking 仿真：`experiments/ranking_weight_sim_zh.md`、`experiments/ranking_weight_simulation.py`、`experiments/ranking_weight_render_check.py`。
- 原始证据：`artifacts/g1-p1-evidence/g1-p1-evidence.tar.gz`。
