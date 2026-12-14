"""Single YAML config, validated with pydantic."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator


class SelectionConfig(BaseModel):
    name: str = "rq1-pilot"
    n: int = 3
    failure_categories: list[str] = ["COMPILATION_FAILURE"]
    update_types: list[str] | None = None
    prefer_dev_fix: bool = True
    pre_passes_required: int = 2
    min_tests: int = 1
    include_ids: list[str] = []  # verified first, in this order, before the seeded shuffle
    exclude_ids: list[str] = []
    max_candidates: int = 40  # stop verifying after this many candidates (cost guard)
    github_fallback: bool = True  # only used when the pre run yields no test count at all


class EnvConfig(BaseModel):
    platform: str = "linux/amd64"
    network: Literal["none", "bridge"] = "none"
    maven_offline: bool = True
    cpus: float = 4
    memory_gb: float = 6
    max_local_images: int = 5
    timeouts_s: dict[str, int] = {"compile": 900, "test": 1800, "verify": 2400, "tool": 120}
    keep_images: bool = False
    keep_workspaces: bool = True
    rerun_failed_tests: bool = True
    m2_supplement: bool = True  # A23: complete the breaking image's offline repo with the pre image's artifacts
    dev_fix_check: bool = True  # A24: during selection, build+test the developer fix; failing -> rejected (filter)
    coverage: bool = True  # A25: JaCoCo run on the evaluated repair -> coverage of the changed lines/methods


class Pricing(BaseModel):
    input_per_1m: float
    output_per_1m: float
    cached_input_per_1m: float | None = None  # cache reads
    cache_write_per_1m: float | None = None  # cache writes (Anthropic); None = same as input


class LLMConfig(BaseModel):
    provider: Literal["openai", "anthropic"] = "openai"  # openai = any OpenAI-compatible endpoint (incl. Ollama)
    base_url: str | None = None  # None = provider default
    api_key_env: str = "OPENAI_API_KEY"
    model: str
    temperature: float | None = None  # None = not sent (Claude Opus 5.5 rejects sampling params)
    seed: int | None = None  # None = not sent (not supported by the Anthropic API)
    max_output_tokens: int = 16000
    reasoning_effort: str | None = None  # OpenAI reasoning_effort / Anthropic output_config.effort
    thinking_display: str | None = None  # Anthropic: "summarized" keeps a readable thinking summary in the transcript
    prompt_caching: bool = True  # Anthropic automatic prompt caching
    request_timeout_s: int = 300
    max_retries: int = 5
    pricing: dict[str, Pricing]

    def tag(self) -> dict:  # keys = LLM_TAG_KEYS
        """Identity of the model that produced a result; stored on every run/repair/outcome record."""
        return {"llm_provider": self.provider, "llm_base_url": self.base_url, "llm_model": self.model,
                "llm_reasoning_effort": self.reasoning_effort}

    @model_validator(mode="after")
    def _pricing_known(self) -> LLMConfig:
        if self.model not in self.pricing:
            raise ValueError(f"no pricing entry for model {self.model!r}; add it to llm.pricing (0 for local models)")
        return self


NO_LLM_TAG = {"llm_provider": None, "llm_base_url": None, "llm_model": None, "llm_reasoning_effort": None}
LLM_TAG_KEYS = tuple(NO_LLM_TAG)


class ImportConfig(BaseModel):
    """A27: evaluate repairs published by other papers (no LLM calls)."""
    source: Literal["byam"] = "byam"
    path: Path = Path("external/bacardi")  # clone of the replication package (commit recorded in run.json)
    outcomes: list[str] = ["BUILD_SUCCESS", "TEST_FAILURE"]  # the paper's own outcome classes to import
    prompts: list[str] | None = None  # None = all
    models: list[str] | None = None  # None = all
    dedupe: bool = True  # identical patches for the same sample are evaluated once and linked
    coverage_only_if_passed: bool = True  # JaCoCo run only for repairs whose tests pass (RQ1 needs it there)
    keep_workspaces: bool = False  # per-repair eval workspaces are large; logs, patch and outcome are kept


class RepairConfig(BaseModel):
    max_iterations: int = 5
    max_tool_calls_per_iteration: int = 25
    feedback: list[str] = ["compile", "test"]
    feedback_max_chars: int = 6000
    tool_output_max_chars: int = 12000
    prompt_version: str = "v1"


class BudgetConfig(BaseModel):
    max_usd: float
    max_tokens: int = 5_000_000


class SnapshotConfig(BaseModel):
    enabled: bool = False
    impl: str = "null"


class Config(BaseModel):
    run_id: str
    seed: int = 42
    bump_root: Path = Path("external/bump")
    results_root: Path = Path("results")
    cache_root: Path = Path("data_cache")
    selection: SelectionConfig = Field(default_factory=SelectionConfig)
    env: EnvConfig = Field(default_factory=EnvConfig)
    llm: LLMConfig | None = None  # None = run without an LLM (import runs)
    imports: ImportConfig | None = None
    repair: RepairConfig = Field(default_factory=RepairConfig)
    budget: BudgetConfig
    snapshot: SnapshotConfig = Field(default_factory=SnapshotConfig)

    def result_hash(self) -> str:
        """Hash of the fields that change repair results (not run_id/paths/budget)."""
        relevant = {
            "llm": self.llm.model_dump(exclude={"api_key_env", "request_timeout_s", "max_retries", "pricing"})
            if self.llm else None,
            "imports": self.imports.model_dump(include={"source", "outcomes", "prompts", "models"}, mode="json")
            if self.imports else None,
            "repair": self.repair.model_dump(),
            "env": self.env.model_dump(include={"platform", "network", "maven_offline", "rerun_failed_tests",
                                                "m2_supplement"}),
            "snapshot": self.snapshot.model_dump(),
            "prompt": prompt_hash(self.repair.prompt_version),
        }
        return hashlib.sha256(json.dumps(relevant, sort_keys=True, default=str).encode()).hexdigest()[:16]


def prompt_hash(version: str) -> str:
    d = Path(__file__).parent / "repair" / "prompts"
    h = hashlib.sha256()
    for p in sorted(d.glob(f"{version}_*.md")):
        h.update(p.name.encode())
        h.update(p.read_bytes())
    return h.hexdigest()[:16]


def load_config(path: Path) -> Config:
    data = yaml.safe_load(Path(path).read_text())
    return Config.model_validate(data)
