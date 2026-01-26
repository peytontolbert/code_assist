from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


TaskStatus = Literal[
    "INTAKE",
    "RETRIEVE",
    "PLAN",
    "EXECUTE",
    "EVALUATE",
    "DIAGNOSE",
    "REPAIR",
    "PROMOTE",
    "WAITING_HUMAN",
    "DONE",
    "FAILED",
    "CANCELLED",
]


class Task(BaseModel):
    task_id: str
    objective: str
    task_type: str = "bugfix"
    status: TaskStatus = "INTAKE"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class Event(BaseModel):
    ts: datetime = Field(default_factory=utc_now)
    task_id: str
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)


class GateSpec(BaseModel):
    name: str
    # For custom gate types, cmd may be empty and constructed by the runner.
    cmd: list[str] = Field(default_factory=list)
    # Optional: only run this gate when the current git diff includes files matching these globs.
    # Useful for repo-wide linters (e.g. ruff) that would otherwise block docs-only tasks when the
    # repo has pre-existing lint debt.
    only_if_changed_globs: list[str] = Field(default_factory=list)
    # If true and `only_if_changed_globs` is set, SKIP the gate when no changed files match.
    skip_if_no_changed_match: bool = False
    # Extensible gate types (default preserves existing JSON profiles).
    type: Literal[
        "cmd",
        "docs_as_tests",
        "golden_traces",
        "properties",
        "metamorphic",
        "differential_traces",
        "spec_lint",
        "canary",
        "mutation",
        "rollback_evidence",
        "contract_tests",
        "chaos",
        "fuzz",
        "soak",
        "perf",
        "dependency_audit",
        "dast",
        "regulatory_evidence",
        "adr_compliance",
        "red_team_swarm",
    ] = "cmd"
    docs_as_tests: Optional["DocsAsTestsGateSpec"] = None
    golden_traces: Optional["GoldenTracesGateSpec"] = None
    properties: Optional["PropertiesGateSpec"] = None
    metamorphic: Optional["MetamorphicGateSpec"] = None
    differential_traces: Optional["DifferentialTracesGateSpec"] = None
    spec_lint: Optional["SpecLintGateSpec"] = None
    canary: Optional["CanaryGateSpec"] = None
    mutation: Optional["MutationGateSpec"] = None
    rollback_evidence: Optional["RollbackEvidenceGateSpec"] = None
    contract_tests: Optional["ContractTestsGateSpec"] = None
    chaos: Optional["ChaosGateSpec"] = None
    fuzz: Optional["FuzzGateSpec"] = None
    soak: Optional["SoakGateSpec"] = None
    perf: Optional["PerfGateSpec"] = None
    dependency_audit: Optional["DependencyAuditGateSpec"] = None
    dast: Optional["DastGateSpec"] = None
    regulatory_evidence: Optional["RegulatoryEvidenceGateSpec"] = None
    adr_compliance: Optional["AdrComplianceGateSpec"] = None
    red_team_swarm: Optional["RedTeamSwarmGateSpec"] = None
    # Flake control policy for this gate (rerun lattice + classifier).
    flake: Optional["FlakeControlSpec"] = None
    hard: bool = True
    timeout_seconds: int = 900
    skip_if_missing: bool = False


class SetupSpec(BaseModel):
    # Optional label used for logs; if omitted a deterministic name is assigned.
    name: Optional[str] = None
    cmd: list[str]
    timeout_seconds: int = 900
    skip_if_missing: bool = False


class VerifyProfile(BaseModel):
    name: str
    setup: list[SetupSpec] = Field(default_factory=list)
    gates: list[GateSpec]
    sandbox: Optional["SandboxSpec"] = None
    # Optional flake control policy applied to gates (gates may override).
    flake: Optional["FlakeControlSpec"] = None


class SandboxSpec(BaseModel):
    type: Literal["local", "docker"] = "local"
    skip_if_missing: bool = False
    # Soft limits (best-effort for local; enforced by docker for docker)
    cpu_seconds: Optional[int] = None
    memory_mb: Optional[int] = None
    # Docker only:
    image: Optional[str] = None
    workdir: str = "/repo"
    # Docker controls:
    network: Optional[str] = None  # e.g. "none"
    cpus: Optional[float] = None
    memory: Optional[str] = None  # e.g. "2g"
    pip_cache: bool = True


class GateResult(BaseModel):
    name: str
    status: Literal["PASS", "FAIL", "SKIP"]
    return_code: int
    duration_ms: int
    log_path: str


class Verdict(BaseModel):
    task_id: str
    status: Literal["PASS", "FAIL"]
    setup_results: list[GateResult] = Field(default_factory=list)
    failed_gates: list[str] = Field(default_factory=list)
    gate_results: list[GateResult] = Field(default_factory=list)
    primary_error: Optional[str] = None
    log_refs: list[str] = Field(default_factory=list)
    # --- Replayability / provenance (optional; best-effort) ---
    # Path to the envcapsule artifact written for this verification run.
    envcapsule_path: Optional[str] = None
    # Path to the replay metadata artifact written for this verification run.
    replay_path: Optional[str] = None


class Proposal(BaseModel):
    task_id: str
    summary: str
    # Legacy format: path to a unified diff relative to the proposal JSON file.
    patch_path: Optional[str] = None
    # Typed ops format: small, typed action space that is deterministically translated to a diff.
    ops: list[dict[str, Any]] = Field(default_factory=list)
    # Evidence block: proves the agent actually read the code and predicts the current failure accurately.
    evidence: Optional[dict[str, Any]] = None
    files_changed: list[str] = Field(default_factory=list)
    risk_level: str = "medium"
    how_to_test: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    def has_typed_ops(self) -> bool:
        return bool(self.ops)

    def has_patch(self) -> bool:
        return bool(self.patch_path)

    def validate_format(self) -> None:
        """
        Best-effort format validation. Orchestrator enforces stricter requirements by config.
        """
        if not self.has_patch() and not self.has_typed_ops():
            raise ValueError("proposal must include either patch_path or ops")


#
# --- Oracle / correctness (MVP plumbing) ---
#

OracleVerdictStatus = Literal["PASS", "FAIL", "INCONCLUSIVE", "NEEDS_HUMAN"]


class OracleEvidence(BaseModel):
    # Paths are stored as strings for portability (may be absolute within artifacts export).
    artifacts: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class OracleVerdict(BaseModel):
    status: OracleVerdictStatus
    summary: str = ""
    evidence: OracleEvidence = Field(default_factory=OracleEvidence)


class OracleRun(BaseModel):
    oracle_type: str
    name: str
    started_at: datetime = Field(default_factory=utc_now)
    duration_ms: int = 0
    verdict: OracleVerdict


class DocsAsTestsGateSpec(BaseModel):
    # Where to look for markdown specs relative to repo root.
    # Note: Typically "spec/" which contains orchestrator/task metadata (contracts, objective contracts).
    # This is separate from "docs/" which contains repository documentation.
    spec_dirs: list[str] = Field(default_factory=lambda: ["spec"])
    # Tags to extract; blocks start at lines like "ACCEPTANCE: <id>".
    tags: list[Literal["ACCEPTANCE", "INVARIANT"]] = Field(default_factory=lambda: ["ACCEPTANCE", "INVARIANT"])
    # Which language snippets to compile/run (Go intentionally not supported yet).
    language: Literal["python", "javascript"] = "python"
    # Where to write generated tests inside the worktree.
    out_dir: str = ".code_assist/oracle/docs_as_tests/generated"
    # How to handle "missing specs" (e.g., no blocks found under spec_dirs/tags):
    # - "fail": run as normal (may fail if no tests exist)
    # - "skip": treat as non-blocking missing precondition (maps to GateResult.status == "SKIP")
    missing_policy: Literal["fail", "skip"] = "fail"


class GoldenTracesGateSpec(BaseModel):
    # Where to load traces from; each path may be a file or directory.
    # If a directory is provided, all *.jsonl under it are included recursively.
    trace_paths: list[str] = Field(default_factory=lambda: ["oracle/traces"])
    # Whether to require at least one trace entry; if false, zero traces => PASS.
    require_nonempty: bool = True
    # Strict comparisons (MVP): exact match on stdout/stderr and return_code when provided.
    compare_stdout: bool = True
    compare_stderr: bool = True
    compare_return_code: bool = True


class PropertiesGateSpec(BaseModel):
    # Reuse the spec convention but default to INVARIANT blocks only.
    spec_dirs: list[str] = Field(default_factory=lambda: ["spec"])
    # Where to write generated tests inside the worktree.
    out_dir: str = ".code_assist/oracle/properties/generated"
    # Optional hypothesis seed env var; if set in environment, we persist it in oracle_run.
    hypothesis_seed_env_var: str = "HYPOTHESIS_SEED"


class MetamorphicGateSpec(BaseModel):
    """
    Metamorphic testing gate: run a baseline command and multiple transformed variants,
    expecting output equivalence (stdout/stderr/return_code).
    """

    trace_paths: list[str] = Field(default_factory=lambda: ["oracle/metamorphic"])
    require_nonempty: bool = True
    compare_stdout: bool = True
    compare_stderr: bool = False
    compare_return_code: bool = True


class DifferentialTracesGateSpec(BaseModel):
    # JSONL traces describing multiple implementations to compare.
    trace_paths: list[str] = Field(default_factory=lambda: ["oracle/differential_traces"])
    require_nonempty: bool = True
    compare_stdout: bool = True
    compare_stderr: bool = False
    compare_return_code: bool = True


class CanaryThresholdSpec(BaseModel):
    metric: str
    op: Literal["<", "<=", ">", ">=", "=="] = "<="
    value: float


class CanaryGateSpec(BaseModel):
    """
    CanaryGate v1 (telemetry-provider agnostic):
    - (Optional) run a script to produce a JSON snapshot
    - Load the snapshot and check thresholds
    - Store a decision artifact under task oracle artifacts
    """

    produce_cmd: list[str] = Field(default_factory=list)
    snapshot_path: str = "slo_snapshot.json"
    thresholds: list[CanaryThresholdSpec] = Field(default_factory=list)
    allow_missing_metrics: bool = False


class MutationGateSpec(BaseModel):
    """
    Mutation testing gate (python-only, deterministic, time-bounded).

    The runner mutates a bounded set of python source files and checks whether the test suite
    (or configured command) detects the mutations. This produces a mutation score:
      killed / total
    """

    # Command to run for each mutation. Defaults to pytest -q when omitted.
    cmd: list[str] = Field(default_factory=list)
    # Limit mutation targets.
    include_globs: list[str] = Field(default_factory=lambda: ["**/*.py"])
    exclude_globs: list[str] = Field(default_factory=lambda: ["tests/**", ".code_assist/**", "**/__pycache__/**"])
    # If true, try to only mutate files that changed in the current worktree (git diff).
    changed_files_only: bool = True
    # Bounds
    max_mutations: int = 25
    seed: int = 1337


class RollbackEvidenceGateSpec(BaseModel):
    """
    Rollback evidence gate:
    - (Optional) run a script to produce rollback_proof.json
    - Validate required fields and store proof as oracle evidence
    """

    produce_cmd: list[str] = Field(default_factory=list)
    proof_path: str = "rollback_proof.json"


class ContractTestsGateSpec(BaseModel):
    """
    Contract testing gate:
    - (Optional) run a script/tool to produce a JSON report
    - Store report (and optional extra artifacts) under oracle evidence
    """

    produce_cmd: list[str] = Field(default_factory=list)
    report_path: str = "contract_report.json"
    artifact_paths: list[str] = Field(default_factory=list)
    require_pass: bool = True


class ChaosGateSpec(BaseModel):
    """
    Chaos / fault-injection gate (bounded, opt-in by repo):
    Runs the configured command across a set of fault scenarios (env-injected),
    expecting the system to survive (default: return_code==0).
    """

    faults: list[str] = Field(default_factory=list)
    fault_env_var: str = "CHAOS_FAULT"
    seed_env_var: str = "CHAOS_SEED"
    attempts_per_fault: int = 1
    allow_nonzero_exit: bool = False


class SpecLintGateSpec(BaseModel):
    """
    SpecLint: fail when the spec is underspecified according to local rules.
    Writes a report + structured questions to feed into the human oracle loop.
    """

    spec_dirs: list[str] = Field(default_factory=lambda: ["spec"])
    # If true, generate structured questions for each error (written as artifacts).
    auto_questions: bool = True
    # If true, mark generated questions as blocking.
    blocking_questions: bool = True
    # If true, require at least one markdown table for edge cases in each spec file that contains acceptance/invariants.
    require_edge_case_tables: bool = True
    # If true, require a threat model section when networking terms appear.
    require_threat_model_for_networked: bool = True
    # Vague terms that should be tied to measurable metrics.
    vague_terms: list[str] = Field(default_factory=lambda: ["fast", "secure", "scalable", "reliable", "robust", "efficient"])
    # How to handle "missing specs" (e.g., no markdown files under spec_dirs):
    # - "fail": treat as a hard spec lint failure (default, strict mode)
    # - "skip": treat as non-blocking missing precondition (maps to GateResult.status == "SKIP")
    missing_policy: Literal["fail", "skip"] = "fail"


class FlakeControlSpec(BaseModel):
    """
    Flake control policy for probabilistic/non-deterministic gates.
    If a gate fails, the runner may rerun it with the same seed and different seeds,
    then classify the failure mode and persist rerun outcomes as oracle artifacts.
    """

    enabled: bool = True
    rerun_same_seed: int = 2
    rerun_different_seed: int = 2
    seed_env_var: str = "CODE_ASSIST_RERUN_SEED"
    # If set, start seeds from this value; otherwise derived from time.
    seed_start: Optional[int] = None
    # Additionally set these seed env vars for reruns (helps common tools).
    propagate_seed_env_vars: list[str] = Field(default_factory=lambda: ["PYTHONHASHSEED", "HYPOTHESIS_SEED", "FUZZ_SEED"])
    # If true, allow a PASS if reruns indicate flakiness (default false = conservative).
    allow_pass_if_flaky: bool = False


class RegulatoryControlSpec(BaseModel):
    """
    Evidence requirements for a single control (HIPAA/PCI/SOC2/etc).
    Patterns are repo-relative globs (POSIX-ish), e.g. "evidence/pci/**/encryption_settings.txt".
    """

    control_id: str
    description: str = ""
    required_paths: list[str] = Field(default_factory=list)
    optional: bool = False


class RegulatoryEvidenceGateSpec(BaseModel):
    """
    Gate that enforces presence of evidence artifacts (repo-owned files) and copies them into
    task artifacts for auditability/export.
    """

    framework: str = "CUSTOM"  # e.g. HIPAA|PCI|SOC2
    # If set and controls is empty, load a packaged template (e.g. "soc2_min").
    template_name: Optional[str] = None
    controls: list[RegulatoryControlSpec] = Field(default_factory=list)
    # If true, fail when controls list is empty.
    require_nonempty: bool = True
    # Max bytes per copied evidence file (prevents giant blobs in artifacts).
    max_evidence_file_bytes: int = 250_000


class AdrComplianceGateSpec(BaseModel):
    """
    ADR/RFC compliance gate (MVP):
    - Parse DECISION/RATIONALE/NON_GOALS tag blocks from markdown docs
    - Infer simple forbidden terms from decisions like "DECISION: no Redis"
    - Fail if forbidden terms appear in changed files (diff) or the whole repo
    """

    doc_globs: list[str] = Field(
        default_factory=lambda: [
            "adr/**/*.md",
            "adrs/**/*.md",
            "docs/adr/**/*.md",
            "rfc/**/*.md",
            "docs/rfc/**/*.md",
        ]
    )
    # Override inferred constraints; if empty, inferred from DECISION tags.
    forbidden_terms: list[str] = Field(default_factory=list)
    # "diff" checks only changed files; "repo" scans the whole repo (bounded).
    enforce_on: Literal["diff", "repo"] = "diff"
    require_nonempty: bool = False
    max_files: int = 50
    max_file_bytes: int = 200_000
    max_hits: int = 50


# --- Task DAG / planning ---

NodeStatus = Literal["PENDING", "RUNNING", "DONE", "FAILED", "SKIPPED"]


class FuzzGateSpec(BaseModel):
    """
    Generic fuzzing wrapper: runs a command multiple times with a varying seed.
    Stores reproducible failure artifacts (seed/iteration/cmd + captured logs).
    """

    iterations: int = 50
    # If set, start seeds from this value; otherwise derived from time.
    seed_start: Optional[int] = None
    seed_env_var: str = "FUZZ_SEED"
    # If true, stop on first failure; otherwise run all iterations and fail if any failed.
    stop_on_failure: bool = True


class SoakGateSpec(BaseModel):
    """
    Long-running soak gate: runs a command once with an explicit label and durable artifacts.
    """

    enabled_env_var: str = "SOAK"
    enabled_env_value: str = "1"


class PerfGateSpec(BaseModel):
    """
    Simple perf regression gate: runs a command N times and compares wall-clock timing
    against a persisted baseline (stored in .code_assist/perf_baselines/ by default).
    """

    repetitions: int = 10
    max_regression_pct: float = 0.20
    baseline_relpath: str = ".code_assist/perf_baselines"
    # If true, create a new baseline when missing and pass (useful for onboarding).
    create_baseline_if_missing: bool = True


class DependencyAuditGateSpec(BaseModel):
    """
    Dependency audit wrapper. If cmd is empty, the runner will attempt a best-effort
    audit based on repo contents (npm audit / pip-audit) and skip if tools are missing.
    """

    mode: Literal["auto", "python", "node"] = "auto"


class DastGateSpec(BaseModel):
    """
    Dynamic app security testing hook. Requires an explicit cmd in most environments.
    """

    enabled_env_var: str = "DAST"
    enabled_env_value: str = "1"


class RedTeamSwarmGateSpec(BaseModel):
    """
    Adversarial verification gate (bounded + safe).

    This gate is intentionally generic: it runs a configured target command under a sandbox,
    feeding it payloads via environment variables and looking for "interesting" outcomes.
    """

    suites: list[
        Literal[
            "api_fuzz",
            "auth_bypass",
            "injection",
            "dependency_confusion",
        ]
    ] = Field(default_factory=lambda: ["api_fuzz", "auth_bypass", "injection", "dependency_confusion"])

    max_attempts_per_suite: int = 50

    payload_env_var: str = "REDTEAM_PAYLOAD"
    suite_env_var: str = "REDTEAM_SUITE"
    attempt_id_env_var: str = "REDTEAM_ATTEMPT_ID"

    # If provided, a match on stdout/stderr marks an attempt as "interesting" (i.e., potential exploit).
    interesting_regex: str = r"EXPLOIT_SUCCESS"
    # If true, treat nonzero exit codes as interesting as well (useful for crashy targets / fuzzing).
    interesting_on_nonzero: bool = True

    # Payload minimization bounds.
    minimize_enabled: bool = True
    minimize_max_steps: int = 200
    minimize_timeout_seconds: int = 3

    # Dependency confusion simulation: scan repo manifests for risky deps.
    dependency_confusion_fail_on_risky: bool = True


class EvaluationBudget(BaseModel):
    """
    Caps for evaluation/verification. All fields are optional; None means unlimited.
    Enforced per node (and per task for non-DAG mode where applicable).
    """

    max_verification_runs: Optional[int] = None
    max_verification_wall_seconds: Optional[int] = None


class EvaluationSpec(BaseModel):
    # Optional multi-profile evaluation (matrix-like, sequential in local runner).
    profiles: list[str] = Field(default_factory=list)
    budget: EvaluationBudget = Field(default_factory=EvaluationBudget)
    stop_on_first_fail: bool = True


class PlanBudget(BaseModel):
    max_repairs: int = 5
    # Allow generating multiple candidates when the inbox is empty.
    candidates_per_attempt: int = 1
    # Optional agent override for this node (falls back to orchestrator/CLI selection).
    agent: Optional[str] = None
    agent_params: dict[str, str] = Field(default_factory=dict)


class PlanNode(BaseModel):
    node_id: str
    title: str
    objective: str
    # Optional role for hierarchical swarms (implement/test/review/security/perf/etc).
    role: Optional[str] = None
    depends_on: list[str] = Field(default_factory=list)
    verify_profile: str = "default"
    budget: PlanBudget = Field(default_factory=PlanBudget)
    evaluation: EvaluationSpec = Field(default_factory=EvaluationSpec)
    acceptance_criteria: list[str] = Field(default_factory=list)
    # Optional contract guardrails: restrict where this node is allowed to edit.
    allowed_prefixes: list[str] = Field(default_factory=list)


class TaskPlan(BaseModel):
    version: int = 1
    task_id: str
    nodes: list[PlanNode]
    created_at: datetime = Field(default_factory=utc_now)
    notes: list[str] = Field(default_factory=list)

    def node_map(self) -> dict[str, PlanNode]:
        return {n.node_id: n for n in self.nodes}


class NodeState(BaseModel):
    node_id: str
    status: NodeStatus = "PENDING"
    attempt: int = 0
    last_verdict: Optional[dict[str, Any]] = None
    # Evaluation ledger (durable; used to enforce evaluation budgets deterministically).
    verification_runs: int = 0
    verification_wall_ms: int = 0
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


GateSpec.model_rebuild()
VerifyProfile.model_rebuild()



