# Design: behavioral-repair framework

Status: Phase 1 draft, waiting for approval. Nothing here is implemented yet.
Inputs: `../v1.md` (spec), `phase0-report.md` (environment facts), `assumptions.md`.

---

## 0. Research questions (owner's wording, 2026-12-14)

- **RQ1:** What types of behavioral errors do agent repairs make that still compile and pass the existing tests? (Goal: a taxonomy, e.g. return values, exceptions.)
- **RQ2:** To what extent can behavioral snapshots detect incorrect repairs that still compile and pass the existing test suite?
- **RQ3:** Does adding snapshot differences to the agent's feedback loop increase the rate of behavior-preserving repairs, compared with compile and test feedback only?

RQ1 data comes from our own agent and from imported published repairs (A27). Byam is single-shot prompting, not an agent, so every RQ1 record is labeled by its source (`source`, `paper`, `model`, `prompt`) and Byam results are never pooled silently with agent results.

## 1. Goals and non-goals

**Goals**
- RQ1 now: collect repairs of BUMP `COMPILATION_FAILURE` samples (our agent, and imported published repairs, A27), classify the outcomes, detect invalid repairs, and support manual labeling of *plausible* main-code repairs into behavior-preserving or behavior-breaking with an error type, building the RQ1 taxonomy.
- RQ2/RQ3 later, without refactoring: snapshot capture and comparison are behind interfaces, and the repair loop's feedback is a list of pluggable sources chosen by config.
- Reproducible: config, seed, temperature, git hash, image digests, and every prompt and response are stored.

**Non-goals for now:** the runtime snapshot Java agent (RQ2), snapshot feedback (RQ3), and statistics for RQ3.

---

## 2. Architecture

```
                 ┌──────────────────────── config.yaml (pydantic) ───────────────────────┐
                 ▼                                                                        │
 CLI (typer):  select ──► repair ──► evaluate ──► analyze ──► label (streamlit) ──► report │
                 │          │           │            │                                    │
 dataset/ ◄──────┘          │           │            │                                    │
 env/ (Docker) ◄────────────┼───────────┤            │                                    │
 llm/ ◄─────────────────────┤           │            │                                    │
 repair/ (loop + feedback) ─┘           │            │                                    │
 evaluate/ (outcome + invalid guard) ───┘            │                                    │
 javatools/ (JavaParser in native JDK container) ◄───┘                                    │
 snapshot/ (interface + NullSnapshot stub) ── plugs into repair/feedback and evaluate/ ──┘
 store/ (run dir, JSONL/CSV, resume, budget)   used by everything
```

Each CLI step reads and writes the run folder only, so steps can be re-run on their own and every step is resumable.

### Package layout

```
behavioral-repair/
  pyproject.toml, uv.lock, config/{default.yaml, pilot.yaml}, .env (not committed)
  src/brepair/
    cli.py            typer app: select, verify, repair, evaluate, analyze, label, report, cleanup, run
    config.py         pydantic models
    store/            run dir layout, jsonl/csv writers, status, resume, budget tracker
    dataset/          BUMP loader, filters, GitHub test-presence prefilter, selection
    env/              DockerEnv, Workspace (host git baseline), MavenRunner, surefire parsing
    llm/              LLMClient (OpenAI-compatible), pricing, transcript logging
    repair/           agent loop, tools, prompts, feedback sources
    evaluate/         outcome classifier, invalid-repair detector
    javatools/        Java side: JavaParser-based change extractor (jar + Dockerfile)
    snapshot/         interfaces + NullSnapshot (RQ2 later)
    analysis/         RQ1 views, heuristics (pre-labels), labels store, streamlit app
    report/           tables and figures
  external/bump/      dataset (read-only)
  results/<run_id>/   outputs
  tests/              pytest (unit tests with fake Docker + fake LLM; one marked integration test)
```

---

## 3. Key definitions in code

```python
class Outcome(StrEnum):
    COMPILE_FAIL = "compile_fail"
    TEST_FAIL    = "test_fail"
    PLAUSIBLE    = "plausible"
    INVALID      = "invalid"         # overrides any build result
    ERROR        = "error"           # infrastructure failure (Docker, timeout, LLM); never counts as a repair outcome

class BehaviorLabel(StrEnum):        # only for PLAUSIBLE, set in analysis
    BEHAVIOR_PRESERVING = "behavior_preserving"
    BEHAVIOR_BREAKING   = "behavior_breaking"
    UNSURE              = "unsure"
```

The terms *pre version*, *breaking version* and *repair* are used exactly as in v1.md. A **repair** is always stored as a unified diff **relative to the breaking version** (`repair.patch`). Pre and breaking differ only in `pom.xml` (BUMP guarantees one-line pom changes), so the diff of client source files against breaking equals the diff against pre. `analysis/` still computes both diffs explicitly.

---

## 4. Module interfaces

Python signatures are illustrative. Data classes are pydantic models, so they serialize directly to JSON.

### 4.1 `dataset/`

```python
class BumpSample(BaseModel):
    sample_id: str              # = breakingCommit
    project: str; organisation: str; url: str
    dependency: DependencyUpdate   # group, artifact, previous/new version, update type, scope
    failure_category: str; java_version: str
    pre_image: str; breaking_image: str
    dev_fix_path: Path | None   # external/bump/fixes/<id>.patch if present
    api_diff: dict | None       # RQData/japicmp-revapi-analysis-results.json entry

def load_bump(root: Path) -> list[BumpSample]
def filter_samples(samples, cfg: SelectionConfig) -> list[BumpSample]
def prefilter_has_tests(sample) -> bool   # GitHub tree API: any src/test/**/*.java at breakingCommit; cached in data_cache/
def select(cfg, env) -> Selection          # seeded shuffle, then verify candidates in order until N pass
```

**Selection algorithm (reproducible):**
1. Keep `COMPILATION_FAILURE` samples, plus optional config filters (update type, exclude IDs).
2. Sort by ID and shuffle with `random.Random(seed)`. With `prefer_dev_fix: true`, samples that have a developer fix go first, also shuffled.
3. Static prefilter: the project has test sources (GitHub tree, cached). This avoids pulling images for projects with no tests (Phase 0: `a1ff30e0`).
4. Dynamic verification (`env.verify_sample`):
   - Pre: `BUILD SUCCESS` and at least 1 test executed, repeated `pre_passes_required` times (default 1, see A6).
   - Breaking: fails at compile.
   - The breaking log contains no `class file has wrong version` (A5).
5. Stop when N samples pass. Write `selection/<name>.json` with the seed, the ordered candidate list, and for each candidate: `accepted`, or `rejected:<reason>` with a log path. Rejections are recorded, never dropped.

### 4.2 `env/`

```python
class DockerEnv:
    def ensure_image(self, ref) -> ImageInfo                 # pull on demand; records digest + size
    def start(self, image, name) -> Container                # --platform linux/amd64, --network none, sleep infinity, cpu/mem limits
    def export_project(self, container) -> Path              # docker cp /<workdir> to the host workspace (excludes target/ and *.log)
    def sync_in(self, container, workspace, paths)           # put_archive of changed files
    def exec(self, container, cmd, timeout_s) -> ExecResult  # exit code, stdout/stderr to files, wall time, timed_out
    def collect(self, container, glob) -> Path               # surefire-reports/*.xml
    def stop(self, container); def remove_image(self, ref)

class Workspace:   # host copy of the project, the only source of truth for edits
    root: Path                       # results/<run>/<sample>/workspace (git-ignored, deleted after the run unless keep_workspaces)
    def init_baseline(self)          # git init + commit "breaking" (images have no .git, Phase 0)
    def apply(self, edits) -> ApplyResult
    def diff(self) -> str            # unified diff vs the breaking baseline
    def reset(self)

class MavenRunner:
    def compile(self, c) -> BuildResult   # mvn -o -B -q clean test-compile   (main + test code compile)
    def test(self, c) -> TestResult       # mvn -o -B test, then parse surefire XML with junitparser
```

- **Container per sample, kept alive** across iterations (`sleep infinity` + `exec`). This saves the emulated JVM and container startup each time. Before each build the full workspace diff is synced into the container, after resetting the project folder to baseline (`rm` of tracked files + re-extract), so iterations never pick up stale files.
- Compile and test run as two separate commands. Compile covers both main and test code: a repair that breaks test compilation is `compile_fail`.
- **Test-integrity defense:** right before `test`, the original test sources (`src/test/**`) and the original surefire/failsafe config are restored into the container from the baseline. Even an undetected test edit therefore cannot affect the result. The invalid-guard still reports the attempt.
- Timeouts per command come from config (defaults: compile 15 min, test 30 min). A timeout gives `BuildResult(timed_out=True)`, recorded with its reason.
- `cleanup` CLI: remove a run's images, or images not referenced by any unfinished sample (`--keep-selected`).

### 4.3 `llm/`

```python
class LLMClient:
    def __init__(self, cfg: LLMConfig, budget: BudgetTracker, transcript: TranscriptWriter)
    def chat(self, messages, tools=None, **overrides) -> LLMResponse  # tenacity retry on 429/5xx/timeouts
```

- Uses the `openai` SDK with `base_url` and `api_key_env` from config. OpenAI and Ollama (`http://localhost:11434/v1`) differ only in config.
- Every call appends `{request, response, usage, cost_usd, latency_ms, attempt}` to the sample's `llm_transcript.jsonl`.
- Cost comes from a `pricing` table in config (USD per 1M input/output tokens; 0 for local models). An unknown model raises an error at startup instead of silently costing $0.
- `BudgetTracker` (run-wide, persisted in `results/<run>/budget.json`) is checked **before** each call, using an upper-bound estimate of the call's cost. If the call would exceed `max_usd` or `max_tokens`, it raises `BudgetExceeded`. The current sample is finalized as `error: budget_exceeded`, remaining samples are written as `not_run: budget_exceeded`, and the run exits cleanly.

### 4.4 `repair/` (agent loop, plain Python)

A short multi-turn tool-use loop. One **iteration** = the agent explores with read-only tools, then calls `submit_patch` exactly once, and receives feedback.

**Tools given to the agent** (all logged):

| tool | purpose |
|---|---|
| `read_file(path, start, end)` | read workspace files |
| `list_dir(path)` / `search(regex, glob)` | navigate the client code |
| `library_api(class_name, version: "old"\|"new")` | `javap -public` on the jar from `.m2` inside the container; the agent sees the old vs new API without network |
| `submit_patch(edits: [{path, search, replace}], rationale)` | search/replace edits; ends the iteration |

Exploration per iteration is capped at `max_tool_calls_per_iteration` (default 25). Edits are search/replace blocks rather than raw unified diffs, because LLM-written diffs often fail to apply. The framework turns them into the canonical unified diff.

**Loop:**
```
ctx = initial context (sample metadata, updated dependency old→new, breaking compile errors (filtered), optional api_diff)
for i in 1..max_iterations:
    edits = agent.run_iteration(ctx)                      # bounded tool calls
    apply_result = workspace.apply(edits)                 # failure to apply → feedback, iteration counts
    build = maven.compile(); tests = maven.test() if build.ok and test feedback is enabled
    items = [src.collect(IterationContext(...)) for src in feedback_sources]
    save iterations/<i>/{edits.json, patch.diff, compile.log, test.log, surefire/, feedback.md, feedback.json}
    if all(item.passed for item in items): break          # plausible according to the enabled sources
    ctx.append(render_feedback(items))
final = workspace.diff()
```

The final repair is the workspace state after the last iteration. Patches accumulate across iterations, which is how agents usually work. Each iteration also stores its cumulative diff.

**Pluggable feedback (the RQ3 variable):**
```python
class FeedbackSource(Protocol):
    name: str
    def collect(self, ictx: IterationContext) -> FeedbackItem   # passed: bool, text: str, data: dict

registry = {"compile": CompileFeedback, "test": TestFeedback, "snapshot": SnapshotFeedback}  # snapshot = stub
```
- `CompileFeedback`: javac errors (file:line, message, ±3 lines of source), deduplicated and truncated to `max_chars`.
- `TestFeedback`: failing tests with assertion message and top client stack frames, from surefire XML.
- Rendering is deterministic, and the exact text sent is saved in `feedback.md`. That text is what RQ3 compares.
- The config lists `feedback: [compile, test]`. RQ3 only changes it to `[compile, test, snapshot]`.

**Prompts** are versioned files (`repair/prompts/*.md`); their hash is stored in the run metadata. The system prompt states the rules: no edits to tests, the dependency version, or the build config. Invalid attempts are still detected independently (§4.5).

### 4.5 `evaluate/`

```python
def classify(sample, final_build, final_tests, invalid: InvalidReport) -> Outcome
def detect_invalid(sample, repair_patch: str, baseline: Workspace) -> InvalidReport   # list of violations with rule id + hunk
```

The final evaluation runs again in a **fresh container** from the breaking image with only `repair.patch` applied. The in-loop state is not reused, which rules out leftover files.

**Invalid rules** (each a small, unit-tested function over the parsed diff and the parsed `pom.xml` before and after):

| rule id | detects |
|---|---|
| `DEP_VERSION_CHANGED` | the updated artifact's version (direct or via a `${property}`) differs from `newVersion`, or the effective version from `mvn help:effective-pom` differs |
| `DEP_EXCLUDED_OR_REMOVED` | the dependency was removed, given `<exclusions>`, changed to `provided`/`optional`, or the old version was added under another coordinate or in a profile |
| `DEP_ADDED_OLD` | any dependency/dependencyManagement entry adds `previousVersion` of the same groupId |
| `TEST_WEAKENED` / `TEST_UNVERIFIED` (`TEST_ADAPTED` is recorded only) | test changes compared with JavaParser: tests, disabling annotations, assertion kinds per method (assumption A29; replaces `TEST_MODIFIED`) |
| `TEST_DISABLED` | added `@Disabled`, `@Ignore`, `assumeTrue(false)`, … (also checked if the agent puts them in main code via a test-support class) |
| `BUILD_SKIP` | `skipTests`, `maven.test.skip`, `testFailureIgnore`, surefire `<excludes>`/`<includes>`, `-DskipTests` in `.mvn/maven.config` or `.mvn/jvm.config` |
| `BUILD_PLUGIN_CHANGED` | plugins removed or reconfigured: surefire, failsafe, compiler (`<failOnError>`, `<source>`/`<target>` changes), enforcer |
| `NON_SOURCE_CHANGE` | changes outside `src/main/**` and `pom.xml` (warning, not invalid by itself) |

The effective-pom check runs in the container, offline. Any violation makes the outcome `invalid`, and the rule ids go into `outcome.json` and the summary.

### 4.6 `javatools/` (static change analysis)

- **JavaParser**, packaged as a small fat jar with a Dockerfile, run in a native **arm64** `eclipse-temurin:17` container. Static analysis does not need the BUMP image, so it avoids emulation. Built once by `brepair javatools build`.
- Input: the breaking (= pre client code) and repaired versions of the changed files. Output JSON per changed method: signature before/after, changed statements, added/removed method calls (with resolved names where possible), added/removed `try/catch`, catch types, `throw`s, return expressions, literal `null`s, logging calls, field writes, and whether the method appears in the original compile errors.
- Why JavaParser over Spoon: lighter, no classpath required for parsing, and good enough for method-level facts. Spoon's full model needs the dependency classpath, which is heavy to assemble per sample. This choice can be revisited for RQ2 if type resolution is needed.

### 4.7 `snapshot/` (stub now, RQ2 later)

```python
class Target(BaseModel):        # what to observe
    class_name: str; method_sig: str
    role: Literal["api_caller", "changed", "unchanged_control"]

class Snapshot(BaseModel):      # observations of one version
    version: Literal["pre", "repair"]; records: list[Observation]   # args, return, thrown, side-effects, per invocation

class SnapshotDiff(BaseModel):
    target: Target; kind: str; details: dict; severity: Literal["info", "breaking"]

class TargetSelector(Protocol):   def select(self, sample, repair_patch, java_facts) -> list[Target]
class SnapshotCapturer(Protocol): def capture(self, env, container, targets, version) -> Snapshot
class Normalizer(Protocol):       def normalize(self, value: ObservedValue) -> ObservedValue
class SnapshotComparator(Protocol):
    def compare(self, pre: Snapshot, rep: Snapshot, mapping: MethodMapping) -> list[SnapshotDiff]

class NullSnapshot:  # Phase 2 stub: returns empty snapshots/diffs, so the pipeline is wired end-to-end
```

How the four RQ2 situations fit:
- **Only the library call changes:** the target is the client method containing the call (`api_caller`). Compare returns, exceptions and side effects per invocation, over the inputs from existing tests.
- **Client signature changes:** `MethodMapping`, built from the JavaParser facts (same class + name, changed params), maps the pre method to the repaired one. The comparator matches calls by test id + call order, not by signature.
- **Library objects leak into client state:** `Normalizer`s turn library-typed values into comparable forms: configurable per type (`toString`, selected getters, structural field walk with depth limit, or type-only). Library classes themselves change between versions, so raw object equality is never used.
- **Unrelated methods must stay unchanged:** `unchanged_control` targets are a sample of methods the repair did not touch plus changed methods outside the error locations. Any diff in them is flagged as collateral.

Capture mechanism (later): a ByteBuddy `-javaagent` attached through surefire `argLine` in the env (not in the client pom, so the invalid-guard stays meaningful). It records to `target/snapshots/*.jsonl`, which the env collects. The same `env/` hooks (`extra_jvm_args`, `collect`) are added now, so RQ2 needs no env changes.

In the RQ3 loop, `SnapshotFeedback.collect()` captures a pre snapshot once per sample (cached) and a repair snapshot per iteration, then renders the `SnapshotDiff`s as feedback text.

### 4.8 `analysis/` (RQ1)

- `analyze` builds, per plausible repair, `analysis/view.json` + `view.md`:
  - repair vs breaking diff (= vs pre for client code)
  - repair vs developer fix (if `fixes/<id>.patch` exists): file/method overlap, identical-hunk ratio, and a side-by-side
  - JavaParser change facts
  - **pre-labels** from the heuristics below, each with evidence (hunk + rule)
- **Heuristics → candidate error types** (initial taxonomy, refined from the pilot data):

| type id | heuristic signal |
|---|---|
| `RETURN_VALUE_CHANGE` | return expression changed or replaced by a constant/`null`/default |
| `EXCEPTION_SWALLOWED` | new `try/catch` with empty body, only logging, or a broader catch (`Exception`/`Throwable`) |
| `EXCEPTION_TYPE_CHANGE` | different thrown/declared/caught exception type, or wrapping changed |
| `NULL_HANDLING_CHANGE` | null checks added or removed, `Optional` unwrapping changed |
| `FUNCTIONALITY_REMOVED` | statements or calls deleted without replacement; body stubbed (`return null;`, `throw new UnsupportedOperationException`) |
| `SIDE_EFFECT_LOST` | removed calls to logging, I/O, collection/field mutation, listener/registry calls |
| `WRONG_API_SUBSTITUTION` | removed library call replaced by a similarly named call (edit distance on name, same receiver type) with different semantics (manual confirmation) |
| `OVERLY_BROAD_CHANGE` | changed methods not linked to any compile error location |
| `OTHER` | free text |

  A repair can have several labels. The heuristics only pre-fill; the human label is final.
- **Labels store:** `results/<run>/labels.jsonl`, append-only `{sample_id, label, error_types[], note, labeler, timestamp, prelabels_shown}`. The latest record per sample wins; the history is kept.
- **Streamlit app** (`brepair label --run <id>`): a queue of plausible repairs. It shows the build/test summary, side-by-side diffs (repair vs pre, repair vs dev fix), the JavaParser facts, pre-labels with evidence, and the agent's rationale. Inputs: label, error types (multi-select, can add a new type, which is saved to `taxonomy.yaml`), and a note.

### 4.9 `report/`

`brepair report --run <id>` writes `results/<run>/report/`:
- Outcome distribution table + bar chart (CSV + PNG + LaTeX).
- Counts of `plausible → behavior_breaking`, error-type distribution (from labels).
- Invalid-rule breakdown; cost/tokens/time per sample.
- Draft `rq1_report.md` with 2–3 example diffs selected by label.

The statistical tests needed for RQ3 (McNemar/Fisher on paired outcomes, bootstrap CIs) go in `report/stats.py` later.

---

## 5. Data formats

### 5.1 Config (`config/pilot.yaml`)

```yaml
run_id: rq1-pilot-001          # or "auto" → <date>-<shorthash>
seed: 42
bump_root: external/bump
results_root: results
selection:
  name: rq1-pilot
  n: 3
  failure_categories: [COMPILATION_FAILURE]
  update_types: null            # null = all
  prefer_dev_fix: true
  pre_passes_required: 1
  require_tests: true
  exclude_ids: []
env:
  platform: linux/amd64
  network: none
  maven_offline: true
  cpus: 4
  memory_gb: 6
  parallel_samples: 1
  timeouts_s: {compile: 900, test: 1800, verify: 2400}
  keep_images: false
  keep_workspaces: true
llm:
  provider: openai              # informational only; behavior depends on base_url
  base_url: https://api.openai.com/v1
  api_key_env: OPENAI_API_KEY
  model: <OPENAI_MODEL>
  temperature: 0.0
  seed: 42
  max_output_tokens: 4096
  pricing: {"<OPENAI_MODEL>": {input_per_1m: 0.0, output_per_1m: 0.0}}   # must be filled
repair:
  max_iterations: 5
  max_tool_calls_per_iteration: 25
  feedback: [compile, test]
  feedback_max_chars: 6000
  prompt_version: v1
budget:
  max_usd: <__>
  max_tokens: 5_000_000
snapshot:
  enabled: false
  impl: null                    # "null" stub in Phase 2, "bytebuddy" in RQ2
```

### 5.2 Run folder

```
results/<run_id>/
  run.json              config snapshot (resolved), git commit hash + dirty flag, framework version,
                        prompt hashes, python/package versions, host info, started/finished
  budget.json           running totals: usd, input/output tokens, calls
  selection.json        copy of the selection used
  summary.jsonl         one line per sample (written/updated when the sample finishes)
  summary.csv           same, flattened
  labels.jsonl          RQ1 manual labels
  report/
  <sample_id>/
    status.json         {stage: verified|repaired|evaluated|analyzed, state: done|error|not_run, reason, config_hash}
    sample.json         BumpSample + image digests
    verify/             pre.log, pre-surefire/, breaking.log, timings
    llm_transcript.jsonl
    iterations/<i>/     edits.json, patch.diff (cumulative), compile.log, test.log, surefire/, feedback.md, feedback.json, timing.json
    repair.patch        final diff vs breaking
    eval/               compile.log, test.log, surefire/, invalid.json
    outcome.json        outcome, invalid rules, iterations used, tests run/failed, time per stage, tokens, cost
    analysis/           view.json, view.md, java_facts.json, prelabels.json
    workspace/          (optional) project copy with git baseline
```

### 5.3 `summary.jsonl` record

```json
{"run_id":"rq1-pilot-001","sample_id":"0305beaf…","project":"pdb",
 "dependency":"mysql:mysql-connector-java","from":"5.1.49","to":"8.0.28","update_type":"major",
 "has_dev_fix":true,"state":"done","reason":null,
 "outcome":"plausible","invalid_rules":[],"iterations":3,
 "tests_total":120,"tests_failed":0,"files_changed":1,"lines_added":2,"lines_removed":2,
 "input_tokens":53210,"output_tokens":4120,"cost_usd":0.41,
 "time_s":{"verify":260,"repair":1450,"evaluate":300},
 "behavior_label":null,"error_types":[]}
```

`behavior_label` and `error_types` are joined from `labels.jsonl` when the report is built.

### 5.4 Resume and caching

- The **config hash** covers the fields that change results (llm, repair, env build flags, prompt hash), not run_id or paths.
- A step skips a sample when its `status.json` stage is `done` with the same config hash. `--force` / `--retry-errors` override this.
- If the config hash changed for a finished sample, the run refuses to continue unless `--force`, so one run never mixes configs.
- Writes are atomic (temp file + rename). `summary.jsonl` is rebuilt from the per-sample `outcome.json` files, so a crash cannot corrupt it.
- Every sample that does not finish has `state: error|not_run` and a `reason` (`docker_pull_failed`, `pre_failed`, `timeout:test`, `llm_error:<type>`, `budget_exceeded`, …). Report tables include these rows.

---

## 6. How RQ2 and RQ3 plug in

| Need | Where | Change required later |
|---|---|---|
| Observe behavior | `snapshot.SnapshotCapturer` | add `bytebuddy` impl + agent jar; env already supports `extra_jvm_args` and `collect` |
| Choose what to observe | `snapshot.TargetSelector` | uses existing `javatools` facts + compile error locations |
| Compare | `SnapshotComparator` + `Normalizer`s | new code, no changes to other modules |
| RQ2 evaluation | new `evaluate/snapshot_detect.py` | run on finished RQ1 runs; ground truth = RQ1 labels |
| RQ3 treatment | `repair.feedback: [compile, test, snapshot]` | `SnapshotFeedback` source only |
| RQ3 comparison | two runs with the same selection, seed and model | `report/stats.py` (paired tests) |

The RQ1 manual labels double as the RQ2 ground truth, which is why the labels store keeps provenance.

---

## 7. Tech stack decisions

All v1.md defaults are kept, with these additions:
- **JavaParser** chosen over Spoon (§4.6).
- **eclipse-temurin arm64** image for javatools, to avoid emulation for static analysis.
- **GitHub REST API** (unauthenticated or `GITHUB_TOKEN`) for the test-presence prefilter. It reads public repo trees only, and results are cached.
- No SQLite: JSONL/CSV is enough at this scale (hundreds of samples).

---

## 8. Testing the framework

- Unit tests: config validation, BUMP loader, the selection seed is deterministic, every invalid rule (fixture diffs and poms, including tricky cases like version via property and dependencyManagement), outcome classification, the surefire parser, feedback rendering, resume logic, budget cutoff.
- Fakes: `FakeDockerEnv` and `FakeLLM` (scripted responses), so the loop is tested without Docker or cost.
- One `@pytest.mark.integration` test that runs `verify` on a small real sample.
- `ruff` + `pytest` must pass before each phase report.

---

## 9. Risks and open issues

| # | Risk | Impact | Mitigation |
|---|---|---|---|
| R1 | Emulation makes each build/test cycle 1–5 min | pilot takes hours; larger N slow | keep-alive containers, compile before tests, `parallel_samples` 2–3; later a native amd64 machine (cloud VM) via the same config |
| R2 | Pre images that fail locally (Phase 0: `0a11c040`) | smaller pool, may lose dev-fix samples | verify all candidates up front; record rejection reasons; report the pool size |
| R3 | Flaky tests | false `test_fail`/plausible | option to require 2 pre passes; on a final test failure, rerun failing tests once and record flakiness |
| R4 | Breakages not fixable from client code (JDK mismatch) | wasted budget, skewed outcomes | detect `class file has wrong version` at selection time and exclude it |
| R5 | Agent edits tests or the pom in subtle ways | inflated success | independent invalid rules + effective-pom check + restoring tests before evaluation + fresh container for the final eval |
| R6 | Few dev fixes (10, at most 9 usable) | weak ground truth | `prefer_dev_fix` in the pilot; in general, label against pre-version semantics, not the dev fix |
| R7 | "Behavior-breaking" is a judgment call in RQ1 | label validity | evidence-based pre-labels, `unsure` label, record rationale; a second labeler on a subset is advisable for the paper |
| R8 | Behavior is defined relative to pre, which uses the *old* library | some differences are caused by the library, not the repair | taxonomy note: a library-caused difference is not a repair error; flag it as `library_semantics` in labels |
| R9 | LLM nondeterminism even at temperature 0 | reproducibility | log seed and system fingerprint; for RQ3 use several repetitions per sample (k configurable) |
| R10 | Long logs or large projects exceed the context window | truncated feedback | deterministic truncation with `max_chars`; the agent retrieves more with tools |
| R11 | `.m2` lacks sources jars offline | agent can't read library sources | `library_api` via `javap` on the jars (available offline) |
| R12 | Multi-module projects | build commands and diff paths vary | run Maven at the root (as BUMP does); surefire reports are collected recursively |
| R13 | Disk | images 0.5–1.5 GB each | pull per sample, remove when the sample is done unless `keep_images` |

## 10. Phase 2 plan (after approval)

1. `uv` project, config, store, dataset, plus unit tests.
2. env + verify + `select` on 1 sample.
3. llm + repair loop with compile/test feedback; evaluate + invalid guard.
4. javatools + analysis view (heuristics may stay minimal until Phase 3).
5. End-to-end on 1 sample with OpenAI; show the per-sample folder.
