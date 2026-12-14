# Phase 0 report: environment and dataset check

Date: 2026-12-06 · LLM cost so far: **$0.00** (no LLM calls yet)

## Host environment

| Item | Value |
|---|---|
| Machine | Apple M3 Pro (arm64), macOS |
| Free disk | ~87 GB on `/` after Phase 0 |
| Docker | 29.2.1, VM: aarch64, 11 CPUs, ~12 GB RAM |
| Docker disk already used (other projects) | 53.5 GB images (38 GB reclaimable), 34.7 GB build cache (21 GB reclaimable) |
| Python | `/opt/homebrew/bin/python3` |
| `uv` | **not installed**; needed from Phase 2 (`brew install uv`) |

## BUMP clone

`external/bump` (shallow clone, 2.5 GB, mostly `reproductionLogs/` and `workflowLogs/`). There are 571 JSON files in `data/benchmark/`.

## Q1: What is inside an image

Checked on `a1ff30e0…-pre` (jooq-meta-postgres-flyway) and `0a11c040…-pre` (simplelocalize-cli).

| Item | Finding |
|---|---|
| Base OS | Alpine Linux |
| Working dir | `/<project-name>`, e.g. `/jooq-meta-postgres-flyway`; equals `Config.WorkingDir` |
| Project source | in the working dir: `pom.xml`, `src/`, a leftover `target/` and a `<breakingCommit>.log` from the original reproduction |
| `.git` | **not present**, so the framework must `git init` a baseline itself to diff repairs |
| Default command | `sh -c "mvn clean test -B \| tee %s.log"` (no entrypoint) |
| Maven / JDK | Apache Maven 3.9.2, OpenJDK 11.0.19 (Alpine build) |
| Maven repo | `/root/.m2/repository` is pre-populated; no `settings.xml` |
| Offline | **Works.** `mvn -o -B clean test` under `docker run --network none` resolves everything on both pre and breaking images |

## Q2: Architecture and emulation cost

Images are **linux/amd64 only** (single-platform manifest, `Architecture=amd64`). On this M3 they run under emulation (`--platform linux/amd64`).

| Sample | Image | Mode | Wall time (incl. container start) | Result |
|---|---|---|---|---|
| a1ff30e0 jooq-meta 3.16.6→3.17.3 | pull pre+breaking | – | 47 s | 534 MB + 526 MB |
| a1ff30e0 | pre | offline | 39 s (Maven 24.6 s) | BUILD SUCCESS, **0 tests** |
| a1ff30e0 | breaking | offline | 31 s | COMPILATION ERROR (as expected) |
| 0a11c040 snakeyaml 1.24→2.0 | pre | offline | 199–248 s | **BUILD FAILURE**: forked test JVM crashed (exit 2) in `SimplelocalizeCliCommandTest` |
| 0a11c040 | pre | online, default cmd | 242 s | **BUILD FAILURE**: 69 tests, 1 error |

BUMP's recorded native time for 0a11c040 pre is 28 s (`RQData/image-execution-times.json`). Emulation is therefore roughly **5–9× slower**. Plan on about 1–5 min per compile+test cycle. With `max_iterations=5`, one sample needs up to about 12 cycles (pre verification, breaking, 5 × (compile, test), and the final check), so **10–60 min per sample**.

## Q3: `fixes/` and `RQData/`

**`fixes/`** has 10 `.patch` files named `<breakingCommit>.patch`. They were added in upstream commit "WIP: Add gold standard patches (#200)" and are not documented in the README. All 10 are `COMPILATION_FAILURE` updates. They are client-side diffs (for example, an import changed from `com.mysql.jdbc...` to `com.mysql.cj.jdbc...`), so they are **developer/gold fixes and usable as RQ1 ground truth**, but they cover only 10 of the 235 compilation failures.

| breakingCommit | project | dependency | update |
|---|---|---|---|
| 0305beaf | pdb | mysql-connector-java | 5.1.49 → 8.0.28 |
| 0a11c040 | simplelocalize-cli | snakeyaml | 1.24 → 2.0 |
| 0abf7148 | biapi | jasperreports | 6.18.1 → 6.19.1 |
| 11be71ab | camunda-platform-7-mockito | spring-context | 5.3.23 → 6.0.2 |
| 1ef97ea6 | flink-faker | datafaker | 1.3.0 → 1.4.0 |
| 28be199c | license-maven-plugin | maven-dependency-tree | 2.2 → 3.1.0 |
| 979d6237 | guice | struts2-core | 2.3.37 → 2.5.30 |
| b8f92ff3 | flacoco | maven-surefire-common | 3.0.0-M5 → 3.0.0-M7 (3 files) |
| c7c9590a | scoverage-maven-plugin | doxia-site-renderer | 1.0 → 1.11.1 |
| dbdc7d2c | ci-sauce | plexus-archiver | 4.2.7 → 4.4.0 |

**`RQData/`** has data for the BUMP paper's RQs, not fixes:

| File | Content |
|---|---|
| `image-execution-times.json` | per commit: pre/breaking native run time (ms) and image size (bytes) |
| `test-types.json` | per commit: total tests, failures, errors, skipped (useful to pre-filter samples **with tests**) |
| `compilation-error-count.csv` | counts of javac error messages (`cannot find symbol` 1950, `cannot access` 419, …) |
| `japicmp-results.json`, `japicmp-revapi-analysis-results.json` | per commit: API-diff results and the compiler error lines linked to the breaking elements (useful as agent context and for RQ2 classification) |
| `dep-diff.json` | per commit: dependencies added and removed between pre and breaking |
| `grouped-dependencies.csv` | per dependency: number of projects and files |

`image_metadata.json` (repo root) gives `.m2` and project folder sizes per image.

## Q4: Counts

**failureCategory (571):** COMPILATION_FAILURE 235 · TEST_FAILURE 188 · ENFORCER_FAILURE 121 · DEPENDENCY_LOCK_FAILURE 14 · WERROR_FAILURE 8 · DEPENDENCY_RESOLUTION_FAILURE 5

**versionUpdateType (571):** major 214 · other 179 · minor 151 · patch 27
→ within COMPILATION_FAILURE (235): major 122 · other 57 · minor 55 · patch 1

**javaVersionUsedForReproduction:** 11 for all 571 (including all 235 compilation failures)

COMPILATION_FAILURE spans 81 of the 153 projects.

## Findings that affect the design

1. **Some pre images have no tests** (a1ff30e0 runs 0 tests). Every repair of such a project is trivially "plausible", which is useless for RQ1. Selection must require at least 1 test executed in the pre run (pre-filter with `test-types.json`, confirm by running).
2. **Some pre images do not pass on this machine** (0a11c040 has 1 test error under emulation, online or offline). This confirms the "verify, don't assume" rule: selection must run each candidate pre image and keep only those with BUILD SUCCESS and tests > 0. Unfortunately this excludes one of the 10 gold-fix samples.
3. **Some breakages may not be repairable in client code.** In a1ff30e0, jOOQ 3.17 errors are mostly `cannot access`, which is consistent with a class-file version mismatch (the library targets Java 17, the image has Java 11). Detection: parse `class file has wrong version` from the breaking log and flag those samples.
4. **No `.git` in the images**, so the env runner should snapshot the source tree (`git init` + commit inside the copy) to compute repair diffs.
5. **Run time dominates.** The pilot (N=3) is feasible; larger N needs parallel containers (11 CPUs, 12 GB RAM, so about 2–3 at a time) or a native amd64 machine.
6. **Disk.** About 0.5–1.5 GB per image. All Phase 0 images were removed (`docker rmi`). The framework will have a `cleanup` command.
