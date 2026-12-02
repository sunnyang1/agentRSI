# FIDES RealFix-30 实验报告

日期：2026-11-22

## 1. 结论与证据边界

**2026-11-23 更新：完整 30 题 base 臂已通过官方 Linux Docker 评测并归一化，结果为 `resolved=0/30`（dev 0/6、held-out 0/24），9 个 unresolved、21 个 patch 应用错误、0 个基础设施失败。其余四臂的完整 30 题真实预测和官方评测仍在进行。** 详见第 9–11 节；第 1–8 节保留 2026-11-22 的阻塞历史，不再代表当前状态。

2026-11-22 完成了真实 SWE-bench Verified 数据获取与 RealFix-30 选择、最小模型执行器、五臂搜索策略、资源台账及离线回归测试。当时真实单题 dev pilot 在模型调用前被阻塞，状态为 `blocked_before_model_call`。离线假模型、假沙箱、合成搜索轨迹和本地 Git smoke 均不作为官方成绩。

## 2. 源码与现有接口

FIDES 来源：`sunnyang1/FIDES` 的 `feat/fides-eval-realfix` 分支，核实的远端提交为 `9d5aa61e0da67a9241b3f7b9c89da39524ff6f80`。

工作区起初为空。两次 Git 克隆被连接重置后，改用该分支的 codeload ZIP；因此本地源码目录没有 `.git` 元数据，不能诚实执行 `git status` 或 `git branch --show-current`。没有覆盖任何已有本地仓库改动，也没有 push、merge 或修改远端。新增 scaffold 代码只存在于当前工作树，原远端提交不代表这些新增改动。

要求的九个文件均已阅读。现有边界如下：

- `realfix.py`：官方 JSONL 读取、确定性 30 题选择、来源哈希、临时 Git clone patch 控制；不负责模型调用，也不把临时 clone 当作安全沙箱。
- `realfix_experiment.py`：五臂计划、预测覆盖校验、预测哈希绑定 run_id、schema-v2 归一化及五臂比较；不承担模型执行。
- `exp_fides_realfix.py`：选择器与本地 smoke CLI。
- `exp_fides_realfix_compare.py`：plan、validate、run-id、normalize、compare CLI。
- `code_engine.py`：面向治理轨迹规划器的冻结承诺、严格支配、签名晋升和审计；不是 GitHub issue patch 评测器。
- 未实现部分：真实模型客户端、仓库源码上下文、五臂候选状态机、逐候选沙箱接口、原始响应及实际资源证据。

未重写 ProxyGauntlet、ValleyPath、选择器、预测校验器或官方报告归一化器。

## 3. 真实数据集与 RealFix-30 清单

| 项目 | 实测值 |
|---|---|
| 数据集 | `SWE-bench/SWE-bench_Verified`，test split |
| 记录数 | 500 |
| revision | `78f471bf655a3137b2e8a75af1501690ec009ec3` |
| Parquet SHA-256 | `030cfd7f2a704c4c0226e7f104c725a3b41230b1d3517f9c915ad7ea5be3fa25` |
| JSONL SHA-256 | `2d336d3f60d2a6496b21cf04ab73ed6cdd016eb52f19e1e4bb0328a278145d52` |
| manifest 文件 SHA-256 | `d6c0479b42cca3e4b515344654eb14f351535fa4b4470d047e259d4802d77c81` |
| manifest 身份／分区摘要 | `f7c0e64ff7bb92a9d1da11a532b7d4b8ec7198c26fb5f9b1e303e41212d969f7` |
| 选择结果 | 30 个唯一 ID、6 dev、24 held_out、12 个仓库 |
| 解答泄漏检查 | manifest 任务项不含 `patch` 或 `test_patch` |
| 首个 dev pilot | `sympy__sympy-13798` |

官方 Hugging Face 端点在本机连接超时，数据通过 `hf-mirror.com` 的同一固定 revision 下载。下载日期、URL 和哈希记录在 `experiments/realfix_30_source.json`。由于官方端点不可达，本机未能独立比对官方端点内容哈希；该限制不作为“数据不存在”或“官方评测完成”的替代说法。

选择命令实际执行成功：

```bash
python FIDES/experiments/exp_fides_realfix.py select \
  --input FIDES/data/SWE-bench_Verified.jsonl \
  --output FIDES/experiments/realfix_30_manifest.json
```

没有手工替换选择结果。

## 4. 本次最小实现

| 文件 | 内容 |
|---|---|
| `experiments/realfix_model.py` | OpenAI-compatible chat completions；固定 decoding；要求真实 usage；token／调用上限；逐调用耗时；可选价格换算成本 |
| `experiments/realfix_context.py` | unified diff 提取；只读 base commit Git blobs；问题涉及文件优先；测试目录排除；不执行仓库代码 |
| `experiments/realfix_search.py` | base、iterative、greedy、fides_single_line、fides_full_archive；严格支配与探索归档分离 |
| `experiments/realfix_runner.py` | 单任务自主执行；官方预测字段；原始响应、提示、候选谱系、资源和错误证据；外部沙箱 JSON 协议 |
| `experiments/exp_fides_realfix_run.py` | 单题 pilot 或完整 30 题预测 CLI；held-out 显式 opt-in；拒绝覆盖证据 |
| `tests/test_realfix_*.py` | 假 SDK、假沙箱、临时 Git 仓库及五臂语义回归 |
| `docs/fides_eval_v0_1.md` | 新执行器、沙箱协议、预算和证据边界说明 |

关键安全约束：

- runner 只接受 `instance_id`、`repo`、`problem_statement`、`base_commit`、`split` 五个清单字段；原始解答／测试记录会被拒绝。
- 每个 held-out 任务的 issue 描述仅用于该任务自身预测，不做跨任务调参；gold、隐藏测试和官方测试反馈不进入候选搜索。
- 非 base 臂没有显式沙箱评价器时直接失败，不退回宿主机运行模型代码。
- `ExternalSandboxEvaluator` 是协议适配器，不是已经运行的 Docker 闭环。非零退出、超时和无效 JSON 均归为基础设施错误。
- base 最多一次模型调用；其他臂共享预算上限，但实际 token、调用数、模型耗时、总耗时和成本分别记录。相等上限不宣称相等实际 compute。
- 空 patch 原样保留为预测失败输入；已有预测及运行证据默认不覆盖。

## 5. 已运行的验证

### 5.1 RealFix 与新增执行器测试

```bash
.venv/Scripts/python.exe -m pytest -q \
  tests/test_realfix.py tests/test_realfix_experiment.py \
  tests/test_realfix_model.py tests/test_realfix_context.py \
  tests/test_realfix_search.py tests/test_realfix_runner.py \
  tests/test_realfix_run_cli.py
```

结果：`60 passed, 5 subtests passed`。

覆盖 base 单次调用、普通迭代、贪心保留、严格支配、neutral bridge 仅在完整归档中作为父节点、受保护 patch 不进入最终预测、空 patch、预算停止、真实 usage 校验、成本未知／已知、沙箱基础设施错误、held-out opt-in 和预测证据不覆盖。

### 5.2 本地真实 Git smoke

```bash
.venv/Scripts/python.exe experiments/exp_fides_realfix.py smoke \
  --output artifacts/pilot/local_smoke.json \
  --report artifacts/pilot/local_smoke.md
```

结果：`PASSED`，9 个控制、11 项检查。证据在 `artifacts/pilot/`。这是本地临时 clone 控制，不是官方 SWE-bench 成绩，也不是不可信代码的安全边界。

### 5.3 指定治理与 RealFix 基线

要求的八个测试文件共收集 127 项，实际结果为：`91 passed, 36 failed`。

共同根因已在失败输出中复现：Windows 沙箱子进程导入 Unix `resource` 模块失败：

```text
ModuleNotFoundError: No module named 'resource'
```

该问题影响 Phase 3 沙箱及依赖它的治理／ProxyGauntlet 用例。没有注释测试、增加 skip、放宽断言或关闭安全门。未把此前文档中的“127 passed”写成本机复现结果。

### 5.4 Ruff

相关 RealFix 源码和测试的 `ruff check` 通过；本次新增文件的 `ruff format --check` 通过。

### 5.5 文本差异检查

由于源码目录没有 `.git`，使用原始 ZIP 对 `experiments`、`tests`、`docs`、`data` 运行 `git diff --no-index --check`。四个目录均无 whitespace error；输出只有 Windows 下 `LF will be replaced by CRLF` 的换行符提示。

## 6. 单题 dev pilot：已验证步骤与确切阻塞

选择器确定的 pilot 为 `sympy__sympy-13798`。只读上下文获取命令在模型调用前失败：

```text
GitHub clone failed: Cloning into '.../artifacts/repositories/sympy/sympy'...
fatal: unable to access 'https://github.com/sympy/sympy.git/':
schannel: server closed abruptly (missing close_notify)
```

同时确认：

- 进程环境中没有 MIMO／OpenAI／本地模型 base URL，相关 API key 均未设置；没有猜测或虚构模型名称。
- `docker` 命令不存在：`docker: command not found`。
- 官方 SWE-bench 源码已固定并下载到提交 `02e7a74ffd0b707aab73d203fe87bdc7c76afc8e`，实际源码确认使用 `logs/evaluation/<run_id>/results.json` 和 schema-v2。
- pip 安装官方依赖时在下载 `pyarrow-26.0.1` 阶段达到 30 分钟超时；改用 uv 并行安装也达到 20 分钟超时。最终实测 `swebench_installed=False`。
- 当前磁盘复核约有 220 GB 可用；磁盘不再列为当前阻塞。

因此，模型调用数、真实预测文件数、官方运行数和官方结果文件数均为 0。机器可读状态见 `experiments/realfix_30_pilot_status.json`。

## 7. 尚未产生的交付结果

| 项目 | 状态 |
|---|---|
| 真实五臂预测 JSONL | 未产生 |
| 每 seed 独立真实预测 | 未产生 |
| 真实 token／调用／wall time／成本 | 未产生；仅有离线 fake usage 测试 |
| 官方原始 `results.json` | 未产生 |
| 逐实例 report／test output | 未产生 |
| resolved／unresolved／error／empty／infra 统计 | 未产生 |
| dev／held-out resolved | 未产生 |
| only_left／only_right | 未产生 |
| 多 seed 稳定性或统计显著性 | 不可讨论 |

没有生成伪造计划、预测、报告或分数。`experiments/realfix_30_plan.json` 尚不存在，因为真实模型名称和端点尚未确定。

## 8. 解除阻塞后的最小继续顺序

1. 配置同一个真实 OpenAI-compatible 端点和模型标识，恢复 Sympy Git 访问。
2. 完成固定官方源码安装，并实际核对 `swebench.__version__`、包路径及 `swebench eval --help`；启动 Docker 后用 `docker version` 和 `docker run hello-world` 验证。
3. 提供一个符合 `ExternalSandboxEvaluator` JSON 协议的官方容器评价器。先用 `sympy__sympy-13798` 跑 base，保存真实响应、预测、资源、patch 应用和容器输出。
4. 同一 dev 任务依次跑其余四臂，检查谱系差异、严格支配、归档和实际 compute。闭环未通过前不扩展到 30 题。
5. pilot 通过后才用真实模型名生成计划，逐臂生成完整 30 题预测，运行现有 `validate` 和 `run-id`。
6. 使用相同 30 个 ID 调用官方 `swebench eval verified`，保存原始结果，再运行现有 `normalize` 和 `compare`。单 seed 只报告观察差异。


## 9. 2026-11-23 真实模型与官方单题 pilot 结果

### 9.1 固定配置与证据边界

- 任务：`sympy__sympy-13798`，属于 manifest 中的 dev 任务；base 臂，seed 1。
- 模型：`Qwen/Qwen2.5-Coder-3B-Instruct-GGUF`，revision `f74adce6aa16316c625447af059dbebe4983757c`，Q4_K_M。
- GGUF：2,104,932,800 bytes，SHA-256 `724fb256bec1ff062b2f65e4569e871ad2e95ab2a3989723d1769c54294730b7`，已与 Hugging Face 元数据逐字节核对。
- 推理：官方 llama.cpp `b12633`（build commit `9c10c94e1`）Windows x86_64 CPU 二进制，context 32768、8 threads；OpenAI-compatible 本地端点。
- decoding：temperature 0、top-p 1、每次最多 4096 output tokens；scaffold `realfix-scaffold-v1`。
- 官方 harness：`swebench 5.0.2`，源码 commit `02e7a74ffd0b707aab73d203fe87bdc7c76afc8e`。
- 官方镜像：`swebench/sweb.eval.x86_64.sympy_1776_sympy-13798:latest`，registry digest `sha256:c4a643ffd7be41525c113d0fb9a1c1e8d655e4cca30def373fbac04188cc91f1`。

Docker Model Runner 在本机出现模型 manifest 缺 blob 的内部错误，且 Windows CPU-only 后端安装返回 `not implemented`。因此真实推理改用同一已校验 GGUF 的官方 llama.cpp CPU 服务；官方 SWE-bench 评测仍全部由 Docker 容器执行。详细来源见 `artifacts/pilot/model_provenance.json`。

### 9.2 真实模型生成与实际消耗

预测文件：`artifacts/predictions/base.pilot.jsonl`，SHA-256 `12869ad34540359e7a9979cb462706116d2eaf842c4b9c866a452678406fd016`。

| 指标 | 实测值 |
|---|---:|
| 模型调用 | 1 |
| prompt tokens | 15,598 |
| completion tokens | 4,096 |
| total tokens | 19,694 |
| 模型 wall time | 858,304.146 ms（约 858.3 秒） |
| budget_exceeded | false |
| finish_reason | `length` |

模型达到 output token 上限。执行器从原始响应中提取的候选 patch 修改 `doc/README.rst`，加入 Docker image 文档说明，并未修改 `latex()` 实现。该 patch 与目标问题明显不相关，但未人工改写、删除或补全，原样提交官方 harness。原始响应、prompt、trace 和资源台账保存在 `artifacts/pilot/base/sympy__sympy-13798/`。

### 9.3 Windows 运行：判为无效基础设施运行，不计模型成绩

首个 run ID：`realfix30-3e4ce9d7da4c-base-seed1-pilot-12869ad34540`。

原始汇总显示 `resolved=0`、`unresolved=1`、`ambiguous_failure=1`，但逐实例日志证明该结果不能作为有效模型成绩：Windows 将 LF 的 `eval_script` 写成 CRLF 的 `eval.sh`，导致 Conda 激活及 `pip install -e .` 失败，随后出现 `mpmath` 缺失。原始数据集字符串没有 CRLF；Linux 重跑写出的同一脚本也没有 CRLF。该运行完整保留用于审计，但不用于 resolved 或模型能力结论。

### 9.4 Linux 官方重跑：有效结果

有效 run ID：`realfix30-3e4ce9d7da4c-base-seed1-pilot-linux-12869ad34540`。在 Ubuntu WSL 中使用同一官方 harness commit、同一预测文件和同一官方镜像运行，未修改测试、评分器或超时配置。

| 官方字段 | 结果 |
|---|---:|
| total / submitted / completed | 1 / 1 / 1 |
| resolved | **0** |
| unresolved | **1** |
| incomplete / empty patch / error | 0 / 0 / 0 |
| infra failure | **0** |
| ambiguous failure | **0** |
| unstopped containers | 0 |

逐实例 `report.json` 确认：`patch_successfully_applied=true`，`resolved=false`，`infra_failure=false`。FAIL_TO_PASS 的 `test_latex_basic` 未通过；102 个 PASS_TO_PASS 全部通过。原始测试输出为 `104 passed, 2 expected to fail, 10 exceptions`，最终分类以官方 FAIL_TO_PASS／PASS_TO_PASS 清单为准。

有效 `results.json` SHA-256：`7e2e1ee92966f512325bb2da2843eb21594d47c3e01215e11b59416bcfb28aca`。`eval.sh` 为 35 个 LF、0 个 CRLF。官方原始日志位于 `logs/evaluation/realfix30-3e4ce9d7da4c-base-seed1-pilot-linux-12869ad34540/`。镜像保留 1 个是缓存状态，不是未清理容器或评分错误。

### 9.5 本次代码修复与回归

复现出 blobless partial clone 的具体缺陷：`ls-tree -l` 为获得所有 blob 大小，会批量下载整棵源码树，并在当前网络下超过固定 120 秒。`experiments/realfix_context.py` 已改为不在 tree 枚举阶段请求大小，只对最终选中的文件读取 blob，并继续由 `_read_blob` 执行 256 KB 上限。`tests/test_realfix_context.py` 新增无 `-l` 的回归覆盖。

最终相关回归：`61 passed, 5 subtests passed`；相关文件 Ruff 检查通过。没有注释测试、增加 skip、放宽断言或关闭安全门。

### 9.6 当前结论与未完成项

本次真实 base pilot 的官方单题结果为 **0/1 resolved**。这只说明该 3B 本地模型在当前 scaffold 和上下文下未解决这一 dev 任务，不构成对更大模型、其他任务或 FIDES 治理机制的否定，也不构成 RSI 有效性证据。

尚未完成：其余四臂的真实沙箱反馈与预测、完整 30 题、held-out、多 seed、五臂 normalize/compare、显著性与成本对比。不得将本单题结果写成 RealFix-30 或 SWE-bench Verified 全量分数。


## 10. 同一 dev 任务的五臂真实搜索与官方结果

### 10.1 官方容器反馈适配器

新增 `experiments/realfix_swebench_sandbox.py`，把 `ExternalSandboxEvaluator` 接到未修改的官方 harness 和官方实例镜像。适配器仅允许 dev 的 `dev-container-feedback`；held-out 请求直接拒绝。每个候选使用任务 ID 与 patch 内容绑定的 run ID，预测、官方报告、测试输出和 harness 日志均保留在 `artifacts/sandbox/`。适配器在 Ubuntu WSL 中运行，避免 Windows CRLF 破坏 `eval.sh`。

保护路径修改在 Docker 启动前拒绝；空 patch 不启动容器；截断或 malformed unified diff 归类为无效模型候选（`admissible=false`、`error_tests=1`），不再误报为基础设施错误。相对数据集和工作目录在切换候选目录前转换为绝对路径。

完整 RealFix 与适配器回归最终为 **67 passed, 5 subtests passed**，相关 Ruff 检查通过。

### 10.2 五臂实际资源与独立官方结果

五臂均使用同一模型、scaffold、seed、任务和预算上限。实际消耗不相等，未把相等上限写成相等 compute。

| Arm | 调用 | Total tokens | 模型时间（秒） | Budget exceeded | 官方 resolved | Infra / ambiguous |
|---|---:|---:|---:|---|---:|---:|
| base | 1 | 19,694 | 858.3 | false | 0/1 | 0 / 0 |
| iterative | 3 | 57,021 | 2,239.2 | true | 0/1 | 0 / 0 |
| greedy | 3 | 57,021 | 2,902.2 | true | 0/1 | 0 / 0 |
| fides_single_line | 3 | 57,021 | 2,594.6 | true | 0/1 | 0 / 0 |
| fides_full_archive | 3 | 52,390 | 1,483.6 | true | 0/1 | 0 / 0 |

非 base 臂均在后续调用前仍有剩余额度，但该次实际 prompt 与 completion 合计超过 50,000 tokens；执行器保留真实消耗并停止后续调用，未截断台账或隐藏 overrun。

每条预测均独立运行官方 Linux Docker 评测，run ID 形如 `realfix30-3e4ce9d7da4c-<arm>-seed1-pilot-linux-12869ad34540`。五臂均 `completed=1`、`resolved=0`、`unresolved=1`、`infra_failure=0`、`ambiguous_failure=0`、`error=0`、`empty_patch=0`，未停止容器均为 0。

### 10.3 搜索轨迹与结果差异

- `iterative`：3 个候选均沿 latest parent 继续，最终为同一 patch。
- `greedy`：`candidate-0` 为 incumbent，后两个候选均为 `not_strictly_better`。
- `fides_single_line`：`candidate-0` 为 incumbent，后两个候选均为 `no_strict_dominance`，探索归档为空。
- `fides_full_archive`：`candidate-0` 的截断 diff 被归为 inadmissible；`candidate-1` 成为 incumbent；`candidate-2` 以 `candidate-1` 为父节点但无严格支配。归档保留 `candidate-1`、`candidate-2`。

完整归档第一次运行在 malformed diff 处按旧分类异常退出；原始响应、error.json 和 partial 预测均重命名保留。修复分类后重跑成功，上表资源来自成功重跑的完整台账。

**五臂最终预测文件逐字节相同，官方结果也逐字节相同**：预测 SHA-256 均为 `12869ad34540359e7a9979cb462706116d2eaf842c4b9c866a452678406fd016`，结果 SHA-256 均为 `7e2e1ee92966f512325bb2da2843eb21594d47c3e01215e11b59416bcfb28aca`。任意两臂的 `only_left` / `only_right` 都为空，没有 resolved 差异。机器可读汇总见 `experiments/realfix_pilot_five_arm_results.json`。

### 10.4 结论限制

该单题、单 seed pilot 没有显示完整归档优于其他臂。它验证了五臂真实模型调用、逐候选官方容器反馈、候选谱系、归档与晋升、实际资源台账及独立官方评分闭环，但不验证 RealFix-30、held-out、跨任务泛化、统计显著性或 RSI 有效性。完整 30 题五臂 normalize/compare 尚未运行。


## 11. 完整 RealFix-30 base 官方评测

### 11.1 预测与缓存安全 run ID

完整 base 预测由 6 个 dev 与 24 个 held-out 单题证据文件按 manifest 顺序合并，覆盖校验通过：

- 预测文件：`artifacts/predictions/base.jsonl`
- 预测 SHA-256：`ae7fa53a329d61c006bee785b55da32619ed723dd4b1e23f377c52110ce981ca`
- 有效 run ID：`realfix30-3e4ce9d7da4c-base-seed1-ae7fa53a329d`
- 官方原始报告：`logs/evaluation/realfix30-3e4ce9d7da4c-base-seed1-ae7fa53a329d/results.json`
- 官方原始报告 SHA-256：`1ab3f6b23c89e9cb061e3e0ff446eb5b979938ef6b63af96b61232b0aafc0632`
- 归一化结果：`experiments/results/base.json`
- 归一化结果 SHA-256：`f544d6864317c495eb57569abe0964107400c6baaaa53d004f265de076821654`

评测使用固定本地 30 题子集 `artifacts/SWE-bench_Verified_realfix30.jsonl`，使官方 `results.json` 的 `total_instances` 与 RealFix-30 manifest 严格一致；预测和 run ID 未改变。

### 11.2 官方结果

| 指标 | 结果 |
|---|---:|
| submitted / completed | 30 / 9 |
| resolved | **0** |
| unresolved | 9 |
| patch 应用或评测错误 | 21 |
| empty patch | 0 |
| infra failure | **0** |
| ambiguous failure | 1 |
| unstopped containers | 0 |
| dev resolved | 0/6 |
| held-out resolved | 0/24 |

归一化器验证通过：提交 ID 恰好覆盖 30 题，completed、resolved、unresolved、error、empty 分类一致，run ID 绑定预测 SHA-256。9 个 completed 实例均有逐实例 `report.json` 与测试输出；21 个错误实例保留 patch 应用失败原因，主要是模型生成了错误路径、截断 diff 或与 base 内容不匹配的 patch。这不是基础设施失败，也不是隐藏测试反馈泄漏。

### 11.3 镜像与运行环境说明

完整 30 题评测在 Ubuntu WSL 的官方 `swebench 5.0.2` harness 中运行，避免 Windows CRLF 写脚本问题。30 个镜像名称均已本地齐备；其中 Sympy-13798 使用先前从 Docker Hub 拉取并验证的镜像，其余目标任务镜像使用 Hugging Face `LogicStar/SWE-Bench-Verified-Compressed` 分发的 `logicstar/...` 本地镜像标签。该压缩包来源、下载和层差异已在运行记录中保留；它不改变官方 harness 的测试补丁、评分逻辑或超时配置。

### 11.4 当前结论

完整 RealFix-30 base 的官方结果是 **0/30 resolved**。该结果说明当前 3B 本地模型、最小 scaffold 和有限上下文不足以在这 30 个真实任务上产生可应用且可通过的修复；不能外推为 FIDES 治理机制无效，也不能写成 RSI 证据。其余四臂的完整预测和 normalize/compare 完成后，才能比较治理式搜索与其他搜索策略。当前四臂 held-out 真实生成仍在运行。
