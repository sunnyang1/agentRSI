# RealFix 输出预算与推理档位校准报告（dev + held-out）

生成日期：2026-12-05　|　仓库 HEAD：`4f61626f`（2026-12-04 10:47 +0800）
适用对象：SWE-bench Verified，deepseek-flash，base arm，scaffold `realfix-scaffold-v3`

---

## 0. 一句话结论

把每任务 token 预算从 **50k → 300k**、单次输出上限 **32768 → 65536**，并将推理档位提到 **max** 后，base arm 的 resolved 从稳定 **1/6** 提升到 dev **4/6**、held-out **11/24（45.8%）**、合并 **15/30（50.0%）**。瓶颈原是**输出预算截断**（reasoning tokens 计入输出上限），不是上下文选择或模型能力。G1 门槛（admissible ≥90% 且 resolved ≥2/6）已达标。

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

结论：预算与推理档位存在**交互效应**——单放开预算对 low 无效（仍 1/6），单提推理档位在 50k 下也全为 1/6 且空补丁激增；必须 **max + 300k** 同时成立才得 4/6。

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
| dev（6） | 4/6 | 66.7%（小样本偏高） |
| held-out（24） | 11/24 | 45.8%（更可信） |
| 合并（30） | 15/30 | 50.0% |

dev 的 4/6 未严重过拟合；真实泛化 resolved 约 **46–50%**，远超 G1 门槛（≥2/6）。

### 4.2 held-out 生成中的工程障碍（均已排除，非模型/评分问题）

1. Windows CRLF 污染 instance-id 列表 → `tr -d '\r'` 清理。
2. django-11880 首次 `git grep` 偶发超时 120s（实测仅 5s，负载争用）→ 重跑即过。
3. psf/requests lazy-fetch 502 → `git fetch` 补齐 blob 后通过。
4. runner 不支持续跑（每次覆盖 partial）→ 分 3 批生成后合并，校验 24 条无重复无遗漏。

---

## 5. 判断修正记录（过程透明）

| 阶段 | 曾持有的判断 | 反证 | 修正 |
|---|---|---|---|
| 1 | "resolved 瓶颈是生成质量，上下文/预算是死路" | 同样 max reasoning、仅放开预算：1/6 → 4/6 | 瓶颈是输出预算截断 |
| 2 | "增益全来自预算，max 多余" | low 档放开预算仍 1/6 | 增益来自 max reasoning + 预算的组合 |

---

## 6. 边界声明（正式报告必须分列）

1. plan v3 的 boundary 明确排除 held-out 与比较/显著性结果；本次放开预算变体与 held-out 复核均为用户单独授权的**校准外实验**。
2. 本报告结果**不可**与冻结 plan 的 calibration 混为一谈；正式报告须分列"dev 校准（冻结配置）"与"独立泛化验证（放开预算配置）"。
3. 历史 86/150 coverage、0/30 属于更早的 3B/v2 基线，与本配置不具可比性（plan boundary 原文约束）。
4. 30 任务样本下，held-out 45.8% 与 dev 66.7% 的差异包含小样本波动；如需置信区间应扩样，本报告不做显著性声称。
5. 工作树含未提交改动（`experiments/realfix_context.py`、`tests/test_realfix_context.py` 的 tier context 选择修复，已 15 passed；以及本次全部 predictions/results/plan 变体）。引用结果时需固定到具体文件与 run-id，而非仅引用 HEAD commit。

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

# 评分（LF wrapper）
.venv/Scripts/python.exe logs/recalib3/eval_lf.py \
  --dataset data/SWE-bench_Verified.jsonl \
  --predictions artifacts/predictions/<RUN>/base.jsonl \
  --run-id <RUN>-lf --workers 3 --timeout 900
```
