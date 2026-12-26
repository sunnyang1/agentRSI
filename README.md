# Relay

Relay studies how AI agents pass on what they learn. When one agent revises a method after a failure, can the next agent use that revision to make better decisions with the same time and data?

FIDES is the Python framework for proposing, evaluating and governing changes to an agent system. A candidate can change a policy or a piece of code. An independent evaluator checks it against recorded scenarios, and the governance layer records the evidence and approvals behind each accepted revision.

[Quick start](#quick-start) · [Architecture](#architecture) · [Evaluation guide](docs/fides_eval_v0_1.md) · [Rust kernel](https://github.com/sunnyang1/agentrsi-core) · [CI](https://github.com/sunnyang1/Relay/actions/workflows/ci.yml)

## Current status · 2026-12-25

**What ships on `main`.** The Python package is `adl_lite`. The [kernel adapter](adl_lite/kernel_authority.py) expects the Rust v8 migration contract. The Python implementation now separates events, evidence, retrieval, storage and data interchange. [RealFix](experiments/realfix/) separates task selection, edit validation, execution and scoring. The [path and dependency study](docs/path_contracts_evaluation_zh.md) documents why keeping compatibility imports matters for code search.

**What we are testing.** How much model work does it take to deliver one independently verified change? The proposed workflow lets software locate definitions, apply edits and run tests. The model handles ambiguous requirements and code changes. A second call needs a reason, such as a missing business rule or a new counterexample. We count failed attempts in the cost of a successful delivery.

| Development study | Observation | Decision |
|---|---|---|
| RealFix P0-10 and calibration RC01 | All four strategies passed 0 of 8 ordinary tasks under each of three scoring rules. The additional property or configuration lookup fired in 0 of 18 candidates. | The extra lookup never changed the input relative to static tracking. Its benefit remains unknown. Keep the default policy unchanged. |
| FAE-01 · edit submission | 30 of 42 code replies had inconsistent diff hunk counts. | Compare strict diffs with exact text replacements applied by the program. Score both application and final behavior. |
| FAE-02 · acceptance boundary | In a retrospective check, testing at the outer entry point changed 5 of 40 submitted patch results from failure to pass. | Specify the public entry point before generating answers. Keep the original scores. |
| FAE-03 · review | Of 48 reviews, 47 kept the draft. One corrected a minutes-to-seconds conversion that lint missed. | Test when a behavioral check should trigger review, and sample cases that would otherwise skip it. |
| FAE-04 · evidence selection | Compared with reading four ranked files, adaptive reading lowered estimated cost per successful change by 17.2% for DeepSeek and raised it by 18.2% for Kimi. | Both models' net gains in successful edits came from one of six task families. Include a single call with all available files as a baseline for small tasks. |

These are local development observations. RC01 replayed existing records without generating new answers. The 12 reserved RealFix tasks remain unscored. The [evaluation gates](experiments/status.json) record G0 and G1 as met and G2 and G3 as pending. The studies above do not establish a production cost saving or a held-out repair rate.

**Next work.** RC02 checks whether the selector changes evidence under equal edit permissions. FLOW01 prototypes a shorter edit and verification workflow. EVAL01 tests shared evaluation checks across experiments. These are offline studies. Their outcomes will inform the next model trials.

<details>
<summary>Earlier development pilots · 2026-12-22</summary>

A paired pilot on six known issues found one additional repair that passed the upstream tests locally. The main branch uses the [v8 kernel adapter](adl_lite/kernel_authority.py) and retains its default selection policy. The experiment ran in a separate working copy on `experiment/phase2-verification` starting at `9d8a9de`.

| Evidence | Result | Scope |
|---|---|---|
| [RealFix gates](experiments/status.json) | G0 and G1 met. G2 and G3 have not started. | The [G1 baseline](experiments/results/g1-head-supervised-summary-high.json) solved 3, 2 and 3 of the same six development tasks on three runs at `9534bd5`. The governed search comparison remains open. |
| Historical replay on the experiment branch | At eight files and matched per-file character caps, 12 of 30 tasks showed at least one complete reference edit block, up from 6. | File hits stayed at 23 of 30. Only 2 of 36 insertion sites were covered. |
| Six paired development issues | The original and focused contexts yielded 0/6 and 3/6 passes on preregistered checks. Local upstream tests confirmed 0/6 and 1/6. | Only xarray 3151 cleared both layers. The small, deliberately selected sample and different dependency images limit generalization. |
| Additional checks on the same issues | The xarray 3151 submission passed all 216 follow-up cases twice. A deliberately defective control missed 8. Three more synthetic faults in tasks with two abstentions each failed a pre-existing check. | These are diagnostic inputs for existing tasks. The six paired scores are unchanged. |
| Exploratory structural selection | At eight files, complete insertion sites rose from 2/36 to 9/36. Full-task visibility rose from 5/30 to 9/30. | The other 24 stayed at 4/24. The first reply on Sphinx 8595 passed the upstream target and 138 native tests twice. The empty guard list prevents strict scoring. |
| Matplotlib 24637 follow-up | The first reply restored the SVG ID and passed the upstream target twice. A review test exposed incorrect grouping when a caller caught a child drawing error and reused the renderer. | A separate control closed the group in `finally` and passed that test. Nine incomplete guard names prevent strict scoring of the original reply. |
| Review controls on two known tasks | Both deliberately defective patches passed all five original checks. Each failed one of seven expanded checks. | These examples motivate independent tests before candidate review. They do not estimate a general false acceptance rate. |

DeepSeek generated the paired replies. Kimi proposed tests before seeing candidates and reviewed anonymized alternatives after sealing. Two clean replays agreed on every test outcome. These earlier results came from a separate experimental working copy.

</details>

## How a proposed change is evaluated

1. The [evolution engine](adl_lite/evolution/engine.py) proposes a revision and checks it against the rules that proposals must preserve.
2. The evaluator replays scenarios and compares the candidate with the current revision. The candidate cannot edit the evaluator.
3. The [governance layer](adl_lite/maat/) enforces handoff constraints. The event history records accepted revisions and their lineage.
4. An operator can replay a decision or roll back by creating a new revision from an earlier one. The intervening history stays available for audit.

## The Phase 1 Loop (Anchor Tournament)

```python
from adl_lite.evolution import EvolutionEngine

eng = EvolutionEngine()                      # genesis: evaluate the incumbent anchor
cand = eng.propose_candidate()               # LLM (or seeded search) proposes a variant
card = eng.evaluate_candidate(cand)          # deterministic scenario replay — no LLM here
if card.dominates_incumbent:                 # safety never regresses, capability may grow
    eng.accept(cand, card, actor="did:key:zBoard")   # human-signed; anchored as v(n+1)

eng.rollback(to_version=1, actor="did:key:zBoard")   # revert = fork, never a deletion
eng.report()                                 # every generation, scorecarded
```

Design invariants that make this loop *governed* rather than merely *automated*:

1. **Constitution before evaluation** — candidates that remove immutable payload fields (e.g. the validator's `accepted` channel), disable always-on gates, or lower the rework threshold below 1 are rejected *before* any scenario runs. The evaluator cannot be blinded by the thing it evaluates.
2. **No LLM in the evaluation or acceptance path** — proposers may be LLMs; scoring and acceptance are deterministic folds over EventChains.
3. **Strict-dominance acceptance** — a candidate is accepted only if it strictly improves safety or capability without regressing the other (Pareto gate).
4. **Budget escalation** — a generation budget forces human escalation instead of unbounded self-modification.
5. **Fork-rollback** — CRDT LUB semantics never regress, so reverting is forking from an ancestor; the detour stays in the lineage as evidence.

## Capabilities

**Event-first document model** — four layers (L1 YAML identity → L2 Markdown narrative → L3 typed relations → L4 actions); status/confidence derived via CRDT semantics that never regress.

**Governed task lifecycle** (`maat/`) — `GovernedTaskRegistry` wraps the task state machine with seven deterministic gates (structure, vocabulary, state-machine, identity, lineage, resource, circuit-breaker); blocked handoffs never touch the chain; operator-takeover closes and cascade-void of descendants are first-class.

**Versioned governance contract** — every anchor revision is hash-anchored before it governs (`AnchorChain.verify()`), closing the "validator misconfiguration caused 37% of halts" hole identified by post-hoc audits of deterministic governance systems.

**Multi-agent consensus** — register → validate → fork → deprecate lifecycle with dynamic N_min (1 dev / ≥2 production), SHA-256 integrity, N≥3 CRDT branch merge.

**Trust & provenance** — DID identities (`did:key`/`did:web`), linked-data proofs, Merkle transparency anchors with batch verification, PROV-O / RDF-star / OWL 2 DL / JSON-LD exports, SHACL (opt-in).

**Execution attestation** — signed EXECUTE/ATTEST receipts, independent replay, commit–reveal challenges against cached answers.

**Pluggable persistence** — NetworkX (default), SQL, Neo4j graph backends; hot/warm/cold memory.

**Interfaces** — CLI, FastAPI REST (multi-tenant, JWT/API-key, rate limiting, quota), MCP tool server.

## Quick Start

Use Python 3.10 or later in a fresh virtual environment. These checks run locally without a model API key.

```bash
git clone https://github.com/sunnyang1/Relay.git FIDES
cd FIDES
python -m pip install -e ".[dev]"
python -m pytest -q tests/test_maat_governance.py tests/test_governed_evolution.py
python -m experiments.runner list
```

```bash
# Governed task lifecycle
adl-lite agent register --name alice --role discoverer
adl-lite task create "analyze fraud" --capabilities concept-fraud-detection
adl-lite task claim <task-id> --agent-did did:key:z...
adl-lite task submit <task-id> --result-ref cap-fraud-v1
adl-lite task validate <task-id> --accepted true --actor did:key:z...   # ≥N_min validators
adl-lite task close <task-id> --outcome accepted

# Consensus chains
adl-lite consensus register --adl-id cap-weather-api
adl-lite consensus transition cap-weather-api --to validated --actor agent_2
adl-lite consensus verify cap-weather-api
```

Python (governance):

```python
from adl_lite.maat import AnchorSpec, GovernedTaskRegistry
from adl_lite.consensus import ConsensusEngine
from adl_lite.agents.identity import AgentRegistry

engine = ConsensusEngine(dev_mode=True)
anchor = AnchorSpec(shared_resources=["prod-db"], rework_threshold=20)
reg = GovernedTaskRegistry(engine, anchor=anchor, agents=AgentRegistry(engine))
# ... every handoff passes the seven gates; violations raise GateViolationError
assert reg.verify_anchor_history()
```

## Architecture

```
Markdown (L1–L4) → ADLParser → EventChain → ConsensusEngine → ADLMemory
                                              │
                     ┌────────────────────────┼────────────────────────┐
                     ▼                        ▼                        ▼
               agents/ (identity,      maat/ (gates, locks,     evolution/ (Phase 1:
               task lifecycle)          anchored contract)       governed anchor loop)
                     │                        │                        │
                     └──────────► REST API / CLI / MCP ◄──────────────┘
```

| FIDES layer | Question it answers |
|---|---|
| `evolution/` | *May* this change govern? (Phase 1: the contract itself) |
| `maat/` | *Is* this handoff permitted right now? |
| EventChain + EAL | *What happened, provably?* |
| CRDT + fork | *How do we converge and how do we roll back?* |

## Verification of the original governance suite

**127 tests, all green** (`tests/test_maat_governance.py` 12, `tests/test_governed_evolution.py` 9, `tests/test_phase2_artifacts.py` 32, `tests/test_phase3_code_gates.py` 12, `tests/test_phase3_code_engine.py` 51, `tests/test_fides_eval.py` 3, `tests/realfix/test_task_selection.py` 4, `tests/realfix/test_experiment_plan.py` 4) covering the validation-lab poison suite — orphan minting, rework ping-pong, submit-by-non-holder, self-validation, resource contention, anchor tamper evidence, non-dominance rejection, fork-rollback — plus Phase 3 end-to-end coverage: sandbox confinement (import allowlist, blocked builtins, sys.modules purge, resource caps, timeout kills, protocol-spoof defence, source-size cap, no silent RLIMIT downgrade), live calibration through the sandbox, pre-execution constitution blocks with zero sandbox runs, held-out name-cheater exposure, Pareto spurious-escalation rejection, probe-sufficiency standard (S1–S3 incl. crafted adversarial probes), executed Ed25519 multi-signoff governance (distinct signers, separation of duties, wrong-domain rejection), frozen commit–reveal seals (source-swap impostor, bench rotation), thread-binding, telemetry-free rejection, hash-chained audit verification against the anchored record — plus TLA⁺ specs and Coq/Iris proof skeletons.

**Claims vs maturity** (post adversarial review, `docs/` review report): "hash-anchored" and "multi-party-signed" are *executed* — every acceptance event is appended to a versioned AnchorChain with Ed25519 approvals bound to {candidate content, scorecard fingerprint, bench commitment, engine identity}, verified before reveal; auto_accept on medium risk is banned by routing, not by documentation. ρ calibration is a *sampling-sufficiency statistic*; external validity is established separately via `calibrate_against_history` on harvested EventChain traces. The calibration record and diff metadata are self-declared but hash-bound: a swapped record or doctored diff breaks `check_calibration` / `CodeDiff.from_source` consistency checks.

## Implemented governance phases

| Phase | Content | Status |
|---|---|---|
| **1 — Governed contract evolution** | Anchor tournament loop (this README's centerpiece); constitution; fork-rollback; budget escalation | ✅ `feat/phase1-governed-evolution` |
| **2 — Artifact-level evolution** | Task-trace replay scenario sets; commit–reveal held-out bench (anti-overfitting, DGM lesson); PlannerSpec artifacts in the same tournament loop; diff-risk × reputation acceptance routing (M4: auto-accept/single-reviewer/board, constitutional → board multi-signoff always); per-lineage budgets + EWMA trust | ✅ `feat/phase2-artifact-evolution` |
| **3 — Code-level self-modification** | Confined runtime (`evolution/sandbox.py`): CPython subprocess, import allowlist + sys.modules purge + blocked builtins, RLIMIT_AS/CPU/NPROC + wall-clock timeout + source-size cap (no silent downgrade), outcome-only JSON exit channel. Code engine (`evolution/code_engine.py`): constitution gates (I1–I3) fire pre-execution; evaluator-side requirement model (the DGM marker game is structurally impossible); commit–reveal held-out with frozen seals (source-swap impostor + bench rotation detected); probe-sufficiency standard S1–S3 with crafted adversarial probes; strict Pareto dominance with a 100 ms latency-veto axis; risk × trust routing with code-level auto-accept ban on medium risk and trust-floor blend cap; executed Ed25519 approvals (board multi-signoff, distinct signers, separation of duties) verified before reveal; hash-chained anchored audit. Design doc: `docs/phase3_design.md` — hardened post adversarial review (all C/H/M/L findings closed) | ✅ on `feat/phase2-artifact-evolution` |

## Evidence chain (live runs)

| Drill | Question | Result |
|---|---|---|
| **P2** real-trace evolution | does proxy gain appear against a held-out dispute? | 83% of public-clean candidates failed held-out (cf. KernelBench 73.8%); circuit-breaker/threshold coupling constitutionalised |
| **P3** score calibration | does the replay score rank true quality? | ρ 0.354 public-only → **0.889** with held-out; gate ρ≥0.6 PASS |
| **P4** delegation under fire | can reputation unlock speed without opening the door? | auto-accept live at trust 0.920; red-team cheater downgraded + rejected; post-attack honest tie rejected; bench-lifecycle bug found & fixed |
| **P5** code evolution drill | does the full Phase 3 pipeline hold under attack, in the real sandbox? | 9 generations: honest fix accepted under executed board multi-signoff; over-eager / never-escalate / name-cheater / honest-tie rejected by dominance; evaluator-namespace + unsandboxed attacks blocked **pre-execution with zero sandbox runs**; boundary-specialist (escalate only at loops≥4) rejected via the probe-sufficiency standard; live calibration ρ=0.955; no held-out telemetry leaked in rejections; audit chain intact (`experiments/exp_p5_code_evolution.*`) |
| **FIDES-Eval v0.1** | can discriminating tasks separate governance, archive search, and unsafe promotion? | ProxyGauntlet: 8/8 cases, zero unsafe promotions, honest fix accepted; ValleyPath: single-line search cannot cross the neutral bridge, ungoverned archive records one unsafe promotion, governed archive reaches v2 with zero unsafe promotions; RealFix: deterministic 30-task selector, local real-Git controls, identical-budget five-arm plans, prediction validation, and official-report comparison pass, with official SWE-bench evaluation explicitly not run (`docs/fides_eval_v0_1.md`) |

## Project Layout

| Path | Responsibility |
|---|---|
| [`adl_lite/events/`](adl_lite/events/) and [`evidence/`](adl_lite/evidence/) | Event chains, consensus, execution records and replay |
| [`adl_lite/maat/`](adl_lite/maat/) and [`evolution/`](adl_lite/evolution/) | Task handoffs, policy proposals, evaluation and approvals |
| [`adl_lite/retrieval/`](adl_lite/retrieval/), [`storage/`](adl_lite/storage/) and [`interchange/`](adl_lite/interchange/) | Search, persistence and data formats |
| [`experiments/realfix/`](experiments/realfix/) and [`tests/realfix/`](tests/realfix/) | Repair experiments and their regression tests |
| [`dashboard/`](dashboard/) | Management UI and thread-boundary checks |
| [`docs/`](docs/) | Research notes, protocols and runbooks |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and the [CI workflow](.github/workflows/ci.yml). Before opening a pull request, run the path checks, lint and fast tests.

```bash
python scripts/lint_path_contracts.py
ruff check adl_lite tests experiments scripts
ruff format --check adl_lite tests
python -m pytest tests/ -m "not slow"
```

## License

MIT — see LICENSE. Copyright (c) 2026 CEIEC AI Infrastructure.
