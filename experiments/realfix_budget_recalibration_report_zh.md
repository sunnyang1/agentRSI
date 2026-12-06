# RealFix 输出预算与推理档位校准报告（dev + held-out）

生成日期：2026-12-05　|　仓库 HEAD：见 `git log -1`（本报告经多次 commit，引用时以 run-id 与文件路径为准）
适用对象：SWE-bench Verified，deepseek-flash，base arm，scaffold `realfix-scaffold-v3`

---

## 0. 一句话结论

把每任务 token 预算从 **50k → 300k**、单次输出上限 **32768 → 65536** 并将推理档位提到 **max** 后，50k 下的输出截断基本消除；但在**全部工程修复后的同一代码版本**上，三次独立 dev 采样为 **1/6、2/6、1/6（均值 1.33/6≈22.2%）**，仅 astropy 3/3 稳定。此前单次 **4/6**、held-out **11/24** 属校准外基线，不能作为能力点估计。按均值口径 G1（≥2/6 且 admissible ≥90%）在当前修复后代码上**未达标**；当前主要瓶颈已从输出截断转为**采样方差**。扩样 30 个 held-out 任务解出 10 个（重评后可判定 10/27）；7 个 ambiguous 全部为模型补丁问题——6 个语义破坏，另 1 个（pylint-4661）在装好 appdirs 重评后确认为候选 monkeypatch bug，已无环境问题（见 §4.3）。

---

## 1. 配置与追溯

### 1.1 冻结基线（plan v3）
- plan：`experiments/realfix_30_plan_v3.json`
- token_budget=50000，model_call_budget=12
- `max_output_tokens_per_call=32768`，`reasoning_effort=low`，temperature=0.0，top_p=1.0
- CLI 强制：`--max-output-tokens 32768 --reasoning-effort low`
- boundary 原文：**"Configuration plus six-task base dev calibration only. No five-arm dev run, no held-out run, no comparison or significance result under this plan."**

### 1.2 放开预算变体（本次实验）
- plan：`experiments/realfix_30_plan_v3_unbounded.json`（冻结 v3 未改动）
- token_budget=**300000**，model_call_budget=12
- `max_output_tokens_per_call=**65536**`
- CLI 强制：`--max-output-tokens 65536 --reasoning-effort {low|high|max}`
- ⚠️ 该变体及其全部结果**不属于冻结 recalibration**；held-out 复核亦越出 v3 的 boundary（见 §6）。

### 1.2b 推荐配置（汇报用，非冻结）
- plan：`experiments/realfix_30_plan_v3_recommended.json`
- 在 unbounded 变体基础上明确 status/boundary 与证据索引，参数不变：max + 300k + 65536
- 不修改冻结 v3；仅作为"对外汇报该用哪套配置"的单一引用点

### 1.3 生效证据
每次生成的 `<work_dir>/base/client.json` 均记录实际解码参数（temperature=0.0, top_p=1.0, max_output_tokens_per_call=65536, reasoning_effort=对应档位），已逐次核对；所有档位 seed=1、base arm、同一 manifest、同一 repository cache。

### 1.4 评分方法
- 官方 SWE-bench Verified harness：`scripts/eval_predictions.py`
- 通过 `logs/recalib3/eval_lf.py` wrapper 强制 LF 换行，规避 Windows CRLF 导致的假失败（检查脚本路径写回 eval.sh）
- 所有结果 infra_failure=0，评分可信

---

## 2. 预算截断的根因证据

`UsageLedger.next_max_tokens()` 取 `min(请求上限, 剩余 token_budget)`；而 `--max-output-tokens` 帮助文本明确："reasoning tokens count toward it when thinking is on"。

实测 completion_tokens（300k 档）：

| 任务 | completion_tokens | 是否超旧 32768 上限 |
|---|---:|---|
| sphinx-doc__sphinx-9230 | 59064 | ✅ |
| pytest-dev__pytest-7432 | 64319 | ✅ |
| matplotlib__matplotlib-25332 | 47357 | ✅ |
| astropy__astropy-8707 | 38752 | ✅ |

四个任务的思考+输出量均超过旧上限，在 50k 配置下被截断为空补丁或残缺补丁。放开预算后 dev 空补丁从 4（max 档）降为 0。

---

## 3. dev 因子矩阵（6 任务，官方评分）

resolved 数（分母均为 6）：

| reasoning \ 预算 | 50k（冻结） | 300k（放开） |
|---|---|---|
| **low** | 1（pytest） | 1（astropy） |
| **high** | 1（astropy，空 1） | 2（astropy, matplotlib） |
| **max** | 1（astropy，空 4） | **4**（astropy, matplotlib, pylint, sympy） |

结论：预算与推理档位存在**交互效应**——单放开预算对 low 无效（仍 1/6），单提推理档位在 50k 下也全为 1/6 且空补丁激增；该次因子实验里 **max + 300k** 得到 4/6，但这是单次采样，后续修复后同代码三次采样均值仅 1.33/6（见 §5.5c）。

完整结果路径（dev）：

| 配置 | results.json | predictions |
|---|---|---|
| low / 50k | `logs/evaluation/recalib2-base-49267fab-lf/results.json` | `artifacts/predictions/recalib2-base-20261204/base.jsonl` |
| high / 50k | `logs/evaluation/recalib-high-base-20261205-lf/results.json` | `artifacts/predictions/recalib-high-base-20261205/base.jsonl` |
| max / 50k | `logs/evaluation/recalib-max-base-20261205-lf/results.json` | `artifacts/predictions/recalib-max-base-20261205/base.jsonl` |
| low / 300k | `logs/evaluation/recalib-unbounded-low-20261205-lf/results.json` | `artifacts/predictions/recalib-unbounded-low-20261205/base.jsonl` |
| high / 300k | `logs/evaluation/recalib-unbounded-high-20261205-lf/results.json` | `artifacts/predictions/recalib-unbounded-high-20261205/base.jsonl` |
| **max / 300k** | `logs/evaluation/recalib-unbounded-max-20261205-lf/results.json` | `artifacts/predictions/recalib-unbounded-max-20261205/base.jsonl` |

生成耗时（300k 档）：low 8.5 min / high 11.6 min / max 20 min。

---

## 4. held-out 独立复核（24 任务，最优配置 max + 300k）

- results：`logs/evaluation/heldout-max-300k-20261205-lf/results.json`
- predictions：`artifacts/predictions/heldout-max-300k-20261205/base.jsonl`（24 条，无重复无遗漏）
- **resolved 11/24 = 45.8%**，empty 1（pytest-7982），completed 23，infra 0，ambiguous 2（psf__requests-1142、scikit-learn__scikit-learn-11578）

resolved 的任务：astropy-13453、astropy-7671、django-11880、django-13809、matplotlib-24570、xarray-3677、xarray-4356、pytest-5631、scikit-learn-13779、sympy-17318、sympy-18211。

### 4.1 泛化结论

| 数据集 | resolved | 比率 |
|---|---:|---:|
| dev（6） | 4/6（单次采样） | 66.7%；修复后三次均值 1.33/6，见 §5.5c |
| held-out（24） | 11/24 | 45.8%（单次采样） |
| held-out 扩样（30） | 10/30 | 33.3%（单次采样）；可判定 10/26 = 38.5%，见 §4.3 |
| 合并 held-out（54） | 21/54 | 38.9%；可判定 21/49 = 42.9% |

该 4/6、11/24 与 10/30 都是单次采样；修复后同代码三次采样均值仅 **1.33/6**，不能据此声称稳定泛化或 G1 达标（见 §5.5c）。"更可信"的 45.8% 在扩样后回落到 33.3%，两批合并可判定重评后 42.0%（原 42.9%），不支持"稳定泛化 46–50%"的旧说法。

### 4.2 held-out 生成中的工程障碍（均已排除，非模型/评分问题）

1. Windows CRLF 污染 instance-id 列表 → `tr -d '\r'` 清理。
2. django-11880 首次 `git grep` 偶发超时 120s（实测仅 5s，负载争用）→ 重跑即过。
3. psf/requests lazy-fetch 502 → `git fetch` 补齐 blob 后通过。
4. runner 不支持续跑（每次覆盖 partial）→ 分 3 批生成后合并，校验 24 条无重复无遗漏。

### 4.3 扩样 30 任务与 ambiguous 逐个分类（2026-12-05）

- results：`logs/evaluation/extension30-max-300k-20261205-lf/results.json`
- predictions：`artifacts/predictions/extension30-max-300k-20261205/base.jsonl`（30 条）
- 运行日志：`logs/extension30/`（`generate.log`、`eval.log`）
- **resolved 10/30 = 33.3%**，empty 3（psf__requests-1724、psf__requests-6028、sympy__sympy-20916），infra 0，ambiguous 7

resolved 的任务：astropy-7166、django-13112、django-13820、django-16032、matplotlib-24149、pylint-6903、pytest-5809、scikit-learn-10844、scikit-learn-14141、sympy-20801。

7 个 ambiguous 按 `test_output.txt` + `patch.diff` 逐个分类（证据在 `logs/evaluation/extension30-max-300k-20261205-lf/deepseek-flash/<instance>/`）：

| 任务 | harness 标签 | 实际原因 | 归类 |
|---|---|---|---|
| sklearn-26323 | no_tests_collected | 补丁给 `ColumnTransformer` 加 `metaclass=_Fix`，import 即 metaclass 冲突 | 模型导致 |
| astropy-13398 | no_tests_collected | 补丁重复注册 ITRS→ITRS transform（`already exists`） | 模型导致 |
| xarray-3305 | no_tests_collected | 补丁新增 `DataWithCoords` 子类未定义 `__slots__`，收集测试即报错 | 模型导致 |
| pytest-10356 | no_tests_collected | FAIL_TO_PASS `test_mark_mro` 断言失败 | 模型导致 |
| pytest-5787 | no_tests_collected | FAIL_TO_PASS `test_chained_exceptions`（两变体）断言失败 | 模型导致 |
| pylint-8898 | missing_module | FAIL_TO_PASS `test_csv_regex_error` 断言失败（`_distutils_hack` 只是启动噪音） | 模型导致 |
| pylint-4661 | missing_module | 测试模块 import 的 `appdirs` 容器里没有，测试无法收集 | 环境问题 → **重评后改判模型问题**（见下） |

- **可判定样本（重评前）**：30 − 3 空补丁 − 1 环境问题 = **26**，可判定通过率 **10/26 = 38.5%**（不是 10/23）。两批 held-out 合并可判定 **21/49 = 42.9%**。
- **pylint-4661 重评（2026-12-06，环境 ambiguous 关闭）**：在隔离临时 dataset 的 `eval_script` 中于 `pip install -e .` 后注入 `pip install appdirs`，原 predictions 逐字复用，用 `eval_lf.py`（LF wrapper）以独立 run-id `pylint4661-appdirs-rescore` 重跑。结果：`appdirs-1.4.4` 装好、测试正常收集（51 项，50 pass / 1 fail）、`ambiguous=0 / infra=0 / error=0`、`patch_successfully_applied=true`。但 FAIL_TO_PASS `test_pylint_home` 仍失败，**失败性质改变**：从 `ModuleNotFoundError: appdirs`（环境）变为 `IsADirectoryError: '/root/.cache/pylint'`。根因是候选通过 monkeypatch `os.path.join` 把 `.pylint.d` 重定向到 cache dir，这个全局挂钩泄漏进测试自身的 `reload(config)` 路径设置——设置了 `PYLINTHOME` 临时路径后，被挂钩的 `join` 仍解析到 cache dir，`os.remove(pylintd)` 于是删目录报错。gold patch 则是干净地改 `pylint/config/__init__.py`（`PYLINT_HOME = appdirs.user_cache_dir('pylint')`）并在 `setup.cfg` 声明依赖。**结论**：这是候选构造问题，不是环境问题；7 个扩样 ambiguous 现全部为模型导致，0 个环境导致。
- **可判定样本（重评后口径）**：环境问题归零，extension = 30 − 3 空补丁 − 0 = **27**，可判定通过率 **10/27 = 37.0%**；两批合并 **21/50 = 42.0%**。resolved 计数不变（该候选仍失败）。证据：`logs/evaluation/pylint4661-appdirs-rescore/`；准备脚本 `artifacts/pylint4661_rescore_prep.py`。
- 第一批 held-out 的 2 个 ambiguous 同样是模型导致：psf__requests-1142（补丁 `IndentationError`）、scikit-learn__scikit-learn-11578（补丁 `SyntaxError`），均在 `ast.parse` 门禁合入之前生成。
- **门禁缺口**：`ast.parse` 门禁只拦得住语法错误；扩样这批的破坏全是语义层面的（metaclass 冲突、重复注册、缺 `__slots__`、逻辑错误）。后续应在提交前加冒烟检查（import 改动模块 / 跑受影响测试文件），否则语义破坏的补丁仍会照常进入评分。

---

## 5. 判断修正记录（过程透明）

| 阶段 | 曾持有的判断 | 反证 | 修正 |
|---|---|---|---|
| 1 | "resolved 瓶颈是生成质量，上下文/预算是死路" | 同样 max reasoning、仅放开预算：1/6 → 4/6 | 瓶颈是输出预算截断 |
| 2 | "增益全来自预算，max 多余" | low 档放开预算仍 1/6 | 增益来自 max reasoning + 预算的组合 |

---

## 5.5 工程 BUG 修复（commit 8387dc2，均在 held-out 中被实证触发）

| BUG | 触发现场 | 修复 | 验证 |
|---|---|---|---|
| runner 无续跑 | django-11880 超时中断后重跑覆盖已完成的 4 条 | 新增 `--resume`，读取 `.partial` 跳过已完成 ID 并追加；正式 predictions 仍禁止覆盖 | `test_resume_appends_and_skips_completed_ids` |
| CRLF 污染 ID | 首次 held-out 启动即 `unselected instance IDs` | 入口对每个 ID `strip()` | `test_instance_ids_with_trailing_cr_are_normalised` |
| git grep 超时 | django 大仓库单 term 120s 超时终止整批 | 默认 300s；单 term 超时降级为空集 | `test_grep_timeout_degrades_to_no_matches` |
| lazy-fetch 502 | psf/requests 缺失 blob 拉取失败 | `_read_blob` 最多重试 3 次 | `test_read_blob_retries_transient_lazy_fetch_failure` |
| 截断编辑产出断裂补丁 | pytest-7432 原始输出 `{"new":"    if ("}` 结构合法但内容半行 | `build_patch` 在完整文件上 `ast.parse`，拒绝后由 runner 反馈重试 | 真实任务端到端验证被拦截 + 2 个单测 |

关键判断修正：此前建议"改 scaffold 为结构化编辑"的前提是错的——scaffold v3 **本来就是** JSON 结构化编辑，全部非空补丁都经 `build_patch` 生成。真正缺陷是**缺完整性校验**，让半行代码被忠实应用。

已知限制（非 BUG）：max reasoning 可能耗尽 65536 completion 而使 content 为空（held-out 的 pytest-7982，`finish_reason=length`），属配置权衡。

### 5.5b ★修复后对照重跑：4/6 不可复现（决定性发现）

用完全相同配置（max + 300k）+ 全部工程修复重跑 6 dev：`recalib-hardened-20261205-lf/results.json` **resolved 仅 1/6**（astropy），empty 0，infra 0。与原 4/6 相比 6 个补丁**全部不同**。

- 语法门禁未触发（该次 pytest-7432 没产出截断的 `if (`），说明不是修复引入回归。
- 未 resolved 任务产出的是**语法合法但语义错误**的补丁：matplotlib 用 `_WeakrefModule` proxy hack、pylint 靠 `sys._getframe` 猜 linter 状态、pytest 用 `exec(compile(...))` 抛异常。它们能通过 `ast.parse` 但通不过测试。
- **结论修正**：原报告的 4/6 是**单次采样的乐观值**；模型在 max reasoning 下输出高度不稳定，真实 resolved 分布远低于点估计。任何基于单次运行的 resolved 数字（1/6、4/6、11/24）都不应被当作配置能力的稳定度量。
- 对后续的含义：预算梯度（#16）与扩样（#17）若只跑单次仍无法消除采样方差；应优先做**同配置重复采样**以估计分布，或改用固定 prompt/更低温度之外的确定性手段。temperature 已固定 0.0，但 seed 随 generation 变化、推理路径仍随机。

#### 5.5c 修复后代码上的三次采样实测分布（最终裁决）

为避免跨代码版本混样，原先的 `orig-max300k`（4/6，生成于 `8387dc2` 工程修复之前）不再作为 G1 样本；改为在修复后代码上补做第三次运行 `hardened-r3`。

| 运行 | resolved | 命中任务 | empty | 证据 |
|---|---|---|---|---|
| hardened-r1 | 1/6 | astropy | 0 | `logs/evaluation/recalib-hardened-20261205-lf/results.json` |
| hardened-r2 | 2/6 | astropy, pylint | 1 | `logs/evaluation/recalib-hardened-r2-20261205-lf/results.json` |
| hardened-r3 | 1/6 | astropy | 0 | `logs/evaluation/recalib-hardened-r3-20261205-lf/results.json` |

- **均值 1.33/6 = 22.2%**；并集 2 个任务，交集仅 astropy（3/3 稳定）。
- 单任务稳定度：astropy 3/3、pylint 1/3、matplotlib 0/3、sympy 0/3、sphinx 0/3、pytest 0/3。
- **最终结论**：max+300k 相对 50k 的**可确定增益是消除输出截断**（r1/r3 空补丁为 0，r2 为 1），但 **resolved 增益未在同代码版本上稳定复现**。对外报告应使用"三次均值 1.33/6，稳定可解任务仅 astropy"，不得引用 4/6 或 11/24 作为能力点估计。
- G1 门槛（均值 ≥2/6 且 admissible ≥90%）判定：admissible 6/6、5/6、6/6 均值 94.4% 达标；resolved 均值 1.33/6 **未达标**。因此当前代码版本下 G1 为 `not_met`。

#### 5.5d seed 确定性诊断（结论：方差不可通过 seed 消除）

runner 向 DeepSeek 传 `seed`（plan `common.seed`，生成时 `seed + generation - 1`），但响应不回显。用 seed=2 完整重跑 6 dev（`recalib-seed2-20261205`），与当时的三次 seed=1 运行（`orig-max300k`、`hardened-r1`、`hardened-r2`）逐任务比对补丁：

- 6 个任务中 **0 个整套匹配**任何一次 seed=1 运行（仅 pytest-7432 偶然与其中一次相同）。
- 解码配置经 client.json 核对三次 seed=1 运行完全一致（model/scaffold/seed=1/temperature=0/max/65536），方差非配置差异所致。
- **结论**：DeepSeek 的 `seed` 参数在本脚手架中不提供可复现性；报告必须基于多次采样均值，不能通过固定 seed 得到确定性结果。该次运行未评分（已知分布结论不依赖其 resolved 数）。

#### 5.5e 提交前冒烟检查（import 检查 + base 测试，L2）

`ast.parse` 门禁只拦语法错误，但 §4.3 证实扩样 ambiguous 里 6/7 是语义破坏（metaclass 冲突、重复注册、缺 `__slots__`），且 dev 失败的补丁同样是语法合法、语义错误。新增提交前冒烟检查（`experiments/realfix_smoke.py`，`realfix-smoke-check-v3`），分两段做 base-vs-patched 对比，容器执行在镜像自带的 `/testbed` 里进行（见下文 v3）：**第一段 import 检查**——对改动的每个 Python 模块先在 base commit 上 import、再在补丁应用后 import，只当模块在 base 能 import、补丁后不能 import 时才拒绝；**第二段 base 测试**——跑覆盖改动模块的测试文件（精确候选优先：常规路径与按模块名精确匹配的文件在前，泛化 grep 命中只作补充，每候选最多 4 个文件），只当某测试在 base 通过、补丁后失败时才拒绝。任一段里 base 本身失败（import 失败、测试失败、无可用测试、无测试文件、超时或容器故障）都判 inconclusive、放行补丁，绝不因环境问题（例如缺第三方依赖）或 flaky 测试缩小 score set。不应用测试补丁、不跑官方评分，因此无测试信号泄漏。补丁在进入检查前先统一为 LF 行尾——P0 发现全部 50 个 patch.diff 都带 CR，3 个 held-out 任务因此从未被测到；冒烟检查不得复现同一故障。检查结果按段记入 trace.json 的 `patch_pipeline.smoke_stats`（import_* / test_*），另有耗时字段 total_seconds / import_seconds / test_seconds。

**为什么是两段（P0 信号质量分析）**：用已有的 54 个 held-out 任务做标注集（见 `p0-verifier-analysis.md`，无新实验），语法门禁拦 3/29 个未解任务、只做 import 检查拦 6/29、import + base 测试拦 **12/29（41%）**，且在 21 个已解任务上**零误杀**；多拦的 6 个全是真实的 PASS_TO_PASS 回归（例如 requests-2317、sphinx-8056、astropy-13579）。天花板是 17/29（59%）任何执行前检查都拦不住——纯逻辑错的补丁，现有测试全过，只能靠 FAIL_TO_PASS 测试区分。因此冒烟检查的上限是把 12/29 个失败变成重试机会，实际解出增益取决于未测量的重试成功率，不可从本分析引申解题数字。

配套改动：base 臂不再只做一次生成——在 `model_call_budget` 内重试，直到首个 admissible 候选出现才停止；首个候选即 admissible 时仍只花一次 model call。重试只发生在执行前拒绝（语法门禁、适用性门禁、冒烟检查），base 仍不接收测试反馈。重试消耗已有的 `model_call_budget` / `token_budget`，各臂预算口径不变。

**v3——真实容器验证后的三层修正**：2026-12-05 zhou 在自己机器上用 pytest-7432 实测（推荐配置，Windows 主机直调 sandbox adapter；WSL 被安全规则拦截）：字面验收通过（smoke_check=v2，import_checked=1、test_checked=1，单次 smoke 4.31 秒），但实质验收不通过——两段都是 inconclusive，无判别力。定位出三个叠加的根因，全部在 v3 中修掉：**根因一，测试发现**——`_is_test_path` 只认 test/tests 目录段，pytest 自身的 `testing/` 目录被过滤，`testing/test_skipping.py` 明明引用 `_pytest.skipping` 却被丢掉，导致 test_files=[]；现改为按测试文件名识别（`test_*.py` / `*_test.py` / `test.py`），覆盖 `testing/` 布局且不误收 `testing/python/fixtures.py` 之类辅助模块；候选排序改为精确优先（常规路径与按模块名精确匹配在前），精确候选存在时不再混入泛化 grep 噪声（曾把 `testing/test_skipping.py` 挤出 4 个名额的 `example_scripts/` 之类），每候选仍最多 4 个文件。**根因二，容器 Python 环境**——容器默认 `python` 是 `/opt/miniconda3/bin/python`，没有安装 pytest，真正的测试环境在 `bash -lc` 激活的 `testbed` conda 环境（`/opt/miniconda3/envs/testbed/bin/python`）；此前把“`_pytest.skipping` 在 base 上 import 失败”当成 base 环境问题是误判，换正确解释器后 import 阶段直接通过；现所有容器命令都走 `bash -lc`。**根因三，构建产物被挂载遮蔽**——此前把 host clone 挂载进容器覆盖镜像的 `/testbed`，`git clean -fdx` 又删掉了 setuptools_scm 生成的 `src/_pytest/_version.py`，导致 pytest 报 `No module named _pytest._version`；现容器执行改在镜像自带的 `/testbed` 上进行：`git reset --hard <base>`（不 clean，保留构建产物），补丁经 stdin 传入后 `git apply`，host clone 只保留用于 git grep 找测试文件。端到端验证（同一任务、真实容器、走 `SmokeCheckEvaluator` + sandbox CLI）：`smoke_stats` checked=1、passed=1、inconclusive=0，两段都 passed，test_files=[testing/test_skipping.py]，补丁后 71 个测试通过，每候选约 15 秒（4 次容器往返）。耗时现已直接记入 trace（total_seconds / import_seconds / test_seconds），不再靠手动复跑。

**v3 上的真实完整 dev run 复核（2026-12-06，两次同配置）**：为确认 timing 是否真能写入 trace、inconclusive 是否稳定复现，在 HEAD `4c2811c`（v3）上按推荐配置（flash/max/65536/300k、scaffold v3、seed 1，带 `--sandbox-command`）对单个 dev 任务 `pytest-dev__pytest-7432` 各跑一次完整 dev run（15 分钟/次，路径隔离）。两次 trace 对比：

| 指标 | run1 `smoke-verify-v3-run` | run2 `smoke-verify-v3-run2` |
|---|---|---|
| trace 路径 | `artifacts/smoke-verify-v3-run/base/base/pytest-dev__pytest-7432/trace.json` | `artifacts/smoke-verify-v3-run2/base/base/pytest-dev__pytest-7432/trace.json` |
| checked / inconclusive | 1 / **1** | 1 / **0** |
| rejected | 0 | **1** |
| import_checked / import_passed | 0 / 0 | **1 / 1** |
| test_checked / test_rejected | 0 / 0 | **1 / 1** |
| total_seconds | 7.003 | **43.611** |
| import_seconds / test_seconds | 0.0 / 0.0 | **4.473 / 7.391** |
| 候选概况 | 5 个：4 个格式/AST 门禁拒绝，唯一过 gate 者在 smoke 处 inconclusive，随后被官方 harness 判 not applicable | 5 个：4 个格式/AST 门禁拒绝，唯一过 gate 者**跑完两阶段** |

run2 的决定性证据：唯一过 gate 的候选 import 阶段在 base 与 patch 后都干净（`import_passed=1`），test 阶段发现 71 个测试在 base 通过、patch 后失败，被正确拒绝（`test_rejected=1`），feedback 为 `REJECTED BEFORE SANDBOX: smoke check failed — 71 test(s) passed at the base commit and fail after the patch`，三个 timing 字段全部非零。**裁决**：inconclusive 在第二次同配置运行中没有重现，且有候选真正走完两阶段——按预设判据（"若第二次仍 inconclusive 才查 runner 调用路径"），条件不成立，不改代码。静态审查 `SmokeCheckEvaluator.__call__` 的三条 fail-open 分支（`realfix_smoke.py` L1060 OSError/超时、L1070 CLI 非零退出、L1099 JSON 无效）都会记 `inconclusive+=1` + 客户端耗时、stage 计数为 0，与 run1 的 7s 形态一致；结论是 run1 为一次偶发的 client-side fail-open（最可能是 prepare 阶段 host repo clone 的瞬时失败），既非 runner 调用路径的系统性 bug，也非 v3 回归——确定性路径 bug 会稳定重现。timing 能否非零取决于候选质量：只有 patch 通过格式/AST 门禁并真正进入 smoke 阶段才会记录 stage 秒数；run1 的 0 是"候选没走到 stage"，不是计时缺失。

附带发现（run1 官方 harness "could not apply patch"）：与本地 `artifacts/repositories` 缓存无关——该缓存是本仓库 runner 的 `--no-checkout --filter=blob:none` partial clone（供 context 与适用性门禁读对象库），无工作树是设计使然；swebench 5.0.2 的 harness 从不读它，容器内仓库来自 instance 镜像，补丁由 harness 写 `patch.diff` 后在容器内 `git apply`。最可能原因是 CR：harness 在 Windows 主机上用 `Path.write_text` 写 patch.diff 会把 LF 转成 CRLF（P0 已证实 model_patch 本身零 CR、harness 写出的 50 个 patch.diff 全带 CR），而冒烟检查先转 LF 才能贴上。确诊办法：读当次 harness.log 的 `git apply` 报错并检查 patch.diff 是否带 CR；缓存不要删。

机器可读的逐次数据、trace 路径与裁决见 `experiments/status.json` 的 `smoke_validation` 块。**这两次均为单任务烟测验证，不构成 G1 门证据或能力增益**（见 status.json `claims_forbidden`）；G1 仍须在 v3 代码上按推荐配置重跑 ≥3 次 6 任务 dev 重建。

**G1 样本作废**：该改动改变了代码版本，旧的三次 dev 采样（1/6、2/6、1/6）不再是门证据；须在新代码版本上按推荐配置重跑至少 3 次 dev，重新积累 G1 样本。

#### 5.5f G1 重建裁决（2026-12-06，HEAD 0887c5b）

在 smoke v3 + CRLF 修复后的代码版本 `0887c5b` 上，按推荐配置（base 臂 / flash / max / 65536 / 300k / 12 calls / seed 1）跑了三次独立 6 任务 dev，路径隔离，官方评分用 `eval_lf.py`（LF wrapper）。三次结果：

| 运行 | resolved | admissible | ambiguous | empty patch | infra/error |
|---|---|---|---|---|---|
| r1 | 3/6（astropy, matplotlib, sympy） | 5/6 (83.3%) | 0 | 1 (pytest-7432) | 0/0 |
| r2b | 1/6（astropy） | 5/6 (83.3%) | 0 | 1 (pytest-7432) | 0/0 |
| r3 | 0/6 | 5/6 (83.3%) | 1（astropy，见下） | 1 (pytest-7432) | 0/0 |
| **均值** | **1.33/6** | **83.3%** | 0.33 | — | — |

**裁决：G1 `not_met`，两条判据都未达标**——resolved 均值 1.33/6 < 2/6，admissible 均值 83.3% < 90%。证据：`logs/evaluation/g1-v3-{r1,r2b,r3}-lf/results.json`；生成 trace 在 `artifacts/g1-rebuild-v3/work/g1-v3-{r1,r2,r3}/base/<task>/trace.json`；机器可读裁决见 status.json `g1_rebuild_v3` 块。

三个必须分列的事实：

1. **admissible 失分不是治理拒绝的正确结果**：三次唯一失分点都是 pytest-7432，其候选全部在进 sandbox 前就被拒（r1: 2 无 diff + 3 语法错 + 1 smoke 拒；r2: 2+3；r3: 3+1），而根因是 scaffold 上下文缺陷——`realfix_context.py:687` 在 `numbered=True`（scaffold-v3）下超单文件预算时**静默截断**（不输出 `[file truncated]`，与 line 695 的 non-numbered 分支不同），`skipping.py` 只渲染到 line 171、gold bug 在 line 291，模型看不到目标函数。同类缺陷还有 `_rank_code_by_relevance` 在问题描述不点名文件时（pylint-7080 / sphinx-9230）把目标文件挤出 8 文件槽位。
2. **该缺陷是概率性致因，非必然失败**：astropy 的 gold 位置大多不可见，却在 r1/r2 两次 resolved；sympy 的 gold line 155 可见，r1 resolved、r2 失败（seed 不可复现的采样方差）。因此不能把每个失败都归因于 bug，也不能把 G1 未达标表述为"治理方法失败"——准确表述是"当前 scaffold 版本下 G1 未达标"。
3. **r3 的 astropy ambiguous 不是环境问题**：`results.json` 标 `no_tests_collected`，但候选 patch 把 `class Header:` 换成 metaclass lambda，其 `__init__` 返回 tuple，import 时抛 `TypeError: __init__() should return None, not 'tuple'`，导致 2 个 collection error、0 tests collected；`infra_failure=false`。属候选自致的收集失败，不计为环境 ambiguous。

一次执行插曲：r2 原始评分在同一进程累计删除达环境 `safe-delete` 门槛（count=50/turn）而中断于 sympy 的 patch.tar 清理；predictions 与前 4 个 report 完好，用新 run-id `g1-v3-r2b-lf` 在独立进程确定性重评后复现相同结果。非代码/配置问题，未改代码。

---

## 6. 边界声明（正式报告必须分列）

1. plan v3 的 boundary 明确排除 held-out 与比较/显著性结果；本次放开预算变体与 held-out 复核均为用户单独授权的**校准外实验**。
2. 本报告结果**不可**与冻结 plan 的 calibration 混为一谈；正式报告须分列"dev 校准（冻结配置）"与"独立泛化验证（放开预算配置）"。
3. 历史 86/150 coverage、0/30 属于更早的 3B/v2 基线，与本配置不具可比性（plan boundary 原文约束）。
4. 样本下估计不确定度大：两批 held-out 合并 21/54（38.9%）的 Wilson 95% CI 约 27–52%，可判定 21/49（42.9%）约 30–57%。本报告**不做显著性声称**；扩样已完成，见 §4.3。
5. 工程修复（commit `8387dc2`）在原始结果产出之后合入：续跑、CRLF、超时、lazy-fetch 重试、截断编辑语法门禁。引用 §3/§4 的历史数字时须注明"修复前"；修复后的对照重跑见 `recalib-hardened-20261205`。
6. 所有校准外产物已分批提交（commit `9f1381e`→rebase 后 `c3c50d0`，tier context 修复 `c3ee01a`→rebase 后 `180a585`，工程修复 `8387dc2`）。引用结果时固定到 run-id 与文件路径，而非仅引用 HEAD commit。

---

## 7. 复现命令（最优配置 max + 300k）

```bash
cd FIDES
# 生成（以 dev 6 任务为例）
.venv/Scripts/python.exe experiments/exp_fides_realfix_run.py run \
  --manifest experiments/realfix_30_manifest.json \
  --plan experiments/realfix_30_plan_v3_unbounded.json \
  --arm base --base-url https://api.deepseek.com/v1 \
  --api-key-env DEEPSEEK_API_KEY --model-timeout 1800 \
  --max-output-tokens 65536 --reasoning-effort max \
  --repository-cache artifacts/repositories \
  --predictions artifacts/predictions/<RUN>/base.jsonl \
  --work-dir artifacts/<RUN>/base \
  --instance-id sympy__sympy-13798 ...   # 6 dev ids
# held-out 追加 --allow-held-out 并逐条列 24 个 --instance-id
# 中断续跑：在重跑命令追加 --resume，会跳过 .partial 中已有的 instance-id 并追加；
# 从 Windows 管道喂 id 时先 tr -d '\r'（现版本也会在入口自动 strip）

# 评分（LF wrapper）
.venv/Scripts/python.exe logs/recalib3/eval_lf.py \
  --dataset data/SWE-bench_Verified.jsonl \
  --predictions artifacts/predictions/<RUN>/base.jsonl \
  --run-id <RUN>-lf --workers 3 --timeout 900
```
