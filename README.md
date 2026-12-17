# behavioral-repair

A research framework that tests whether behavioral snapshots detect, and help avoid, behavior-breaking LLM repairs of breaking dependency updates (BUMP benchmark). The task spec is in `../v1.md`, the architecture in [docs/design.md](docs/design.md), and decisions in [docs/assumptions.md](docs/assumptions.md).

## Research questions

- **RQ1:** What types of behavioral errors do agent repairs make that still compile and pass the existing tests? (Goal: a taxonomy, e.g. return values, exceptions.)
- **RQ2:** To what extent can behavioral snapshots detect incorrect repairs that still compile and pass the existing test suite?
- **RQ3:** Does adding snapshot differences to the agent's feedback loop increase the rate of behavior-preserving repairs, compared with compile and test feedback only?

RQ1 data comes from our own agent and from imported published repairs (A27). Byam is single-shot prompting, not an agent, so every RQ1 record is labeled by its source (`source`, `paper`, `model`, `prompt`) and Byam results are never pooled silently with agent results.

## Status

- [x] Phase 0: environment and dataset check, see [docs/phase0-report.md](docs/phase0-report.md)
- [x] Phase 1: design doc, see [docs/design.md](docs/design.md)
- [x] Phase 2: skeleton + one sample end-to-end, see [docs/phase2-report.md](docs/phase2-report.md)
- [ ] Phase 3: RQ1 pilot (Streamlit labeling app and report scripts come in this phase)

## Install

Requirements: macOS/Linux, Docker Desktop running, [`uv`](https://docs.astral.sh/uv/) (`brew install uv`), git.

```bash
cd behavioral-repair
git clone --depth 1 https://github.com/chains-project/bump.git external/bump
git clone --depth 1 https://github.com/chains-project/bacardi.git external/bacardi   # Byam's published repairs (import runs, A27)
uv sync                      # creates .venv from uv.lock (Python 3.12)
uv run brepair javatools-build   # builds the JavaParser jar in a native maven:3.9-eclipse-temurin-17 container
echo 'GEMINI_API_KEY=...' > .env   # the key named by llm.api_key_env in the config (chmod 600; git-ignored)
```

Maven and the JDK come from the BUMP Docker images; nothing Java-related is installed on the host.

## Configure

One YAML file per run (see `config/pilot.yaml`, fully commented). Most important keys:

| key | meaning |
|---|---|
| `run_id` | output folder `results/<run_id>/` |
| `seed` | sample order (selection is reproducible) |
| `selection.n`, `pre_passes_required`, `min_tests` | how many samples; pre image must pass twice with ≥1 test |
| `env.max_local_images` | at most this many BUMP images on disk (LRU eviction) |
| `llm.provider`, `llm.base_url`, `llm.api_key_env`, `llm.model`, `llm.pricing` | `openai` = any OpenAI-compatible endpoint (currently Gemini `https://generativelanguage.googleapis.com/v1beta/openai/`, `gemini-3.8-flash`, free tier, for pipeline testing; Ollama: `http://localhost:11434/v1`, price 0); `anthropic` = Claude via the Anthropic SDK. A run folder is bound to one provider/model: change `run_id` when switching models. |
| `llm.max_retries` | our own counted retries for per-minute 429/5xx/connection errors (logged per call); daily limits, unavailable models and model substitution stop the run (A26) |
| `env.m2_supplement`, `env.dev_fix_check`, `env.coverage` | offline-repo completion from the pre image (A23), developer-fix check in selection, a failing dev fix rejects the sample (A24), JaCoCo coverage of changed lines in evaluation (A25) |
| `imports` (no `llm` section) | import run: evaluate repairs published by another paper (`source: byam`, `path: external/bacardi`, `outcomes`, `prompts`, `models`), no LLM calls (A27) |
| `repair.max_iterations`, `repair.feedback` | loop length; feedback sources (`compile`, `test`; `snapshot` later for RQ3) |
| `budget.max_usd`, `budget.max_tokens` | hard cap per run; the run stops cleanly when reached |

## Run

Each step is resumable: re-running skips finished samples; failures are recorded with a reason. A finished sample is not overwritten if the config changed (use a new `run_id` or `--force`).

```bash
uv run brepair select   -c config/phase2.yaml   # verify candidates on this machine, write selection.json
uv run brepair repair   -c config/phase2.yaml   # agent loop (LLM cost!)
uv run brepair evaluate -c config/phase2.yaml   # fresh-container rebuild, invalid detection, outcome
uv run brepair analyze  -c config/phase2.yaml   # RQ1 view: diffs, dev-fix comparison, pre-labels
uv run brepair summary  -c config/phase2.yaml   # rebuild + print summary
uv run brepair run      -c config/phase2.yaml   # all of the above
uv run brepair cleanup  -c config/phase2.yaml [--all-images]   # remove leftover containers/images
```

Import run (published repairs, no LLM calls, A27):

```bash
uv run brepair select         -c config/rq1-byam-logback.yaml   # same selection checks (incl. dev-fix filter)
uv run brepair import-repairs -c config/rq1-byam-logback.yaml   # convert -> patch, evaluate, analyze (resumable)
uv run brepair imports-list   -c config/rq1-byam-logback.yaml   # passing (RQ1), passing-but-invalid, test failures (RQ2), disagreements
uv run brepair reclassify     -c config/rq1-byam-logback.yaml   # re-run invalid rules after a rule change (no rebuild)
```

Options: `--sample <id>` (repeatable) to restrict to samples, `--force` to redo, `--retry-errors` for samples that errored.

Long runs: keep the Mac awake (`caffeinate -i uv run brepair run -c ...`); a sleeping laptop stalls LLM calls and inflates every timing.

### Troubleshooting

- `ModuleNotFoundError: No module named 'brepair'`: macOS has set the `hidden` flag on files in `.venv` (seen in `~/Documents`), and Python skips hidden `.pth` files. Fix: `chflags -R nohidden .venv`.
- Groq free tier: 8K tokens/minute also caps a single request at 8K tokens (HTTP 413 `Request too large`); long repair conversations need Groq's Dev tier.
- Gemini free tier: request limits per minute/day are per Google Cloud project and shown only in AI Studio (https://aistudio.google.com/rate-limit); a daily quota error stops the run as `provider_error`. Gemini rejects `seed` (keep `seed: null`).
- OpenRouter free models: 50 requests/day (1,000 with USD 10 credits); a repair can use 20-40 requests. A `provider_error` reason in the summary means the run stopped on the provider, not on the repair.

## Outputs

```
results/<run_id>/
  run.json  budget.json  selection.json  summary.jsonl  summary.csv  run.log
  <sample_id>/
    status.json  sample.json  verify/  libs/{old,new}/  initial_prompt.md  llm_transcript.jsonl
    iterations/NN/{edits.json, patch.diff, compile.log, test.log, surefire/, feedback.md, feedback.json, timing.json}
    repair.json  repair.patch  eval/{compile.log, test.log, test_rerun.log, invalid.json, ...}  outcome.json
    analysis/{view.md, view.json, java_facts.json, prelabels.json}  workspace/
    imports/<patch_id>/{repair.json, repair.patch, eval/, outcome.json, analysis/, status.json}   # import runs
  imports.csv  rq1_candidates.csv  rq1_flaky.csv  test_only_passing.csv  passing_but_invalid.csv  rq2_test_failures.csv  # import runs (A30)
```

## Development

```bash
uv run pytest            # unit tests (fake Docker + fake LLM; no cost)
uv run ruff check src tests
```

## Layout

```
src/brepair/   config, store, dataset, env, llm, repair, evaluate, imports, snapshot (RQ2 stub), analysis, javatools, cli
javatools/     JavaParser change-fact extractor + test-strength facts for TEST_ADAPTED/WEAKENED (A29) (Java 17, built in Docker)
config/        run configs
tests/         pytest
external/bump/ BUMP benchmark (git clone, not modified, git-ignored)
external/bacardi/ Byam replication package (git clone, read-only, git-ignored)
docs/          phase reports, design, assumptions
```

## Data sources

- Breaking dependency updates and Docker images: BUMP (https://github.com/chains-project/bump).
- Imported single-shot repairs (`results/rq1-byam-batch1/**/repair.patch`): Byam's replication package (https://github.com/chains-project/bacardi). These are Byam's LLM outputs, re-evaluated here; they are not repairs produced by this framework.
- `results/` holds only selected, committed summaries; full build logs, Docker images and Maven caches are not in the repository.
