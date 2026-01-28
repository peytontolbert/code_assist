from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import BaseModel, Field
import importlib.resources as ilr

try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None


class OpenAISettings(BaseModel):
    # Master switch for using OpenAI-compatible agents/planners.
    # When false, the orchestrator will not route to OpenAI even if keys are present.
    enabled: bool = False
    base_url: str = "https://api.openai.com"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    temperature: float = 0.0
    max_tokens: int = 1400
    timeout_seconds: int = 120
    # {"model": {"input_per_1m": 0.15, "output_per_1m": 0.60}}
    price_table: dict[str, dict[str, float]] = Field(default_factory=dict)


class HFLocalSettings(BaseModel):
    # Prefer an available model in /data/checkpoints by default.
    model_id: str = "meta-llama/Llama-3.2-3B-Instruct"
    cache_dir: str = "/data/checkpoints"
    local_files_only: bool = True
    device: str | None = None  # "cpu" | "cuda" | "auto"
    # Optional hard override for the runner Python (used by CLI background runs).
    runner_python: str | None = None
    # If True, fail fast when CUDA is unavailable.
    require_cuda: bool = True
    max_new_tokens: int = 512
    temperature: float = 0.2
    context_chunk_chars: int = 8000
    # If >0, use tokenizer-based chunking with this max token count per chunk.
    # Falls back to char-based chunking when 0.
    context_chunk_tokens: int = 0


class RoutingSettings(BaseModel):
    preferred_agents: list[str] = Field(default_factory=lambda: ["openai_compat", "hf_local"])


class DomainKnowledgeSettings(BaseModel):
    """
    Opt-in domain knowledge injection into context packs.

    Purpose: make the "oracle"/agent grounded in repo-local specs/ADRs/design docs and
    dependency manifests (without requiring network access).

    Note: This includes BOTH:
    - `docs/` = Repository documentation (user-facing docs like CLI.md, AGENTS.md)
    - `spec/` = Orchestrator/task metadata (contracts, objective contracts, task-specific specs)
    
    These are kept separate: `spec/` is orchestrator sandbox metadata, `docs/` is actual repo docs.
    """

    enabled: bool = True
    # Globs are matched against git-tracked relative paths (POSIX).
    # Includes both repository docs (docs/) and orchestrator specs (spec/).
    include_globs: list[str] = Field(
        default_factory=lambda: [
            "docs/**/*.md",  # Repository documentation (user-facing)
            "spec/**/*.md",  # Orchestrator/task metadata (contracts, objective contracts)
            "adr/**/*.md",
            "adrs/**/*.md",
            "design/**/*.md",
            "rfc/**/*.md",
            "README.md",
        ]
    )
    # Small set of "pinned" docs included regardless of retrieval score.
    # Prioritizes orchestrator specs (spec/) and README.
    always_include_globs: list[str] = Field(default_factory=lambda: ["spec/**/*.md", "README.md"])
    tracked_only: bool = True
    include_dependency_manifests: bool = True
    # Hard caps to keep context packs (and thus prompts) bounded.
    max_files: int = 25
    max_file_bytes: int = 120_000
    top_k_snippets: int = 8
    max_excerpt_chars: int = 4000


class OrchestratorDocsSettings(BaseModel):
    """
    Orchestrator-generated (AI-produced) specs.

    These live under `.code_assist/orchestrator_docs/` (not git-tracked) and are intended to help 
    the orchestrator/agents stay grounded in *self-produced* knowledge without confusing it with:
    - `docs/` = Repository documentation (user-facing, git-tracked)
    - `spec/` = Task-specific orchestrator metadata (contracts, objective contracts)
    
    This is a third category: orchestrator-internal generated documentation.
    """

    enabled: bool = True
    # Relative to repo root; should typically be under `.code_assist/`.
    root_dir: str = ".code_assist/orchestrator_docs"
    include_globs: list[str] = Field(default_factory=lambda: ["**/*.md", "**/*.txt", "**/*.json"])
    max_files: int = 15
    max_file_bytes: int = 120_000
    max_excerpt_chars: int = 4000


class WorldModelSettings(BaseModel):
    """
    Persistent, structured repo state summary ("world model").

    Stored in SQLite and injected into context packs to make agent behavior more grounded and
    less dependent on re-deriving repo structure every attempt.
    """

    enabled: bool = True
    # Bounds to keep this deterministic/cheap.
    max_python_files: int = 500
    max_file_bytes: int = 200_000
    max_import_edges: int = 5_000
    max_test_files: int = 500
    max_spec_files: int = 200
    max_spec_blocks: int = 500
    # Richer v2 world model bounds.
    max_python_modules: int = 800
    max_internal_edges: int = 5_000
    max_repo_graph_nodes: int = 800
    max_spec_index_items: int = 400
    max_impact_items: int = 800


class PlanningSearchSettings(BaseModel):
    """
    Optional planning-time search phase.

    Flow (high-level):
    - Planner proposes a small set of search patterns (read-only intent).
    - Orchestrator executes bounded, deterministic searches inside the repo.
    - Results are embedded into the planning context pack before the final plan is proposed.
    """

    enabled: bool = False
    max_patterns: int = 8
    max_hits_per_pattern: int = 50
    timeout_seconds: int = 8


class PlanningParallelSettings(BaseModel):
    """
    Optional parallel planner candidates.

    When enabled, multiple planners are run in parallel against the same planning
    context pack. The orchestrator selects the best plan by PlanLint + tie-breakers.
    """

    enabled: bool = False
    # Ordered list of planner names to try in parallel. If empty, the explicit
    # planner argument (if any) is used as the only candidate.
    planners: list[str] = Field(default_factory=list)
    # Cap on parallel workers to keep this bounded/deterministic.
    max_workers: int = 3


class PathRiskRule(BaseModel):
    glob: str
    penalty: float = 0.1


class OracleConfidenceSettings(BaseModel):
    """
    Oracle Confidence Model (OCM) policy settings.

    The orchestrator computes a confidence score and can optionally enforce a minimum threshold.
    """

    enabled: bool = True
    minimum_required: float = 0.0


class OracleCoverageBudgetSettings(BaseModel):
    """
    "Coverage as a contract" budgets.

    These are best-effort and enforced at the orchestrator level: a task can FAIL even if gates PASS
    when coverage is too thin.
    """

    enabled: bool = True
    min_acceptance_blocks: int = 0
    min_invariant_blocks: int = 6
    min_golden_trace_cases: int = 0
    min_differential_cases: int = 0
    min_fuzz_iterations: int = 0
    # Optional line-coverage threshold in [0,1]. When set, pytest gates are wrapped under coverage.py
    # (best-effort, local runs only) and PASS can be downgraded if coverage is below threshold.
    # If coverage tooling/artifacts are missing, the run reports coverage_threshold_unavailable=true
    # but does not fail solely due to missing tooling.
    coverage_threshold: float | None = None
    critical_module_globs: list[str] = Field(default_factory=list)


class OracleResolutionSettings(BaseModel):
    """
    Oracle Resolution (A1): policies for making objectives verifiable and for capturing
    structured "what's missing?" questions when oracles are too weak.
    """

    enabled: bool = True
    # Which task types should auto-draft a failing objective contract when one is not provided.
    # Default preserves current behavior (feature tasks only).
    draft_contract_for_task_types: list[str] = Field(default_factory=lambda: ["feature"])
    # Additionally draft a contract when act_on_pass is used (baseline PASS but we still want to change behavior).
    draft_contract_when_act_on_pass: bool = True


class OracleStrengthSettings(BaseModel):
    """
    Oracle strength thresholds (beyond "gates passed"):
    - mutation testing score (when mutation gate runs)
    - generated-test quality signals (trivial asserts, grep-based tests)
    - overfit-risk heuristics (weak oracles + risky changes)
    """

    enabled: bool = True
    # If set, downgrade PASS->FAIL when mutation score is below this threshold (0..1).
    minimum_mutation_score: float | None = None
    # If set, downgrade PASS->FAIL when generated acceptance tests are too trivial.
    max_trivial_assert_ratio: float | None = None
    # If set, downgrade PASS->FAIL when overfit risk exceeds this value (0..1).
    maximum_overfit_risk: float | None = None
    # When act_on_pass, require at least one strong oracle signal beyond baseline gates
    # (acceptance/invariant/traces/fuzz/canary/mutation). Default is best-effort (no enforcement).
    require_strong_oracle_when_act_on_pass: bool = False


class DualControlSettings(BaseModel):
    """
    Dual-control approvals for security-sensitive operations.

    When enabled for a task_type, a PASS verdict can be downgraded to WAITING_HUMAN/FAIL
    unless enough distinct approvals are recorded as ORACLE_APPROVAL events.
    """

    enabled: bool = False
    minimum_approvals: int = 2
    scopes: list[str] = Field(default_factory=lambda: ["promotion"])
    apply_to_task_types: list[str] = Field(default_factory=lambda: ["deploy", "security"])


class LearningValueSchedulerSettings(BaseModel):
    """
    Learning Value Scheduler (LVS) settings.

    When enabled, verification gates within a profile are scheduled (re-ordered) based on
    expected information gain vs cost (instead of FIFO), and guided by oracle coverage/confidence
    requirements plus evaluation (time) budgets.
    """

    enabled: bool = True
    # Recent verification PASS runs required before running "soak-like" gates (soak/dast/perf/fuzz).
    stable_passes_before_soak: int = 1
    # How many recent verification events to scan for gate stats.
    history_limit: int = 200


class StucknessGuardrailSettings(BaseModel):
    """
    "Stuckness" governor: detect stagnation in repair loops and enforce an escalation ladder.
    """

    enabled: bool = True

    # --- Triggers ---
    # N consecutive attempts with the same failure signature => stuck.
    same_failure_signature_attempts: int = 3
    # N consecutive attempts without confidence improvement (>= epsilon) => stuck.
    confidence_plateau_attempts: int = 3
    confidence_epsilon: float = 0.01
    # N consecutive attempts without new "evidence" (tests/spec/oracle coverage growth) => stuck.
    no_new_evidence_attempts: int = 3
    # N consecutive attempts with flake signals => stuck.
    flake_streak_attempts: int = 3
    # N consecutive attempts without reducing failing gate count => stuck (monotonic progress guardrail).
    no_failed_gate_reduction_attempts: int = 3

    # --- Enforcements (ladder) ---
    # When stuck, require a regression test or spec patch before applying another "code-only" patch.
    require_evidence_patch: bool = True
    # When stuck, cap maximum patch churn (adds+dels). None disables.
    stuck_max_loc_delta: int | None = 400
    # After this many stuck detections, block for human input.
    ask_human_after_stuck_events: int = 2
    # After this many stuck detections, force a stronger model (if available/allowed).
    escalate_model_after_stuck_events: int = 1


class CognitivePerfectionSettings(BaseModel):
    """
    CPM-CA v2 promotion thresholds (config-gated).
    """

    enabled: bool = False
    require_all_gates: bool = True
    allow_empty_gates: bool = False
    min_merge_score_r0: float = 0.0
    min_merge_score_r1: float = 0.0
    min_merge_score_r2: float = 0.0
    min_merge_score_r3: float = 0.0


class CodeAssistConfig(BaseModel):
    daily_budget_usd: float = 10.0
    openai: OpenAISettings = Field(default_factory=OpenAISettings)
    hf_local: HFLocalSettings = Field(default_factory=HFLocalSettings)
    routing: RoutingSettings = Field(default_factory=RoutingSettings)
    domain_knowledge: DomainKnowledgeSettings = Field(default_factory=DomainKnowledgeSettings)
    orchestrator_docs: OrchestratorDocsSettings = Field(default_factory=OrchestratorDocsSettings)
    world_model: WorldModelSettings = Field(default_factory=WorldModelSettings)
    planning_search: PlanningSearchSettings = Field(default_factory=PlanningSearchSettings)
    planning_parallel: PlanningParallelSettings = Field(default_factory=PlanningParallelSettings)
    path_risk: list[PathRiskRule] = Field(default_factory=lambda: [])
    oracle_confidence: OracleConfidenceSettings = Field(default_factory=OracleConfidenceSettings)
    oracle_coverage: OracleCoverageBudgetSettings = Field(default_factory=OracleCoverageBudgetSettings)
    oracle_resolution: OracleResolutionSettings = Field(default_factory=OracleResolutionSettings)
    oracle_strength: OracleStrengthSettings = Field(default_factory=OracleStrengthSettings)
    dual_control: DualControlSettings = Field(default_factory=DualControlSettings)
    lvs: LearningValueSchedulerSettings = Field(default_factory=LearningValueSchedulerSettings)
    stuckness: StucknessGuardrailSettings = Field(default_factory=StucknessGuardrailSettings)
    cognitive_perfection: CognitivePerfectionSettings = Field(default_factory=CognitivePerfectionSettings)

    @classmethod
    def default_config(cls) -> "CodeAssistConfig":
        return cls()

    def to_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), indent=2)


def _candidate_paths(repo_root: Path) -> list[Path]:
    env_path = os.environ.get("CODE_ASSIST_CONFIG_PATH", "").strip()
    out: list[Path] = []
    if env_path:
        out.append(Path(env_path))
    out.append(repo_root / ".code_assist" / "config.yml")
    out.append(repo_root / ".code_assist" / "config.yaml")
    out.append(repo_root / ".code_assist" / "config.json")
    out.append(Path.home() / ".config" / "code_assist" / "config.json")
    out.append(Path.home() / ".config" / "code_assist" / "config.yml")
    out.append(Path.home() / ".config" / "code_assist" / "config.yaml")
    return out


def _global_candidate_paths() -> list[Path]:
    """
    Global "universal" config locations (not repo-specific).
    """
    env_path = os.environ.get("CODE_ASSIST_CONFIG_PATH", "").strip()
    out: list[Path] = []
    if env_path:
        out.append(Path(env_path))
    out.append(Path.home() / ".config" / "code_assist" / "config.yml")
    out.append(Path.home() / ".config" / "code_assist" / "config.yaml")
    out.append(Path.home() / ".config" / "code_assist" / "config.json")
    return out


def _packaged_default_config_text() -> str | None:
    """
    Default config template shipped with the installed package.
    """
    try:
        return ilr.files("code_assist.resources").joinpath("default_config.yml").read_text(encoding="utf-8")
    except Exception:
        return None


def load_config(repo_root: Path) -> tuple[CodeAssistConfig, Path | None]:
    """
    Load the first config.json that exists from:
    - $CODE_ASSIST_CONFIG_PATH
    - <repo>/.code_assist/config.yml|config.yaml|config.json
    - ~/.config/code_assist/config.yml|config.yaml|config.json
    """
    for p in _candidate_paths(repo_root):
        try:
            if p.exists():
                if p.suffix.lower() in {".yml", ".yaml"}:
                    if yaml is None:
                        raise RuntimeError("PyYAML is not installed (required to read config.yml)")
                    obj = yaml.safe_load(p.read_text(encoding="utf-8"))
                else:
                    obj = json.loads(p.read_text(encoding="utf-8"))
                return CodeAssistConfig.model_validate(obj), p
        except Exception:
            continue
    return CodeAssistConfig.default_config(), None


def ensure_repo_config(repo_root: Path) -> Path:
    """
    Ensure <repo>/.code_assist/config.yml exists.

    If no repo config exists yet and a global config exists (e.g. ~/.config/code_assist/config.yml),
    seed the repo config from the global config. Otherwise, write defaults.
    """
    cfg_dir = repo_root / ".code_assist"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    repo_yml = cfg_dir / "config.yml"
    repo_yaml = cfg_dir / "config.yaml"
    repo_json = cfg_dir / "config.json"
    if repo_yml.exists():
        return repo_yml
    if repo_yaml.exists():
        return repo_yaml
    if repo_json.exists():
        return repo_json

    # Seed from global config if present.
    for src in _global_candidate_paths():
        try:
            if src.exists() and src.is_file():
                dst = cfg_dir / src.name
                # Prefer YAML in-repo if possible.
                if src.suffix.lower() == ".json" and yaml is not None:
                    obj = json.loads(src.read_text(encoding="utf-8"))
                    dst = cfg_dir / "config.yml"
                    dst.write_text(yaml.safe_dump(obj, sort_keys=False), encoding="utf-8")
                    return dst
                dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
                return dst
        except Exception:
            continue

    # Fall back to defaults.
    seeded_marker = cfg_dir / "config.seeded"
    if yaml is not None:
        tmpl = _packaged_default_config_text()
        if tmpl and tmpl.strip():
            # Validate template against current schema; if invalid, fall back to model defaults.
            try:
                obj = yaml.safe_load(tmpl)
                CodeAssistConfig.model_validate(obj)
                repo_yml.write_text(tmpl.rstrip() + "\n", encoding="utf-8")
                try:
                    seeded_marker.write_text("seeded_from_default\n", encoding="utf-8")
                except Exception:
                    pass
                return repo_yml
            except Exception:
                pass

    cfg = CodeAssistConfig.default_config().model_dump(mode="json")
    if yaml is None:
        repo_json.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        try:
            seeded_marker.write_text("seeded_from_default\n", encoding="utf-8")
        except Exception:
            pass
        return repo_json
    repo_yml.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    try:
        seeded_marker.write_text("seeded_from_default\n", encoding="utf-8")
    except Exception:
        pass
    return repo_yml
