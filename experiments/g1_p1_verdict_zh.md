# P1 后 G1 重测裁决（HEAD 8ccf977，2026-12-07）

## 1. 前置条件

P1 离线权重验证（`experiments/ranking_weight_sim_zh.md`）结论：210 组权重中，最高 recall 的 `B6_P8_D0.9` 会丢掉一个原本可见的 gold 文件；能保住该文件的权重最多只比当前多 1 个文件；pylint `expand_modules.py` / sphinx `docfields.py` 在任何权重下都进不了 Top-8。按约定不改权重，直接在 `8ccf977`（P0 修复版、原权重 `B3_P2_D0.5`）上重跑 G1。

配置：base arm、deepseek-flash、reasoning-effort max、max-output-tokens 65536、token_budget 300000、model_call_budget 12、6 个 dev 任务、三次独立进程；官方 `eval_lf.py` LF wrapper 评分。运行目录 `artifacts/g1-p1-run/{logs,predictions,work,sandbox}`。

## 2. 结果

| 运行 | resolved | resolved ids | empty patch | infra / ambiguous / error | admissible |
|---|---:|---|---:|---|---:|
| r1 | 2/6 | astropy-8707, sympy-13798 | 1 (pytest-7432) | 0 / 0 / 0 | 5/6 (83.3%) |
| r2 | 1/6 | astropy-8707 | 1 (pytest-7432) | 0 / 0 / 0 | 5/6 (83.3%) |
| r3 | 1/6 | astropy-8707 | 1 (pytest-7432) | 0 / 0 / 0 | 5/6 (83.3%) |
| **均值** | **1.33/6** | — | 1/3 平均 | — | **83.3% (15/18)** |

判据：resolved 均值 ≥2/6 **且** admissible ≥90% → **G1 NOT_MET（两项均未达）**。

与旧 HEAD `0887c5b` 的 G1 样本对比：旧为 3/6、1/6、0/6，均值同为 1.33/6、admissible 同为 83.3%。新版本把分布改成 astropy 3/3、sympy 1/3，但门禁结论没有变化。

## 3. 根因（全部 18 次提交，补丁 100% 成功应用）

| 任务 | 三次表现 | 直接证据 | 归类 |
|---|---|---|---|
| pytest-7432 | 3/3 空补丁 | `resources.json`：`budget_exceeded=true`，总 token 315516 / 315514 / 315526，均超过 300000 上限；4–5 次调用中 completion 多次打满 65536；`model_patch=""` | **预算耗尽**：补全挤占 prompt 的累计 token，模型未产出补丁（用户此前警告的场景在真实 trace 中复现） |
| sphinx-9230 | 3/3 FAIL `test_info_field_list` | 补丁成功应用；gold `sphinx/util/docfields.py` 在当前权重下 rank 81、不在 Top-8（P1 审计） | **文件选择失败**：目标代码对模型不可见 |
| pylint-7080 | 3/3 FAIL `test_ignore_path_recursive_current_dir`（r1 另 2 个 PASS_TO_PASS 回归） | 补丁成功应用；gold `pylint/lint/expand_modules.py` rank 40、不在 Top-8 | **文件选择失败 + 回归** |
| matplotlib-25332 | 3/3 FAIL `test_complete[png]` | 补丁成功应用；gold `lib/matplotlib/cbook.py` 在 context 位置 6，但 0 行 gold 可见（P0 审计） | **行可见性失败**：文件在、编辑区域不在 |
| sympy-13798 | 1/3 resolved；2/3 FAIL `test_latex_basic` | gold `sympy/printing/latex.py` 有 19 行可见；成功那次与失败那次同一 context 形态 | **采样方差**：可见性已解决，生成仍不稳定 |
| astropy-8707 | 3/3 resolved | gold `astropy/io/fits/header.py` 8 行可见 | **阳性对照**：可见 → 可稳定解决 |

0 infra failure、0 ambiguous、0 error、18/18 patch applied → 不是 harness/CRLF/评分器问题；问题集中在 scaffold 的文件选择、行可见性、预算耗尽与生成方差。

## 4. 结论与下一步建议

- 上下文 bug 修复（P0）提升了截断诚实性与全局 gold 行可见性（20→24/76），但没有把 G1 门禁拉动；P1 证明仅调权重也无法在不牺牲已可见文件的前提下明显改善 recall。
- 真正需要动的是：① 预算耗尽（pytest-7432 的 300k 累计触顶，需在 scaffold 层控制 completion 或提前收尾）；② ranking 的语义/信号设计（当前 IDF+path bonus 无法把 rank 40/81 的目标拉进 Top-8）；③ 行可见性（文件进 context 但编辑区被截掉）。
- 这些都属于新的机制改动，超出本次“验证 + 重测”的范围；如需继续，建议按 ROI 先处理 ①（有明确 trace 证据且能直接恢复 1/6 admissible），再做 ②/③ 的离线仿真与 A/B。

## 5. 证据路径

- 运行日志：`artifacts/g1-p1-run/logs/g1-p1-r{1,2,3}.log`
- 官方评分：`logs/evaluation/g1-p1-r{1,2,3}-lf/results.json`
- 逐任务 sandbox 报告：`artifacts/g1-p1-run/sandbox/g1-p1-r{1,2,3}/<instance>/<hash>/logs/evaluation/.../report.json`
- 预算证据：`artifacts/g1-p1-run/work/g1-p1-r{1,2,3}/base/pytest-dev__pytest-7432/resources.json`
- 状态落库：`experiments/status.json` 的 `g1_p1_rerun`
