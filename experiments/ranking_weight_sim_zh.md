# P1：离线 ranking 权重验证（2026-12-06/07）

## 1. 判据与方法

用户判据：权重改动必须在 60 任务上明显提高 Top-8 recall，**最好**把 pylint `expand_modules.py` 与 sphinx `docfields.py` 拉进 Top-8，**且不能丢掉已经可见的 gold 文件**；否则按约定直接在 `8ccf977` 上跑 G1。

- HEAD：`8ccf97786ee31edc703311c9e5fd6b313bd781b7`；基线审计：`artifacts/context-visibility-audit-p0/report.json`（P0 修复后，76 个 gold 文件）。
- 60 任务（6 dev + 24 held-out + 30 extension）；ground truth 为官方 SWE-bench gold patch 的 hunk / `+` 行号。
- 权重网格：backtick 倍率 `B ∈ {1,2,3,4,6,8}`、path bonus `P ∈ {0,1,2,3,4,6,8}`、DF 阈值 `D ∈ {0.3,0.5,0.7,0.9,1.0}`，共 210 组；当前权重为 `B3_P2_D0.5`。
- 阶段 1（离线仿真）：对每个任务只做一次 git grep 缓存，重放 `_rank_code_by_relevance`，按 `context()` 的真实候选顺序（mentioned → metadata → code → other → prose）计算 gold 文件是否落在前 8 位。无 LLM、无补丁应用、无 context 渲染。
- 阶段 2（真实渲染）：对最优权重用真实 `context(numbered=True)` 重渲染 60 任务并统计 gold 行可见性，避免把“文件进 Top-8”误当成“行可见”。

## 2. 阶段 1 结果

| 配置 | gold 文件进 Top-8 | 有命中任务 | 原可见文件保留 | 原 present 保留 | 两个目标进 Top-8 |
|---|---:|---:|---:|---:|---:|
| 当前 `B3_P2_D0.5` | 48/76 | 43/60 | 23 | 47 | 0/2 |
| 最优 `B6_P8_D0.9` / `B6_P8_D1` | **56/76** | 50/60 | 23 | 47 | 0/2 |
| `B8_P8_D0.9` | 55/76 | 49/60 | 23 | 47 | 0/2 |
| `B4_P8_D0.3` | 54/76 | 49/60 | 23 | 46 | 0/2 |

salient facts：

- `B6_P8_*` 系列把检索召回提高 8 个文件，但 sphinx-7462 的 `sphinx/domains/python.py` 被挤出 Top-8；该文件在原审计中可见 16 个 hunk 行。
- 在所有 210 组权重中，能保住该文件的组合只有 `B2_P4`(49)、`B1_P4`(48)、`B3_P2`(48，当前)、`B4_P1`(47)、`B3_P1`(46)、`B3_P0`(44)；最高只比当前多 1 个文件，谈不上“明显拉起来”。
- 两个指定目标没有任何一组进入 Top-8：pylint `expand_modules.py` 最好 rank 22（当前 40），sphinx `docfields.py` 最好 rank 74（当前 81）。

## 3. 阶段 2 真实渲染（`B6_P8_D0.9`）

| 指标 | 当前权重 P0 | `B6_P8_D0.9` | 变化 |
|---|---:|---:|---:|
| gold 文件进 context | 48/76 | 55/76 | +7 |
| ≥1 行 gold 可见 | 24/76 | 27/76 | +3 |
| 有可见行的任务 | 23/60 | 26/60 | +3 |
| 所有 hunk 可见 | 16/76 | 19/76 | +3 |

但：`sphinx-doc__sphinx-7462 / sphinx/domains/python.py` 从 16 行可见变成不在 context 中，**违反“不丢已经可见的”硬条件**。仿真与真实渲染在个别任务上有 1～2 个文件的偏差（真实渲染会跳过不可读/超大 blob），以真实渲染为准。

G1 六任务没有因权重变化获得任何新增可见 gold 文件：sympy-13798（19 行）和 astropy-8707（8 行）保持原样；sphinx-9230、pylint-7080 仍缺席；matplotlib-25332、pytest-7432 仍是“文件进 context 但目标行不可见”。

## 4. 裁决

**没有找到满足判据的权重**：全局 recall 能明显提升（→55/76）但会丢掉一个已可见文件；保住该文件的权重最多只提升到 49/76；两个指定目标在任何权重下都进不了 Top-8。按用户约定，不做权重改动，直接在 `8ccf977`（当前权重）上执行 G1 重测。

## 5. 证据路径

- 阶段 1 脚本：`experiments/ranking_weight_simulation.py`；报告：`artifacts/ranking-weight-sim/report.json`、日志 `run.log`
- 阶段 2 脚本：`experiments/ranking_weight_render_check.py`；报告：`artifacts/ranking-weight-render/B6_P8_D0.9/report.json`、日志 `run.log`
- 静态检查：两个脚本 ruff clean；阶段 1 当前权重与审计文件位置逐项对齐（sympy pos2、pytest pos3）
- 全程无 LLM 调用、无模型配置或预算变更、无代码版本变更。
