# M3 预注册：五臂 dev 对比（reasoning high）

> 状态：**已预注册，未开始**，2026-12-08。由 zhou 决定（“改成 high，推进 M3”）。
> 本文件在第一次 M3 运行开始前写死；运行开始后，任何改动都须重新注册，不得事后修改判定规则。
> 对应 `experiments/status.json` 的 `m3_preregistration` 块；loop 定义见 `experiments/rsi_improvement_plan_zh.md` §2、§5。
>
> **修正案 A（2026-12-08，第一次 M3 运行开始前，见 §9）**：G2 通过降级为“信号”（edge 声称等 G3 复现后再说）；补运行中断处理（重跑、不计入）；补臂间交错与运行时间记录；补 harness 诊断同步记录。M3 尚未开始跑，修正案在冻结前生效；一旦第一次运行开始，本文件即锁定。

## 1. 测什么

M3 回答唯一一个问题：**受治理的搜索（governed）在相同 proposer、相同预算下，是否比 greedy / iterative 对照产生更好的候选**。

- 演进对象是 harness（context 组装、文件 ranking、各类门禁、预算与重试策略），proposer（DeepSeek）固定不变。
- 闭环，无人在环。
- 收益如果存在，来自 harness；如果不存在，结论是“在此规模下未检测到 edge”，不是“没有 edge”、不是“RSI 不存在”。

## 2. 冻结配置（全部五臂相同）

| 项 | 值 |
|---|---|
| 代码版本 | `d933052` 的代码（本推送只改文档与配置，不改代码，推后 HEAD 的代码与之相同）。已用 blob SHA 对比：`experiments/*.py`、`tests/` 与仓库根目录的 `.py` 文件与 G1 代码版本 `9534bd5` 完全相同；两者之间不同的是 G1 证据文件（`artifacts/`、`logs/`、`experiments/results/`）、`experiments/status.json`、`.gitignore` 与 `scripts/supervise_g1_cfg.ps1` |
| 模型 | deepseek-flash |
| Scaffold | realfix-scaffold-v3 |
| Reasoning effort | **high**（2026-12-08 起为推荐配置；max 不再是推荐配置，见 `realfix_30_plan_v3_recommended.json`） |
| 单次输出上限 | 65536 |
| 每任务 token 预算 | 300000 |
| 每任务模型调用上限 | 12 |
| Seed | 1（记录用；DeepSeek seed 不可复现，不作为独立性来源） |
| Temperature | 0.0 |

## 3. 任务与臂

- 任务：6 道 dev 题——`sympy__sympy-13798`、`sphinx-doc__sphinx-9230`、`astropy__astropy-8707`、`pylint-dev__pylint-7080`、`matplotlib__matplotlib-25332`、`pytest-dev__pytest-7432`。
- 对照臂：`base`、`iterative`、`greedy`。
- 受治理臂：`fides_single_line`、`fides_full_archive`。
- 每臂 **≥3 次独立运行**（重复运行，不是不同 seed 值）。
- 运行顺序：五臂的重复运行**交错进行**（不把某一臂的三次集中在同一晚跑完）；每次运行记录开始时间（UTC），写入 run 日志（修正案 A）。

## 4. 判定规则（G2 判据原文，2026-12-05 M2 修订版）

受治理臂（`fides_single_line` 或 `fides_full_archive`）在 ≥3 次独立运行中的 resolved 均值，超过最佳对照臂（`base`、`iterative`、`greedy`）的均值 **≥1 题**，且：

- 各臂预算完全相同；
- 跨臂的 predictions 实际不同（字节完全相同的 predictions 不算信号，不算赢）；
- 至少有一题由受治理臂在多数（≥2/3）运行中解出，而没有任何对照臂在多数运行中解出该题；
- 受保护路径编辑或空补丁带来的“赢”不算。

G2 通过前不启动任何 G3 held-out 评估（no-waiver 规则不变）；已有的 held-out 运行是校准外基线数据，不是 G3 证据。

## 5. 裁决措辞（提前写死）

- 通过：按 §4 写明哪个受治理臂、均值差、多数题，以及证据位置。**通过只记为“信号”（signal），不是已证明的 edge**；edge 的声称须等 G3 held-out 复现后再做（修正案 A）。
- 未通过：措辞只能是 **“在此规模下未检测到 edge”**，不得写成“没有 edge”或“治理无效”。
- 规模限定：3×6 的设计只能排除大 edge；小 edge 需要更多任务或更多运行次数——那是另一次决策，不属于本次预注册。

## 6. 什么会使本次预注册作废

- 第一次 M3 运行开始后改动任何代码；
- 看到 M3 结果后在 dev 任务上做任何调优；
- 任何一臂用了不同的配置跑。

出现以上任一情况，须重新注册后再继续，并如实记录作废原因。

## 7. 证据位置（跑完后填写）

- 各臂 predictions：`artifacts/predictions/m3-<run-id>/`（待填）
- 官方评分：`logs/evaluation/m3-<run-id>/results.json`（待填）
- 汇总与裁决：`experiments/status.json` 的 `gates.G2`（待填）

## 8. 背景（为什么是 high）

G1 在同一代码 `9534bd5`、同一模型、同一 scaffold、同一 6 道题上：reasoning max 三次 1/6、2/6、2/6（均值 1.67/6，admissible 16/18），reasoning high 三次 3/6、2/6、3/6（均值 2.67/6，admissible 18/18）。机制：推理 token 计入每次调用的 65536 输出上限，max 把预算花在思考上（33 次响应里 8 次 `finish_reason=length`，无可用编辑），high 留出了编辑空间。证据：`experiments/results/g1-max-vs-high.json`、`status.json` 的 `gates.G1.why_met`（`d933052`）。

## 9. 修正案 A（2026-12-08，第一次 M3 运行开始前）

来源：2026-12-08 对本预注册的实验设计 review。M3 尚未开始运行，本修正案在冻结前生效；第一次运行开始后，本文件锁定，任何改动须重新注册。

1. **通过降级为“信号”**（改 §5）：G2 通过只记为“信号”，edge 的声称须等 G3 held-out 复现后再做。理由：6 道题、1 题即 16.7%，base 在 high 下三次是 3、2、3，单次波动就有 ±1 题；≥1 题的门槛约在噪声带内，通过≠证明有 edge。失败一侧的措辞（“在此规模下未检测到 edge”）不变。
2. **运行中断处理**（新增）：infra 失败（环境、沙箱、API 中断导致运行未完成）**重跑、不计入**；须记录失败原因、失败的 run-id 与重跑的 run-id。运行未完成不算一次独立运行，也不算未通过。
3. **臂间交错与时间记录**（改 §3）：五臂的重复运行交错进行，每次运行记录开始时间（UTC）。理由：若某一臂的三次集中在某晚、另一臂集中在另一晚，DeepSeek 侧的任何波动都会变成“臂间差异”。
4. **harness 诊断同步记录**（新增）：M3 运行期间同步记录每臂每任务的 harness 诊断——gold 行可见性（context 审计口径）、门禁/冒烟拒绝率、各臂候选数与 trace 差异，写入 run 证据目录。理由：ranking 信号与测试符号窗口（第二、三档）还没做，pylint/sphinx 目标文件排 40/81 名进不了 Top-8，matplotlib 的 gold 行不可见；若 M3 阴性，须先查诊断（是不是上下文层先把治理臂饿死了）再下结论。阴性结果的归因须引用诊断数据，不得只凭 resolved 数字。
