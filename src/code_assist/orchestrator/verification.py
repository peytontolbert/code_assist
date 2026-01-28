from __future__ import annotations

import glob
import json
import os
import platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional

from code_assist.orchestrator.models import GateResult, SandboxSpec, VerifyProfile, Verdict
from code_assist.orchestrator.adr_rfc import build_adr_index
from code_assist.orchestrator.docs_as_tests import compile_docs_as_tests
from code_assist.orchestrator.differential_traces import iter_diff_trace_files, load_diff_cases, summarize_case
from code_assist.orchestrator.golden_traces import iter_trace_files, load_trace_cases
from code_assist.orchestrator.metamorphic import iter_metamorphic_files, load_metamorphic_cases
from code_assist.orchestrator.red_team_swarm import (
    build_new_file_unified_diff,
    build_pytest_regression_test,
    generate_payloads,
    is_interesting_output,
    minimize_payload,
    scan_dependency_confusion,
)
from code_assist.orchestrator.spec_lint import run_spec_lint
from code_assist.orchestrator.oracle_confidence import compute_coverage_actual
from code_assist.orchestrator.metrics import get_metrics_collector
from code_assist.orchestrator.envcapsule import write_envcapsule
from code_assist.orchestrator.policy import PolicyEngine, PolicyError
from code_assist.orchestrator.regulatory_templates import load_regulatory_template
from code_assist.orchestrator.redaction import redact_json, redact_text
from code_assist.orchestrator.mutation import apply_mutation, enumerate_mutations
from code_assist.orchestrator.blackboard_store import SQLiteBlackboardStore
from code_assist.orchestrator.blackboard_models import ArtifactType, KnowledgeSource


class VerificationRunner:
    def __init__(
        self,
        artifacts_dir: Path,
        *,
        policy: PolicyEngine | None = None,
        blackboard: SQLiteBlackboardStore | None = None,
    ):
        self.artifacts_dir = artifacts_dir
        self.policy = policy
        self.blackboard = blackboard

    def _safe_key(self, s: str) -> str:
        out = []
        for ch in (s or "").strip():
            if ch.isalnum() or ch in {"-", "_", "."}:
                out.append(ch)
            else:
                out.append("_")
        safe = "".join(out).strip("._-") or "x"
        return safe[:80]

    def _coverage_tool_available(self, *, python_cmd: str, cwd: Path, env: dict[str, str], sandbox: SandboxSpec | None) -> bool:
        """
        Best-effort check for coverage.py availability in the environment that will run tests.

        We only attempt this for local execution. For docker sandboxes, the repo is run inside the
        container and host artifacts are not mounted, so we skip code-coverage collection.
        """
        if sandbox is not None and sandbox.type == "docker":
            return False
        try:
            p = subprocess.run(
                [python_cmd, "-c", "import coverage; import sys; sys.exit(0)"],
                cwd=str(cwd),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            return p.returncode == 0
        except Exception:
            return False

    def _maybe_wrap_pytest_with_coverage(
        self,
        *,
        cmd: list[str],
        env: dict[str, str],
        python_cmd: str,
        coverage_dir: Path,
        enabled: bool,
        available: bool,
        sandbox: SandboxSpec | None,
    ) -> tuple[list[str], dict[str, str]]:
        """
        If configured, wrap pytest invocations under coverage.py.

        - Uses coverage.py directly (no pytest-cov plugin required).
        - Uses --parallel-mode so multiple pytest gates can be combined later.
        """
        if not enabled or not available:
            return cmd, env
        if sandbox is not None and sandbox.type == "docker":
            return cmd, env
        if not cmd:
            return cmd, env
        is_pytest = False
        pytest_args: list[str] = []
        # "pytest ..."
        if cmd[0] == "pytest":
            is_pytest = True
            pytest_args = list(cmd[1:])
        # "python -m pytest ..."
        elif cmd[0] == "python" and len(cmd) >= 3 and cmd[1] == "-m" and cmd[2] == "pytest":
            is_pytest = True
            pytest_args = list(cmd[3:])
        # "<python> -m pytest ..."
        elif len(cmd) >= 3 and cmd[1] == "-m" and cmd[2] == "pytest" and ("python" in Path(cmd[0]).name):
            is_pytest = True
            pytest_args = list(cmd[3:])
        if not is_pytest:
            return cmd, env

        coverage_dir.mkdir(parents=True, exist_ok=True)
        e2 = dict(env)
        # Base name for parallel-mode data files.
        e2["COVERAGE_FILE"] = str((coverage_dir / ".coverage").resolve())
        wrapped = [python_cmd, "-m", "coverage", "run", "--parallel-mode", "-m", "pytest", *pytest_args]
        return wrapped, e2

    def _build_docker_cmd(
        self,
        *,
        cmd: list[str],
        cwd: Path,
        env: dict[str, str],
        sandbox: SandboxSpec,
        image: str,
        workdir: str,
    ) -> list[str]:
        # Run as current user to avoid root-owned files in the worktree.
        uid = str(os.getuid()) if hasattr(os, "getuid") else "1000"
        gid = str(os.getgid()) if hasattr(os, "getgid") else "1000"
        docker_cmd = [
            "docker",
            "run",
            "--rm",
            "-u",
            f"{uid}:{gid}",
            "-v",
            f"{str(cwd)}:{workdir}",
            "-w",
            workdir,
        ]

        if sandbox.network:
            docker_cmd += ["--network", str(sandbox.network)]
        if sandbox.cpus is not None:
            docker_cmd += ["--cpus", str(float(sandbox.cpus))]
        if sandbox.memory:
            docker_cmd += ["--memory", str(sandbox.memory)]

        # pip cache mount (best-effort): mount into /pip-cache and set PIP_CACHE_DIR.
        if sandbox.pip_cache:
            host_cache = (self.artifacts_dir.parent / "cache" / "pip").resolve()
            host_cache.mkdir(parents=True, exist_ok=True)
            docker_cmd += ["-v", f"{str(host_cache)}:/pip-cache", "-e", "PIP_CACHE_DIR=/pip-cache"]

        # Pass through select env vars deterministically.
        for k in ["PYTHONDONTWRITEBYTECODE"]:
            if k in env:
                docker_cmd += ["-e", f"{k}={env[k]}"]
        docker_cmd += [image, *cmd]
        return docker_cmd

    def _run_cmd(
        self,
        *,
        cmd: list[str],
        cwd: Path,
        env: dict[str, str],
        timeout_seconds: int,
        sandbox: SandboxSpec | None,
    ) -> subprocess.CompletedProcess[str]:
        if sandbox is None or sandbox.type == "local":
            preexec_fn = None
            if sandbox is not None and platform.system() != "Windows":
                # Best-effort soft limits for local runs.
                cpu = sandbox.cpu_seconds
                mem = sandbox.memory_mb
                if cpu is not None or mem is not None:
                    try:
                        import resource  # unix only

                        def _limit() -> None:
                            if cpu is not None:
                                # CPU time in seconds
                                resource.setrlimit(resource.RLIMIT_CPU, (int(cpu), int(cpu)))
                            if mem is not None:
                                # Address space limit in bytes (best-effort)
                                b = int(mem) * 1024 * 1024
                                resource.setrlimit(resource.RLIMIT_AS, (b, b))

                        preexec_fn = _limit
                    except Exception:
                        preexec_fn = None
            return subprocess.run(
                cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                env=env,
                timeout=timeout_seconds,
                preexec_fn=preexec_fn,
            )

        if sandbox.type == "docker":
            if shutil.which("docker") is None:
                raise FileNotFoundError("docker")
            image = sandbox.image or "python:3.12-slim"
            workdir = sandbox.workdir or "/repo"
            docker_cmd = self._build_docker_cmd(cmd=cmd, cwd=cwd, env=env, sandbox=sandbox, image=image, workdir=workdir)
            return subprocess.run(
                docker_cmd,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )

        raise ValueError(f"Unknown sandbox type: {sandbox.type!r}")

    def _run_steps(
        self,
        *,
        kind: str,
        task_id: str,
        run_key: str,
        steps: list[object],
        cwd: Path,
        sandbox: SandboxSpec | None,
        out_dir: Path,
        env: dict[str, str],
        profile: VerifyProfile | None = None,
        suite_deadline_ts: float | None = None,
        lvs: dict[str, object] | None = None,
        coverage_ctx: dict[str, object] | None = None,
    ) -> tuple[list[GateResult], list[str], list[str], Optional[str]]:
        """
        Shared runner for setup steps and gates.

        Returns: (results, failed_names, log_refs, primary_error)
        
        Priority 2.2: Parallel Gate Execution - Optional parallel execution for independent gates.
        """
        # Check if parallel execution is enabled (opt-in via env var)
        parallel_enabled = False
        try:
            parallel_enabled = bool(int((os.environ.get("CODE_ASSIST_PARALLEL_GATES") or "0").strip() or "0"))
        except Exception:
            pass
        
        # For setup steps, always run sequentially (they may have dependencies)
        if kind == "setup" or not parallel_enabled:
            return self._run_steps_sequential(
                kind=kind,
                task_id=task_id,
                run_key=run_key,
                steps=steps,
                cwd=cwd,
                sandbox=sandbox,
                out_dir=out_dir,
                env=env,
                profile=profile,
                suite_deadline_ts=suite_deadline_ts,
                lvs=lvs,
                coverage_ctx=coverage_ctx,
            )
        
        # Priority 2.2: Parallel gate execution (for gates only, opt-in)
        # For now, gates are assumed independent unless they have explicit dependencies
        # This is a conservative approach - can be enhanced later
        return self._run_steps_parallel(
            kind=kind,
            task_id=task_id,
            run_key=run_key,
            steps=steps,
            cwd=cwd,
            sandbox=sandbox,
            out_dir=out_dir,
            env=env,
            profile=profile,
            suite_deadline_ts=suite_deadline_ts,
            lvs=lvs,
            coverage_ctx=coverage_ctx,
        )

    def _run_steps_sequential(
        self,
        *,
        kind: str,
        task_id: str,
        run_key: str,
        steps: list[object],
        cwd: Path,
        sandbox: SandboxSpec | None,
        out_dir: Path,
        env: dict[str, str],
        profile: VerifyProfile | None = None,
        suite_deadline_ts: float | None = None,
        lvs: dict[str, object] | None = None,
        coverage_ctx: dict[str, object] | None = None,
    ) -> tuple[list[GateResult], list[str], list[str], Optional[str]]:
        """
        Sequential execution (original implementation).
        """
        results: list[GateResult] = []
        failed: list[str] = []
        log_refs: list[str] = []
        primary_error: Optional[str] = None

        out_dir.mkdir(parents=True, exist_ok=True)
        safe_run = self._safe_key(run_key)

        declared = list(steps)
        remaining_steps = list(steps)
        idx = 0
        while remaining_steps:
            idx += 1
            step = remaining_steps.pop(0)
            # Learning Value Scheduler (LVS): choose next gate based on value/cost rather than FIFO.
            if kind == "gate" and lvs is not None and bool(lvs.get("enabled", True)):
                try:
                    stable_passes = int(lvs.get("stable_passes", 0) or 0)
                    stable_required = int(lvs.get("stable_passes_before_soak", 1) or 1)
                    coverage_budget = lvs.get("oracle_coverage")
                    confidence_min = float(lvs.get("oracle_confidence_minimum_required", 0.0) or 0.0)
                    last_failed = set(lvs.get("last_failed_gates") or [])
                    gate_stats = lvs.get("gate_stats") if isinstance(lvs.get("gate_stats"), dict) else {}

                    coverage = None
                    if coverage_budget is not None or confidence_min > 0.0:
                        coverage = compute_coverage_actual(
                            artifacts_dir=self.artifacts_dir,
                            task_id=task_id,
                            run_key=run_key,
                            critical_module_globs=None,
                        )

                    remaining_s = None
                    if suite_deadline_ts is not None:
                        remaining_s = int(suite_deadline_ts - time.time())

                    def _declared_index(stp: object) -> int:
                        try:
                            return declared.index(stp)
                        except Exception:
                            nm = str(getattr(stp, "name", "") or "")
                            for i, x in enumerate(declared):
                                if str(getattr(x, "name", "") or "") == nm:
                                    return i
                            return 10_000

                    def _est_cost_seconds(stp: object) -> float:
                        nm = str(getattr(stp, "name", "") or "")
                        tmo = int(getattr(stp, "timeout_seconds", 900) or 900)
                        hs = gate_stats.get(nm) if isinstance(gate_stats, dict) else None
                        try:
                            mean_ms = float(hs.get("mean_ms")) if isinstance(hs, dict) and hs.get("mean_ms") is not None else None
                        except Exception:
                            mean_ms = None
                        if mean_ms is not None and mean_ms > 0:
                            return max(1.0, min(float(tmo), mean_ms / 1000.0))
                        return float(max(1, tmo))

                    def _p_fail(stp: object) -> float:
                        nm = str(getattr(stp, "name", "") or "")
                        hs = gate_stats.get(nm) if isinstance(gate_stats, dict) else None
                        try:
                            return float(hs.get("p_fail")) if isinstance(hs, dict) and hs.get("p_fail") is not None else 0.0
                        except Exception:
                            return 0.0

                    def _is_soak_like(stp: object) -> bool:
                        tp = str(getattr(stp, "type", "cmd") or "cmd")
                        return tp in {"soak", "dast", "perf", "fuzz"}

                    def _coverage_need_weight(stp: object) -> float:
                        if coverage is None or not isinstance(coverage_budget, dict):
                            return 0.0
                        tp = str(getattr(stp, "type", "cmd") or "cmd")
                        try:
                            need_acc = int(coverage_budget.get("min_acceptance_blocks") or 0) > int(getattr(coverage, "acceptance_blocks", 0))
                            need_inv = int(coverage_budget.get("min_invariant_blocks") or 0) > int(getattr(coverage, "invariant_blocks", 0))
                            need_gt = int(coverage_budget.get("min_golden_trace_cases") or 0) > int(getattr(coverage, "golden_trace_cases", 0))
                            need_diff = int(coverage_budget.get("min_differential_cases") or 0) > int(getattr(coverage, "differential_cases", 0))
                            need_fuzz = int(coverage_budget.get("min_fuzz_iterations") or 0) > int(getattr(coverage, "fuzz_iterations", 0))
                        except Exception:
                            return 0.0
                        w = 0.0
                        if need_acc and tp == "docs_as_tests":
                            w += 3.0
                        if need_inv and tp in {"docs_as_tests", "properties", "metamorphic"}:
                            w += 2.5
                        if need_gt and tp == "golden_traces":
                            w += 2.0
                        if need_diff and tp == "differential_traces":
                            w += 2.0
                        if need_fuzz and tp == "fuzz":
                            w += 1.5
                        return w

                    def _confidence_need_weight(stp: object) -> float:
                        if confidence_min <= 0.0 or coverage is None:
                            return 0.0
                        tp = str(getattr(stp, "type", "cmd") or "cmd")
                        w = 0.0
                        if int(getattr(coverage, "acceptance_blocks", 0)) == 0 and tp == "docs_as_tests":
                            w += 2.0
                        if int(getattr(coverage, "invariant_blocks", 0)) == 0 and tp in {"properties", "metamorphic", "docs_as_tests"}:
                            w += 1.5
                        return w

                    def _score(stp: object) -> float:
                        nm = str(getattr(stp, "name", "") or "")
                        tp = str(getattr(stp, "type", "cmd") or "cmd")
                        cost = _est_cost_seconds(stp)

                        value = 0.1
                        value += 0.15 * (1.0 / max(1.0, cost))  # cheap gates early
                        if nm in last_failed:
                            value += 2.5
                        value += min(1.0, max(0.0, _p_fail(stp))) * 1.0
                        value += _coverage_need_weight(stp)
                        value += _confidence_need_weight(stp)

                        if _is_soak_like(stp) and stable_passes < stable_required:
                            value *= 0.1
                        if remaining_s is not None and remaining_s > 0 and cost > float(remaining_s):
                            value *= 0.3

                        value += 1e-6 * float(max(0, 10_000 - _declared_index(stp)))  # deterministic tie-break
                        if tp in {"dependency_audit", "dast"}:
                            value += 0.05

                        return float(value / max(1.0, cost))

                    candidates = [step] + list(remaining_steps)
                    best = step
                    best_score = _score(step)
                    best_decl = _declared_index(step)
                    for stp in candidates[1:]:
                        try:
                            sc = _score(stp)
                        except Exception:
                            sc = -1e9
                        di = _declared_index(stp)
                        if (sc > best_score) or (sc == best_score and di < best_decl):
                            best = stp
                            best_score = sc
                            best_decl = di
                    if best is not step:
                        remaining_steps.insert(0, step)
                        try:
                            remaining_steps.remove(best)
                        except ValueError:
                            pass
                        step = best
                except Exception:
                    # Best-effort only: if LVS crashes, fall back to FIFO behavior.
                    pass
            # step is SetupSpec or GateSpec (duck-typed)
            name = getattr(step, "name", None) or f"{kind}-{idx:02d}"
            cmd = list(getattr(step, "cmd", []) or [])
            timeout_seconds = int(getattr(step, "timeout_seconds", 900) or 900)
            skip_if_missing = bool(getattr(step, "skip_if_missing", False))
            hard = bool(getattr(step, "hard", True)) if hasattr(step, "hard") else True

            log_path = out_dir / f"{name}.log"
            step_type = getattr(step, "type", "cmd") or "cmd"
            oracle_artifacts: list[str] = []
            step_env = env

            if suite_deadline_ts is not None:
                remaining = int(suite_deadline_ts - time.time())
                if remaining <= 0:
                    log_path.write_text(redact_text(f"SUITE_TIMEOUT: verification budget exhausted before running {name}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=124, duration_ms=0, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"verification budget exhausted (suite timeout) before {name}"
                    if hard:
                        break
                    continue
                timeout_seconds = max(1, min(timeout_seconds, remaining))

            # Special gate type: docs-as-tests.
            # Generates pytest tests from markdown specs before running pytest.
            if kind == "gate" and step_type == "docs_as_tests":
                try:
                    cfg = getattr(step, "docs_as_tests", None)
                    if cfg is None:
                        raise ValueError("docs_as_tests config missing")
                    spec_dirs = list(getattr(cfg, "spec_dirs", []) or [])
                    tags = list(getattr(cfg, "tags", []) or [])
                    language = str(getattr(cfg, "language", "python") or "python").strip().lower()
                    missing_policy = str(getattr(cfg, "missing_policy", "fail") or "fail").strip().lower()
                    if missing_policy not in {"fail", "skip"}:
                        missing_policy = "fail"
                    rel_out = str(getattr(cfg, "out_dir", ".code_assist/oracle/docs_as_tests/generated") or ".code_assist/oracle/docs_as_tests/generated")
                    gen_dir = (cwd / rel_out).resolve()

                    oracle_dir = (self.artifacts_dir / task_id / "oracle" / "docs_as_tests" / name).resolve()
                    oracle_dir.mkdir(parents=True, exist_ok=True)
                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(
                        json.dumps(
                            redact_json(
                                {
                                    "oracle_type": "docs_as_tests",
                                    "gate_name": name,
                                    "language": language,
                                    "spec_dirs": spec_dirs,
                                    "tags": tags,
                                    "generated_out_dir": rel_out,
                                }
                            ),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    oracle_artifacts.append(str(spec_path))

                    comp = compile_docs_as_tests(repo_root=cwd, spec_dirs=spec_dirs, out_dir=gen_dir, tags=tags, language=language)
                    compile_path = oracle_dir / "compile_result.json"
                    compile_path.write_text(json.dumps(redact_json(comp.model_dump()), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(compile_path))

                    # Basic oracle-quality signals for generated tests (deterministic, best-effort).
                    try:
                        q = self._quality_from_generated_python(generated_files=list(comp.generated_files or []))
                        qpath = oracle_dir / "quality.json"
                        qpath.write_text(json.dumps(q, indent=2, ensure_ascii=False), encoding="utf-8")
                        oracle_artifacts.append(str(qpath))
                    except Exception:
                        pass

                    # If no blocks were found, optionally SKIP (treat as "missing specs") instead of
                    # invoking the test runner on an empty directory (pytest would return exit code 5).
                    if not (comp.generated_files or []) and missing_policy == "skip":
                        log_path.write_text(
                            redact_text(
                                f"SKIPPED: no docs-as-tests blocks found under spec_dirs={spec_dirs} tags={tags} (missing_policy=skip)\n"
                            ),
                            encoding="utf-8",
                        )
                        results.append(GateResult(name=name, status="SKIP", return_code=127, duration_ms=0, log_path=str(log_path)))
                        log_refs.append(str(log_path))
                        continue

                    # Copy generated tests into artifacts for audit/export (best-effort).
                    copied_dir = oracle_dir / "generated_tests"
                    copied_dir.mkdir(parents=True, exist_ok=True)
                    copied: list[str] = []
                    for gf in comp.generated_files:
                        try:
                            src = Path(gf)
                            dst = copied_dir / src.name
                            dst.write_text(src.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                            copied.append(str(dst))
                        except Exception:
                            continue
                    copied_index = oracle_dir / "generated_tests.json"
                    copied_index.write_text(json.dumps({"files": copied}, indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(copied_index))

                    if language == "python":
                        junit_last_path = oracle_dir / "junit.xml"
                        junit_path = oracle_dir / f"junit.{safe_run}.xml"
                        # If caller didn't specify a command, default to running pytest over the generated dir.
                        if not cmd:
                            cmd = ["python", "-m", "pytest", str(gen_dir), "-q", "--junitxml", str(junit_path)]
                        else:
                            # Ensure we run against generated dir and emit junit.
                            if str(gen_dir) not in cmd:
                                cmd = list(cmd) + [str(gen_dir)]
                            if "--junitxml" not in cmd:
                                cmd = list(cmd) + ["--junitxml", str(junit_path)]
                        oracle_artifacts.append(str(junit_path))
                    elif language == "javascript":
                        # Node built-in test runner (portable, no project deps).
                        if not cmd:
                            cmd = ["node", "--test", str(gen_dir)]
                        else:
                            if str(gen_dir) not in cmd:
                                cmd = list(cmd) + [str(gen_dir)]
                    else:
                        raise ValueError(f"Unsupported docs_as_tests language: {language!r}")
                except Exception as e:
                    log_path.write_text(redact_text(f"DOCS_AS_TESTS_SETUP_FAIL: {e}\n"), encoding="utf-8")
                    results.append(
                        GateResult(
                            name=name,
                            status="FAIL",
                            return_code=2,
                            duration_ms=0,
                            log_path=str(log_path),
                        )
                    )
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"docs_as_tests setup failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: golden traces replay.
            # Replays repo-owned traces and compares outputs deterministically.
            if kind == "gate" and step_type == "golden_traces":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "golden_traces" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "golden_traces", None)
                    if cfg is None:
                        raise ValueError("golden_traces config missing")
                    trace_paths = list(getattr(cfg, "trace_paths", []) or ["oracle/traces"])
                    require_nonempty = bool(getattr(cfg, "require_nonempty", True))
                    cmp_stdout = bool(getattr(cfg, "compare_stdout", True))
                    cmp_stderr = bool(getattr(cfg, "compare_stderr", True))
                    cmp_rc = bool(getattr(cfg, "compare_return_code", True))

                    trace_files = iter_trace_files(repo_root=cwd, trace_paths=trace_paths)
                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(
                        json.dumps(
                            redact_json(
                                {
                                    "oracle_type": "golden_traces",
                                    "gate_name": name,
                                    "trace_paths": trace_paths,
                                    "trace_files": [str(p) for p in trace_files],
                                    "compare": {"stdout": cmp_stdout, "stderr": cmp_stderr, "return_code": cmp_rc},
                                    "require_nonempty": require_nonempty,
                                }
                            ),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    oracle_artifacts.append(str(spec_path))

                    cases_total = 0
                    cases_failed = 0
                    case_results: list[dict[str, object]] = []
                    diffs_dir = oracle_dir / "diffs"
                    diffs_dir.mkdir(parents=True, exist_ok=True)

                    for tf in trace_files:
                        cases = load_trace_cases(trace_file=tf)
                        for c in cases:
                            cases_total += 1
                            case_start = time.time()
                            case_cwd = (cwd / c.cwd).resolve() if c.cwd else cwd
                            # Defense-in-depth: trace case cwd must stay within repo root.
                            try:
                                case_cwd.relative_to(cwd.resolve())
                            except Exception:
                                raise PolicyError(f"golden_traces case cwd escapes repo root: {c.cwd!r}")
                            case_env = dict(env)
                            if c.env:
                                case_env.update({str(k): str(v) for k, v in c.env.items()})

                            # Validate commands under policy (if enabled).
                            if self.policy is not None:
                                self.policy.validate_command(list(c.cmd), kind="gate")

                            proc = self._run_cmd(
                                cmd=list(c.cmd),
                                cwd=case_cwd,
                                env=case_env,
                                timeout_seconds=timeout_seconds,
                                sandbox=sandbox,
                            )
                            ok = True
                            diffs: list[str] = []
                            if cmp_rc and c.expect.return_code is not None and int(proc.returncode) != int(c.expect.return_code):
                                ok = False
                                diffs.append(f"return_code expected {c.expect.return_code} got {proc.returncode}")
                            if cmp_stdout and c.expect.stdout is not None and proc.stdout != c.expect.stdout:
                                ok = False
                                diffs.append("stdout mismatch")
                            if cmp_stderr and c.expect.stderr is not None and proc.stderr != c.expect.stderr:
                                ok = False
                                diffs.append("stderr mismatch")

                            diff_path = None
                            if not ok:
                                cases_failed += 1
                                safe_case = "".join(ch if (ch.isalnum() or ch in {"-", "_", "."}) else "_" for ch in str(c.case_id))[:80] or "case"
                                diff_path = diffs_dir / f"{safe_case}.json"
                                diff_path.write_text(
                                    json.dumps(
                                        redact_json(
                                            {
                                                "id": c.case_id,
                                                "cmd": list(c.cmd),
                                                "cwd": str(case_cwd),
                                                "expect": {"return_code": c.expect.return_code, "stdout": c.expect.stdout, "stderr": c.expect.stderr},
                                                "actual": {"return_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr},
                                                "diffs": diffs,
                                            }
                                        ),
                                        indent=2,
                                    ),
                                    encoding="utf-8",
                                )
                                oracle_artifacts.append(str(diff_path))

                            case_results.append(
                                {
                                    "id": c.case_id,
                                    "trace_file": str(tf),
                                    "ok": bool(ok),
                                    "duration_ms": int((time.time() - case_start) * 1000),
                                    "diff_path": str(diff_path) if diff_path else None,
                                }
                            )

                    duration_ms = int((time.time() - start) * 1000)
                    if require_nonempty and cases_total == 0:
                        status = "FAIL"
                        rc = 2
                        msg = "No traces found/loaded (require_nonempty=true)."
                    else:
                        status = "PASS" if cases_failed == 0 else "FAIL"
                        rc = 0 if status == "PASS" else 1
                        msg = f"golden_traces cases={cases_total} failed={cases_failed}"

                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(
                        json.dumps(
                            redact_json(
                                {
                                    "oracle_type": "golden_traces",
                                    "gate_name": name,
                                    "status": status,
                                    "duration_ms": duration_ms,
                                    "summary": msg,
                                    "cases_total": cases_total,
                                    "cases_failed": cases_failed,
                                    "case_results": case_results,
                                }
                            ),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    oracle_artifacts.append(str(run_path))

                    log_text = msg + "\n"
                    log_path.write_text(redact_text(log_text), encoding="utf-8")
                    gate_result = GateResult(name=name, status=status, return_code=rc, duration_ms=duration_ms, log_path=str(log_path))
                    results.append(gate_result)
                    log_refs.append(str(log_path))
                    
                    # Priority 4.2: Metrics & Monitoring - Record gate execution
                    try:
                        metrics = get_metrics_collector()
                        metrics.record_gate_execution(
                            gate_name=name,
                            duration_ms=float(duration_ms),
                            status=status,
                            return_code=rc,
                        )
                    except Exception:
                        pass  # Metrics recording is optional
                    
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = msg
                        # MVP "counterexample → spec patch" artifact.
                        try:
                            (oracle_dir / "spec_patch.md").write_text(
                                "\n".join(
                                    [
                                        "# Suggested Spec Patch (MVP)",
                                        "",
                                        "This differential trace gate detected divergence. Consider adding an ACCEPTANCE block describing which behavior is correct.",
                                        "",
                                        "Suggested addition (example):",
                                        "",
                                        "```markdown",
                                        "ACCEPTANCE: regression_differential_divergence",
                                        "```python",
                                        "# Encode the expected behavior for the divergent case.",
                                        "def test_regression_differential_divergence():",
                                        "    raise NotImplementedError",
                                        "```",
                                        "```",
                                        "",
                                        f"Gate: {name}",
                                        f"Run: {safe_run}",
                                        "",
                                    ]
                                )
                                + "\n",
                                encoding="utf-8",
                            )
                        except Exception:
                            pass
                        if hard:
                            break
                    continue
                except PolicyError as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"POLICY_REJECTED: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=126, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"Policy rejected golden_traces {name}: {e}"
                    if hard:
                        break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"GOLDEN_TRACES_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"golden_traces failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: spec lint (SpecLint).
            if kind == "gate" and step_type == "spec_lint":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "spec_lint" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "spec_lint", None)
                    if cfg is None:
                        raise ValueError("spec_lint config missing")
                    spec_dirs = list(getattr(cfg, "spec_dirs", []) or ["spec"])
                    missing_policy = str(getattr(cfg, "missing_policy", "fail") or "fail").strip().lower()
                    if missing_policy not in {"fail", "skip"}:
                        missing_policy = "fail"
                    cfg_dict = {
                        "auto_questions": bool(getattr(cfg, "auto_questions", True)),
                        "blocking_questions": bool(getattr(cfg, "blocking_questions", True)),
                        "require_edge_case_tables": bool(getattr(cfg, "require_edge_case_tables", True)),
                        "require_threat_model_for_networked": bool(getattr(cfg, "require_threat_model_for_networked", True)),
                        "vague_terms": list(getattr(cfg, "vague_terms", []) or []),
                        "missing_policy": missing_policy,
                    }

                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(
                        json.dumps(
                            redact_json({"oracle_type": "spec_lint", "gate_name": name, "spec_dirs": spec_dirs, "config": cfg_dict}),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    oracle_artifacts.append(str(spec_path))

                    report = run_spec_lint(repo_root=cwd, spec_dirs=spec_dirs, config=cfg_dict)
                    report_path = oracle_dir / "spec_lint_report.json"
                    report_path.write_text(json.dumps(redact_json(report), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(report_path))

                    questions = list(report.get("questions") or [])
                    q_path = oracle_dir / "oracle_questions.json"
                    q_path2 = oracle_dir / f"oracle_questions.{safe_run}.json"
                    q_path.write_text(json.dumps(redact_json({"questions": questions}), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(q_path))
                    try:
                        q_path2.write_text(q_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(q_path2))
                    except Exception:
                        pass

                    duration_ms = int((time.time() - start) * 1000)
                    # Special handling: "missing specs" can be treated as SKIP (non-failing) if configured.
                    # This is useful for repos that haven't adopted the spec/ (orchestrator metadata) convention yet, while still
                    # keeping strict behavior available.
                    stats = dict(report.get("stats") or {})
                    spec_files = int(stats.get("spec_files") or 0)
                    errors = list(report.get("errors") or [])
                    is_missing_specs = (
                        spec_files == 0
                        and any(isinstance(e, dict) and str(e.get("rule_id") or "") == "EXPORTED_APIS_REQUIRE_SPECS" for e in errors)
                    )
                    if is_missing_specs and missing_policy == "skip":
                        status = "SKIP"
                        rc = 127
                    else:
                        status = "PASS" if bool(report.get("ok", False)) else "FAIL"
                        rc = 0 if status == "PASS" else 1
                    warnings = list(report.get("warnings") or [])
                    msg = f"spec_lint ok={report.get('ok')} errors={len(errors)} warnings={len(warnings)}"
                    # Make failures debuggable from the gate log (UI/CLI often surfaces only this file).
                    # The full machine-readable report is always written to `report_path` above.
                    detail_lines: list[str] = []
                    if status == "SKIP" and is_missing_specs:
                        detail_lines.append(f"SKIPPED: missing specs under spec_dirs={spec_dirs} (missing_policy=skip)")
                    if errors:
                        e0 = errors[0] if isinstance(errors[0], dict) else {"message": str(errors[0])}
                        rid = str(e0.get("rule_id") or "SPEC_LINT")
                        emsg = str(e0.get("message") or "").strip()
                        f0 = str(e0.get("file") or "").strip()
                        b0 = str(e0.get("block_id") or "").strip()
                        parts = [f"first_error.rule_id={rid}"]
                        if emsg:
                            parts.append(f"first_error.message={emsg}")
                        if f0:
                            parts.append(f"first_error.file={f0}")
                        if b0:
                            parts.append(f"first_error.block_id={b0}")
                        detail_lines.append(" / ".join(parts))
                    detail_lines.append(f"report_path={report_path}")

                    run_obj = {"oracle_type": "spec_lint", "gate_name": name, "status": status, "duration_ms": duration_ms, "summary": msg}
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(run_path))
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass

                    log_txt = msg + "\n"
                    if detail_lines:
                        log_txt += "\n".join(detail_lines) + "\n"
                    log_path.write_text(redact_text(log_txt), encoding="utf-8")
                    results.append(GateResult(name=name, status=status, return_code=rc, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = detail_lines[0] if detail_lines else msg
                        if hard:
                            break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"SPEC_LINT_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"spec_lint failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: properties / invariants (MVP).
            # Compiles INVARIANT blocks and runs pytest; stores oracle_spec/oracle_run plus any .hypothesis dir.
            if kind == "gate" and step_type == "properties":
                try:
                    cfg = getattr(step, "properties", None)
                    if cfg is None:
                        raise ValueError("properties config missing")
                    spec_dirs = list(getattr(cfg, "spec_dirs", []) or ["spec"])
                    rel_out = str(getattr(cfg, "out_dir", ".code_assist/oracle/properties/generated") or ".code_assist/oracle/properties/generated")
                    seed_env_var = str(getattr(cfg, "hypothesis_seed_env_var", "HYPOTHESIS_SEED") or "HYPOTHESIS_SEED")
                    gen_dir = (cwd / rel_out).resolve()

                    oracle_dir = (self.artifacts_dir / task_id / "oracle" / "properties" / name).resolve()
                    oracle_dir.mkdir(parents=True, exist_ok=True)

                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(
                        json.dumps(
                            redact_json(
                                {
                                    "oracle_type": "properties",
                                    "gate_name": name,
                                    "spec_dirs": spec_dirs,
                                    "tag": "INVARIANT",
                                    "generated_out_dir": rel_out,
                                    "hypothesis_seed_env_var": seed_env_var,
                                }
                            ),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    oracle_artifacts.append(str(spec_path))

                    comp = compile_docs_as_tests(repo_root=cwd, spec_dirs=spec_dirs, out_dir=gen_dir, tags=["INVARIANT"], language="python")
                    compile_path = oracle_dir / "compile_result.json"
                    compile_path.write_text(json.dumps(redact_json(comp.model_dump()), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(compile_path))

                    # Basic oracle-quality signals for generated tests (deterministic, best-effort).
                    try:
                        q = self._quality_from_generated_python(generated_files=list(comp.generated_files or []))
                        qpath = oracle_dir / "quality.json"
                        qpath.write_text(json.dumps(q, indent=2, ensure_ascii=False), encoding="utf-8")
                        oracle_artifacts.append(str(qpath))
                    except Exception:
                        pass

                    # Copy generated tests into artifacts for audit/regression promotion (best-effort).
                    copied_dir = oracle_dir / "generated_tests"
                    copied_dir.mkdir(parents=True, exist_ok=True)
                    copied: list[str] = []
                    for gf in comp.generated_files:
                        try:
                            src = Path(gf)
                            dst = copied_dir / src.name
                            dst.write_text(src.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                            copied.append(str(dst))
                        except Exception:
                            continue
                    copied_index = oracle_dir / "generated_tests.json"
                    copied_index.write_text(json.dumps({"files": copied}, indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(copied_index))

                    # Default runner for properties: pytest over generated dir.
                    if not cmd:
                        cmd = ["python", "-m", "pytest", str(gen_dir), "-q"]
                except Exception as e:
                    log_path.write_text(redact_text(f"PROPERTIES_SETUP_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=0, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"properties setup failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: metamorphic testing (baseline vs transformed variants).
            if kind == "gate" and step_type == "metamorphic":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "metamorphic" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "metamorphic", None)
                    if cfg is None:
                        raise ValueError("metamorphic config missing")
                    trace_paths = list(getattr(cfg, "trace_paths", []) or ["oracle/metamorphic"])
                    require_nonempty = bool(getattr(cfg, "require_nonempty", True))
                    cmp_stdout = bool(getattr(cfg, "compare_stdout", True))
                    cmp_stderr = bool(getattr(cfg, "compare_stderr", False))
                    cmp_rc = bool(getattr(cfg, "compare_return_code", True))

                    trace_files = iter_metamorphic_files(repo_root=cwd, trace_paths=trace_paths)
                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(
                        json.dumps(
                            redact_json(
                                {
                                    "oracle_type": "metamorphic",
                                    "gate_name": name,
                                    "trace_paths": trace_paths,
                                    "trace_files": [str(p) for p in trace_files],
                                    "compare": {"stdout": cmp_stdout, "stderr": cmp_stderr, "return_code": cmp_rc},
                                    "require_nonempty": require_nonempty,
                                }
                            ),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    oracle_artifacts.append(str(spec_path))

                    cases_total = 0
                    mismatches = 0
                    case_results: list[dict[str, object]] = []
                    diffs_dir = oracle_dir / "diffs"
                    diffs_dir.mkdir(parents=True, exist_ok=True)

                    for tf in trace_files:
                        cases = load_metamorphic_cases(trace_file=tf)
                        for c in cases:
                            case_start = time.time()
                            cases_total += 1

                            base_cwd = (cwd / c.baseline.cwd).resolve() if c.baseline.cwd else cwd
                            try:
                                base_cwd.relative_to(cwd.resolve())
                            except Exception:
                                raise PolicyError(f"metamorphic baseline cwd escapes repo root: {c.baseline.cwd!r}")
                            base_env = dict(step_env)
                            if isinstance(c.baseline.env, dict):
                                base_env.update({str(k): str(v) for k, v in c.baseline.env.items()})
                            if self.policy is not None:
                                self.policy.validate_command(list(c.baseline.cmd), kind="gate")
                            p0 = self._run_cmd(
                                cmd=list(c.baseline.cmd),
                                cwd=base_cwd,
                                env=base_env,
                                timeout_seconds=timeout_seconds,
                                sandbox=sandbox,
                            )

                            case_ok = True
                            case_diff_paths: list[str] = []

                            for v in c.variants:
                                v_cwd = (cwd / v.run.cwd).resolve() if v.run.cwd else cwd
                                try:
                                    v_cwd.relative_to(cwd.resolve())
                                except Exception:
                                    raise PolicyError(f"metamorphic variant cwd escapes repo root: {v.run.cwd!r}")
                                v_env = dict(step_env)
                                if isinstance(v.run.env, dict):
                                    v_env.update({str(k): str(val) for k, val in v.run.env.items()})
                                if self.policy is not None:
                                    self.policy.validate_command(list(v.run.cmd), kind="gate")
                                pv = self._run_cmd(
                                    cmd=list(v.run.cmd),
                                    cwd=v_cwd,
                                    env=v_env,
                                    timeout_seconds=timeout_seconds,
                                    sandbox=sandbox,
                                )

                                diffs: list[str] = []
                                ok = True
                                if cmp_rc and pv.returncode != p0.returncode:
                                    ok = False
                                    diffs.append(f"return_code baseline={p0.returncode} variant={pv.returncode}")
                                if cmp_stdout and pv.stdout != p0.stdout:
                                    ok = False
                                    diffs.append("stdout mismatch")
                                if cmp_stderr and pv.stderr != p0.stderr:
                                    ok = False
                                    diffs.append("stderr mismatch")

                                if not ok:
                                    case_ok = False
                                    mismatches += 1
                                    safe_case = self._safe_key(str(c.case_id))
                                    safe_var = self._safe_key(str(v.variant_id))
                                    diff_path = diffs_dir / f"{safe_case}__{safe_var}.json"
                                    diff_path.write_text(
                                        json.dumps(
                                            redact_json(
                                                {
                                                    "id": c.case_id,
                                                    "trace_file": str(tf),
                                                    "baseline": {
                                                        "cmd": list(c.baseline.cmd),
                                                        "return_code": p0.returncode,
                                                        "stdout": p0.stdout,
                                                        "stderr": p0.stderr,
                                                    },
                                                    "variant": {
                                                        "id": v.variant_id,
                                                        "cmd": list(v.run.cmd),
                                                        "return_code": pv.returncode,
                                                        "stdout": pv.stdout,
                                                        "stderr": pv.stderr,
                                                    },
                                                    "diffs": diffs,
                                                }
                                            ),
                                            indent=2,
                                        ),
                                        encoding="utf-8",
                                    )
                                    oracle_artifacts.append(str(diff_path))
                                    case_diff_paths.append(str(diff_path))

                            case_results.append(
                                {
                                    "id": c.case_id,
                                    "trace_file": str(tf),
                                    "ok": bool(case_ok),
                                    "duration_ms": int((time.time() - case_start) * 1000),
                                    "diff_paths": list(case_diff_paths),
                                }
                            )

                    duration_ms = int((time.time() - start) * 1000)
                    if require_nonempty and cases_total == 0:
                        status = "FAIL"
                        rc = 2
                        msg = "No metamorphic cases found/loaded (require_nonempty=true)."
                    else:
                        status = "PASS" if mismatches == 0 else "FAIL"
                        rc = 0 if status == "PASS" else 1
                        msg = f"metamorphic cases={cases_total} mismatches={mismatches}"

                    run_path = oracle_dir / "oracle_run.json"
                    run_path.write_text(
                        json.dumps(
                            redact_json(
                                {
                                    "oracle_type": "metamorphic",
                                    "gate_name": name,
                                    "status": status,
                                    "duration_ms": duration_ms,
                                    "summary": msg,
                                    "cases_total": cases_total,
                                    "mismatches": mismatches,
                                    "case_results": case_results,
                                }
                            ),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    oracle_artifacts.append(str(run_path))

                    log_path.write_text(redact_text(msg + "\n"), encoding="utf-8")
                    results.append(
                        GateResult(name=name, status=status, return_code=rc, duration_ms=duration_ms, log_path=str(log_path))
                    )
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = msg
                        if hard:
                            break
                    continue
                except PolicyError as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"POLICY_REJECTED: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=126, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"Policy rejected metamorphic {name}: {e}"
                    if hard:
                        break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"METAMORPHIC_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"metamorphic failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: differential testing via traces.
            if kind == "gate" and step_type == "differential_traces":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "differential_traces" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "differential_traces", None)
                    if cfg is None:
                        raise ValueError("differential_traces config missing")
                    trace_paths = list(getattr(cfg, "trace_paths", []) or ["oracle/differential_traces"])
                    require_nonempty = bool(getattr(cfg, "require_nonempty", True))
                    cmp_stdout = bool(getattr(cfg, "compare_stdout", True))
                    cmp_stderr = bool(getattr(cfg, "compare_stderr", False))
                    cmp_rc = bool(getattr(cfg, "compare_return_code", True))

                    trace_files = iter_diff_trace_files(repo_root=cwd, trace_paths=trace_paths)
                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(
                        json.dumps(
                            redact_json(
                                {
                                    "oracle_type": "differential_traces",
                                    "gate_name": name,
                                    "trace_paths": trace_paths,
                                    "trace_files": [str(p) for p in trace_files],
                                    "compare": {"stdout": cmp_stdout, "stderr": cmp_stderr, "return_code": cmp_rc},
                                    "require_nonempty": require_nonempty,
                                }
                            ),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    oracle_artifacts.append(str(spec_path))

                    cases_total = 0
                    cases_failed = 0
                    case_results: list[dict[str, object]] = []
                    diffs_dir = oracle_dir / "diffs"
                    diffs_dir.mkdir(parents=True, exist_ok=True)

                    for tf in trace_files:
                        cases = load_diff_cases(trace_file=tf)
                        for c in cases:
                            cases_total += 1
                            case_start = time.time()
                            case_cwd = (cwd / c.cwd).resolve() if c.cwd else cwd
                            try:
                                case_cwd.relative_to(cwd.resolve())
                            except Exception:
                                raise PolicyError(f"differential_traces case cwd escapes repo root: {c.cwd!r}")

                            if self.policy is not None:
                                self.policy.validate_command(list(c.cmd_a), kind="gate")
                                self.policy.validate_command(list(c.cmd_b), kind="gate")

                            pa = self._run_cmd(cmd=list(c.cmd_a), cwd=case_cwd, env=step_env, timeout_seconds=timeout_seconds, sandbox=sandbox)
                            pb = self._run_cmd(cmd=list(c.cmd_b), cwd=case_cwd, env=step_env, timeout_seconds=timeout_seconds, sandbox=sandbox)

                            ok = True
                            diffs: list[str] = []
                            if cmp_rc and pa.returncode != pb.returncode:
                                ok = False
                                diffs.append(f"return_code a={pa.returncode} b={pb.returncode}")
                            if cmp_stdout and pa.stdout != pb.stdout:
                                ok = False
                                diffs.append("stdout mismatch")
                            if cmp_stderr and pa.stderr != pb.stderr:
                                ok = False
                                diffs.append("stderr mismatch")

                            diff_path = None
                            if not ok:
                                cases_failed += 1
                                safe_case = self._safe_key(str(c.case_id))
                                diff_path = diffs_dir / f"{safe_case}.json"
                                diff_path.write_text(
                                    json.dumps(
                                        redact_json(
                                            {
                                                **summarize_case(case=c),
                                                "trace_file": str(tf),
                                                "a": {"return_code": pa.returncode, "stdout": pa.stdout, "stderr": pa.stderr},
                                                "b": {"return_code": pb.returncode, "stdout": pb.stdout, "stderr": pb.stderr},
                                                "diffs": diffs,
                                            }
                                        ),
                                        indent=2,
                                    ),
                                    encoding="utf-8",
                                )
                                oracle_artifacts.append(str(diff_path))

                            case_results.append(
                                {
                                    "id": c.case_id,
                                    "trace_file": str(tf),
                                    "ok": bool(ok),
                                    "duration_ms": int((time.time() - case_start) * 1000),
                                    "diff_path": str(diff_path) if diff_path else None,
                                }
                            )

                    duration_ms = int((time.time() - start) * 1000)
                    if require_nonempty and cases_total == 0:
                        status = "FAIL"
                        rc = 2
                        msg = "No differential traces found/loaded (require_nonempty=true)."
                    else:
                        status = "PASS" if cases_failed == 0 else "FAIL"
                        rc = 0 if status == "PASS" else 1
                        msg = f"differential_traces cases={cases_total} failed={cases_failed}"

                    run_path = oracle_dir / "oracle_run.json"
                    run_path.write_text(
                        json.dumps(
                            redact_json(
                                {
                                    "oracle_type": "differential_traces",
                                    "gate_name": name,
                                    "status": status,
                                    "duration_ms": duration_ms,
                                    "summary": msg,
                                    "cases_total": cases_total,
                                    "cases_failed": cases_failed,
                                    "case_results": case_results,
                                }
                            ),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    oracle_artifacts.append(str(run_path))

                    log_path.write_text(redact_text(msg + "\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status=status, return_code=rc, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = msg
                        if hard:
                            break
                    continue
                except PolicyError as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"POLICY_REJECTED: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=126, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"Policy rejected differential_traces {name}: {e}"
                    if hard:
                        break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"DIFFERENTIAL_TRACES_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"differential_traces failed: {e}"
                    if hard:
                        break
                    continue
                except PolicyError as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"POLICY_REJECTED: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=126, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"Policy rejected golden_traces {name}: {e}"
                    if hard:
                        break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"GOLDEN_TRACES_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"golden_traces failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: fuzz
            if kind == "gate" and step_type == "fuzz":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "fuzz" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "fuzz", None)
                    if cfg is None:
                        raise ValueError("fuzz config missing")
                    iterations = max(1, int(getattr(cfg, "iterations", 50) or 50))
                    seed_start = getattr(cfg, "seed_start", None)
                    seed_env = str(getattr(cfg, "seed_env_var", "FUZZ_SEED") or "FUZZ_SEED")
                    stop_on_failure = bool(getattr(cfg, "stop_on_failure", True))

                    if not cmd:
                        raise ValueError("fuzz gate requires cmd (command to fuzz)")

                    if seed_start is None:
                        seed_start = int(time.time())
                    seed_start = int(seed_start)

                    results_list: list[dict[str, object]] = []
                    any_failed = False
                    first_fail: dict[str, object] | None = None
                    for i in range(0, iterations):
                        seed = seed_start + i
                        it_env = dict(step_env)
                        it_env[seed_env] = str(seed)
                        proc = self._run_cmd(cmd=cmd, cwd=cwd, env=it_env, timeout_seconds=timeout_seconds, sandbox=sandbox)
                        ok = proc.returncode == 0
                        results_list.append({"iteration": i + 1, "seed": seed, "return_code": int(proc.returncode), "ok": bool(ok)})
                        if not ok:
                            any_failed = True
                            if first_fail is None:
                                first_fail = {
                                    "iteration": i + 1,
                                    "seed": seed,
                                    "cmd": list(cmd),
                                    "return_code": int(proc.returncode),
                                    "stdout": proc.stdout,
                                    "stderr": proc.stderr,
                                }
                            if stop_on_failure:
                                break

                    duration_ms = int((time.time() - start) * 1000)
                    status = "FAIL" if any_failed else "PASS"
                    rc = 1 if status == "FAIL" else 0
                    run_obj = {
                        "oracle_type": "fuzz",
                        "gate_name": name,
                        "status": status,
                        "duration_ms": duration_ms,
                        "iterations": iterations,
                        "seed_start": seed_start,
                        "seed_env_var": seed_env,
                        "results": results_list,
                        "first_failure": first_fail,
                    }
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    oracle_artifacts.append(str(run_path))

                    msg = f"fuzz iterations={len(results_list)}/{iterations} status={status}"
                    if first_fail is not None:
                        msg += f" first_fail_seed={first_fail.get('seed')}"
                    log_path.write_text(redact_text(msg + "\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status=status, return_code=rc, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = msg
                        if hard:
                            break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"FUZZ_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"fuzz failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: mutation testing (python-only, deterministic).
            if kind == "gate" and step_type == "mutation":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "mutation" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "mutation", None)
                    if cfg is None:
                        raise ValueError("mutation config missing")

                    mcmd = list(getattr(cfg, "cmd", []) or [])
                    if not mcmd:
                        mcmd = ["pytest", "-q"]
                    include_globs = list(getattr(cfg, "include_globs", []) or ["**/*.py"])
                    exclude_globs = list(getattr(cfg, "exclude_globs", []) or ["tests/**", ".code_assist/**", "**/__pycache__/**"])
                    changed_only = bool(getattr(cfg, "changed_files_only", True))
                    max_mut = max(0, int(getattr(cfg, "max_mutations", 25) or 25))
                    seed = int(getattr(cfg, "seed", 1337) or 1337)

                    # Discover mutation targets.
                    candidates: list[Path] = []
                    if changed_only:
                        try:
                            proc = subprocess.run(["git", "diff", "--name-only"], cwd=str(cwd), capture_output=True, text=True)
                            rels = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
                            for rel in rels:
                                p = (cwd / rel).resolve()
                                if p.exists() and p.is_file() and p.suffix == ".py":
                                    candidates.append(p)
                        except Exception:
                            candidates = []

                    if not candidates:
                        for g in include_globs:
                            for p in cwd.glob(str(g)):
                                if not p.is_file() or p.suffix != ".py":
                                    continue
                                sp = str(p.relative_to(cwd)).replace("\\", "/")
                                excluded = False
                                for ex in exclude_globs:
                                    try:
                                        if Path(sp).match(ex):
                                            excluded = True
                                            break
                                    except Exception:
                                        continue
                                if excluded:
                                    continue
                                candidates.append(p.resolve())
                        candidates = sorted(set(candidates), key=lambda x: str(x))[:200]

                    muts = enumerate_mutations(paths=candidates, seed=seed, max_mutations=max_mut)
                    if not muts:
                        duration_ms = int((time.time() - start) * 1000)
                        msg = "mutation: no mutation sites found (SKIP)"
                        run_obj = {
                            "oracle_type": "mutation",
                            "gate_name": name,
                            "status": "SKIP",
                            "duration_ms": duration_ms,
                            "summary": msg,
                            "mutations_total": 0,
                            "mutations_killed": 0,
                            "mutations_survived": 0,
                            "mutation_score": None,
                        }
                        run_path = oracle_dir / "oracle_run.json"
                        run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                        run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                        try:
                            run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                            oracle_artifacts.append(str(run_path2))
                        except Exception:
                            pass
                        oracle_artifacts.append(str(run_path))
                        log_path.write_text(redact_text(msg + "\n"), encoding="utf-8")
                        results.append(GateResult(name=name, status="SKIP", return_code=0, duration_ms=duration_ms, log_path=str(log_path)))
                        log_refs.append(str(log_path))
                        continue

                    # Cache originals.
                    originals: dict[Path, str] = {}
                    for m in muts:
                        if m.path not in originals:
                            try:
                                originals[m.path] = m.path.read_text(encoding="utf-8", errors="replace")
                            except Exception:
                                originals[m.path] = ""

                    killed = 0
                    survived = 0
                    total = 0
                    log_lines: list[str] = []
                    for m in muts:
                        src = originals.get(m.path, "")
                        new_src, ok_applied = apply_mutation(source=src, mutation=m)
                        if not ok_applied or new_src == src:
                            continue
                        try:
                            m.path.write_text(new_src, encoding="utf-8")
                        except Exception:
                            continue

                        total += 1
                        try:
                            proc2 = self._run_cmd(cmd=mcmd, cwd=cwd, env=step_env, timeout_seconds=timeout_seconds, sandbox=sandbox)
                            ok = proc2.returncode == 0
                            if ok:
                                survived += 1
                                log_lines.append(f"SURVIVED {m.kind} {m.path}:{m.lineno}:{m.col} -> {m.replacement_src}")
                            else:
                                killed += 1
                                log_lines.append(f"KILLED {m.kind} {m.path}:{m.lineno}:{m.col} -> {m.replacement_src}")
                        except Exception as e:
                            log_lines.append(f"ERROR {m.kind} {m.path}:{m.lineno}:{m.col} err={e}")
                        finally:
                            try:
                                m.path.write_text(src, encoding="utf-8")
                            except Exception:
                                pass

                    # Restore originals.
                    for p, s in originals.items():
                        try:
                            p.write_text(s, encoding="utf-8")
                        except Exception:
                            pass

                    duration_ms = int((time.time() - start) * 1000)
                    score = (float(killed) / float(max(1, total))) if total > 0 else 0.0
                    status = "PASS" if total > 0 else "SKIP"
                    msg = f"mutation total={total} killed={killed} survived={survived} score={score:.2f}"
                    log_path.write_text(redact_text("\n".join(log_lines) + ("\n" if log_lines else msg + "\n")), encoding="utf-8")

                    run_obj = {
                        "oracle_type": "mutation",
                        "gate_name": name,
                        "status": status,
                        "duration_ms": duration_ms,
                        "summary": msg,
                        "cmd": list(mcmd),
                        "mutations_total": int(total),
                        "mutations_killed": int(killed),
                        "mutations_survived": int(survived),
                        "mutation_score": float(score) if total > 0 else None,
                    }
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    oracle_artifacts.append(str(run_path))

                    results.append(GateResult(name=name, status=status, return_code=0 if status == "PASS" else 0, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    continue
                except Exception as e:
                    # Mutation testing is best-effort by design; errors should not fail verification.
                    duration_ms = int((time.time() - start) * 1000)
                    msg = f"mutation: ERROR (SKIP) {e}"
                    log_path.write_text(redact_text(msg + "\n"), encoding="utf-8")
                    run_obj = {"oracle_type": "mutation", "gate_name": name, "status": "SKIP", "duration_ms": duration_ms, "summary": msg}
                    try:
                        run_path = oracle_dir / "oracle_run.json"
                        run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                        run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                        try:
                            run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                            oracle_artifacts.append(str(run_path2))
                        except Exception:
                            pass
                        oracle_artifacts.append(str(run_path))
                    except Exception:
                        pass
                    results.append(GateResult(name=name, status="SKIP", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    continue

            # Special gate type: perf
            if kind == "gate" and step_type == "perf":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "perf" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "perf", None)
                    if cfg is None:
                        raise ValueError("perf config missing")
                    reps = max(1, int(getattr(cfg, "repetitions", 10) or 10))
                    max_reg = float(getattr(cfg, "max_regression_pct", 0.20) or 0.20)
                    baseline_rel = str(getattr(cfg, "baseline_relpath", ".code_assist/perf_baselines") or ".code_assist/perf_baselines")
                    create_if_missing = bool(getattr(cfg, "create_baseline_if_missing", True))

                    if not cmd:
                        raise ValueError("perf gate requires cmd (command to benchmark)")

                    durations_ms: list[int] = []
                    last_proc: subprocess.CompletedProcess[str] | None = None
                    for _ in range(reps):
                        it_start = time.time()
                        p = self._run_cmd(cmd=cmd, cwd=cwd, env=step_env, timeout_seconds=timeout_seconds, sandbox=sandbox)
                        last_proc = p
                        durations_ms.append(int((time.time() - it_start) * 1000))
                        if p.returncode != 0:
                            break

                    duration_ms = int((time.time() - start) * 1000)
                    mean_ms = float(sum(durations_ms) / max(1, len(durations_ms)))

                    baseline_dir = (cwd / baseline_rel).resolve()
                    baseline_dir.mkdir(parents=True, exist_ok=True)
                    baseline_path = baseline_dir / f"{name}.json"
                    baseline = None
                    if baseline_path.exists():
                        try:
                            baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
                        except Exception:
                            baseline = None

                    status = "PASS"
                    rc = 0
                    summary = f"perf reps={len(durations_ms)}/{reps} mean_ms={mean_ms:.2f}"
                    if last_proc is not None and last_proc.returncode != 0:
                        status = "FAIL"
                        rc = int(last_proc.returncode)
                        summary = f"perf command failed rc={last_proc.returncode}"
                    else:
                        if baseline is None:
                            if create_if_missing:
                                baseline_obj = {"name": name, "mean_ms": mean_ms, "created_at": int(time.time())}
                                baseline_path.write_text(json.dumps(redact_json(baseline_obj), indent=2), encoding="utf-8")
                                summary += " baseline_created=true"
                            else:
                                status = "FAIL"
                                rc = 2
                                summary += " baseline_missing=true"
                        else:
                            try:
                                base_mean = float(baseline.get("mean_ms"))
                                allowed = base_mean * (1.0 + max_reg)
                                if mean_ms > allowed:
                                    status = "FAIL"
                                    rc = 1
                                    summary += f" regression=true baseline_mean_ms={base_mean:.2f} allowed_ms={allowed:.2f}"
                                else:
                                    summary += f" baseline_mean_ms={base_mean:.2f} allowed_ms={allowed:.2f}"
                            except Exception:
                                status = "FAIL"
                                rc = 2
                                summary += " baseline_invalid=true"

                    run_obj = {
                        "oracle_type": "perf",
                        "gate_name": name,
                        "status": status,
                        "duration_ms": duration_ms,
                        "cmd": list(cmd),
                        "repetitions": reps,
                        "durations_ms": durations_ms,
                        "mean_ms": mean_ms,
                        "baseline_path": str(baseline_path),
                        "max_regression_pct": max_reg,
                        "summary": summary,
                    }
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    oracle_artifacts.append(str(run_path))

                    log_path.write_text(redact_text(summary + "\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status=status, return_code=rc, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = summary
                        if hard:
                            break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"PERF_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"perf failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: dependency audit
            if kind == "gate" and step_type == "dependency_audit":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "security" / "dependency_audit" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "dependency_audit", None)
                    mode = str(getattr(cfg, "mode", "auto") if cfg is not None else "auto").strip().lower()

                    audit_cmd: list[str] = list(cmd)
                    if not audit_cmd:
                        # Best-effort auto selection.
                        has_pkg = (cwd / "package.json").exists()
                        has_req = (cwd / "requirements.txt").exists() or (cwd / "pyproject.toml").exists()
                        if mode == "node" or (mode == "auto" and has_pkg and shutil.which("npm") is not None):
                            audit_cmd = ["npm", "audit", "--json"]
                        elif mode == "python" or (mode == "auto" and has_req and shutil.which("pip-audit") is not None):
                            audit_cmd = ["pip-audit", "-f", "json"]
                        else:
                            log_path.write_text(
                                redact_text("SKIPPED: dependency_audit requires npm (node) or pip-audit (python), or an explicit cmd.\n"),
                                encoding="utf-8",
                            )
                            results.append(GateResult(name=name, status="SKIP", return_code=127, duration_ms=0, log_path=str(log_path)))
                            log_refs.append(str(log_path))
                            continue

                    if self.policy is not None:
                        self.policy.validate_command(audit_cmd, kind="gate")

                    proc = self._run_cmd(cmd=audit_cmd, cwd=cwd, env=step_env, timeout_seconds=timeout_seconds, sandbox=sandbox)
                    duration_ms = int((time.time() - start) * 1000)
                    status = "PASS" if proc.returncode == 0 else "FAIL"
                    run_obj = {
                        "oracle_type": "dependency_audit",
                        "gate_name": name,
                        "status": status,
                        "duration_ms": duration_ms,
                        "cmd": audit_cmd,
                        "return_code": int(proc.returncode),
                        "stdout": proc.stdout,
                        "stderr": proc.stderr,
                    }
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    oracle_artifacts.append(str(run_path))

                    log_text = f"$ {' '.join(audit_cmd)}\n\nSTDOUT:\n{proc.stdout}\n\nSTDERR:\n{proc.stderr}\n"
                    log_path.write_text(redact_text(log_text), encoding="utf-8")
                    results.append(GateResult(name=name, status=status, return_code=int(proc.returncode), duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = f"dependency_audit failed with code {proc.returncode}"
                        if hard:
                            break
                    continue
                except PolicyError as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"POLICY_REJECTED: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=126, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"Policy rejected dependency_audit {name}: {e}"
                    if hard:
                        break
                    continue
                except subprocess.TimeoutExpired:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"TIMEOUT after {timeout_seconds}s\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=124, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"{name} timed out after {timeout_seconds}s"
                    if hard:
                        break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"DEPENDENCY_AUDIT_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"dependency_audit failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: red-team swarm (bounded, safe).
            if kind == "gate" and step_type == "red_team_swarm":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "security" / "red_team_swarm" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    def _clip(s: str | None, n: int = 20_000) -> str:
                        if not s:
                            return ""
                        if len(s) <= n:
                            return s
                        return s[:n] + f"\n... TRUNCATED ({len(s)} chars total) ..."

                    cfg = getattr(step, "red_team_swarm", None)
                    suites = list(getattr(cfg, "suites", []) or ["api_fuzz", "auth_bypass", "injection", "dependency_confusion"])
                    max_per_suite = max(0, int(getattr(cfg, "max_attempts_per_suite", 50) if cfg is not None else 50))

                    payload_env_var = str(getattr(cfg, "payload_env_var", "REDTEAM_PAYLOAD") if cfg is not None else "REDTEAM_PAYLOAD")
                    suite_env_var = str(getattr(cfg, "suite_env_var", "REDTEAM_SUITE") if cfg is not None else "REDTEAM_SUITE")
                    attempt_id_env_var = str(getattr(cfg, "attempt_id_env_var", "REDTEAM_ATTEMPT_ID") if cfg is not None else "REDTEAM_ATTEMPT_ID")

                    interesting_regex = str(getattr(cfg, "interesting_regex", r"EXPLOIT_SUCCESS") if cfg is not None else r"EXPLOIT_SUCCESS")
                    interesting_on_nonzero = bool(getattr(cfg, "interesting_on_nonzero", True) if cfg is not None else True)

                    minimize_enabled = bool(getattr(cfg, "minimize_enabled", True) if cfg is not None else True)
                    minimize_max_steps = max(0, int(getattr(cfg, "minimize_max_steps", 200) if cfg is not None else 200))
                    minimize_timeout = max(1, int(getattr(cfg, "minimize_timeout_seconds", 3) if cfg is not None else 3))

                    dep_fail_on_risky = bool(getattr(cfg, "dependency_confusion_fail_on_risky", True) if cfg is not None else True)

                    spec_obj = {
                        "oracle_type": "red_team_swarm",
                        "gate_name": name,
                        "suites": suites,
                        "cmd": list(cmd),
                        "max_attempts_per_suite": max_per_suite,
                        "payload_env_var": payload_env_var,
                        "suite_env_var": suite_env_var,
                        "attempt_id_env_var": attempt_id_env_var,
                        "interesting_regex": interesting_regex,
                        "interesting_on_nonzero": interesting_on_nonzero,
                        "minimize_enabled": minimize_enabled,
                        "minimize_max_steps": minimize_max_steps,
                        "minimize_timeout_seconds": minimize_timeout,
                        "dependency_confusion_fail_on_risky": dep_fail_on_risky,
                    }
                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(json.dumps(redact_json(spec_obj), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(spec_path))

                    attempts_path = oracle_dir / "attempts.jsonl"
                    minimized_path = oracle_dir / "minimized_payloads.json"
                    dep_report_path = oracle_dir / "dependency_confusion_report.json"
                    regression_dir = oracle_dir / "regression_tests"
                    regression_dir.mkdir(parents=True, exist_ok=True)
                    patch_path = oracle_dir / "regression_tests.patch"

                    attempt_lines: list[str] = []
                    attempts_total = 0
                    runnable_suites = 0
                    interesting_total = 0
                    skipped_suites: list[str] = []
                    suite_summaries: list[dict[str, object]] = []
                    minimized: list[dict[str, object]] = []
                    dep_risky_count = 0

                    for suite in suites:
                        s = str(suite or "").strip().lower()
                        if not s:
                            continue

                        if s == "dependency_confusion":
                            runnable_suites += 1
                            rep = scan_dependency_confusion(cwd)
                            dep_report_path.write_text(json.dumps(redact_json(rep), indent=2), encoding="utf-8")
                            oracle_artifacts.append(str(dep_report_path))
                            dep_risky_count = int(rep.get("risky_count") or 0)
                            suite_summaries.append({"suite": s, "kind": "scan", "risky_count": dep_risky_count})
                            continue

                        if not cmd:
                            skipped_suites.append(s)
                            suite_summaries.append({"suite": s, "kind": "cmd", "skipped": True, "reason": "cmd_missing"})
                            continue

                        # Validate the target command once per suite (and reuse for minimization).
                        if self.policy is not None:
                            self.policy.validate_command(list(cmd), kind="gate")

                        runnable_suites += 1
                        attempts = generate_payloads(s, limit=max_per_suite)
                        suite_attempts = 0
                        suite_interesting = 0
                        for a in attempts:
                            suite_attempts += 1
                            attempts_total += 1
                            it_env = dict(step_env)
                            it_env[payload_env_var] = str(a.payload)
                            it_env[suite_env_var] = str(a.suite)
                            it_env[attempt_id_env_var] = str(a.attempt_id)

                            proc = self._run_cmd(
                                cmd=list(cmd),
                                cwd=cwd,
                                env=it_env,
                                timeout_seconds=timeout_seconds,
                                sandbox=sandbox,
                            )
                            interesting, reason = is_interesting_output(
                                return_code=int(proc.returncode),
                                stdout=proc.stdout or "",
                                stderr=proc.stderr or "",
                                interesting_regex=interesting_regex,
                                interesting_on_nonzero=interesting_on_nonzero,
                            )
                            if interesting:
                                suite_interesting += 1
                                interesting_total += 1

                            attempt_lines.append(
                                json.dumps(
                                    redact_json(
                                        {
                                            "suite": s,
                                            "attempt_id": a.attempt_id,
                                            "payload": a.payload,
                                            "cmd": list(cmd),
                                            "return_code": int(proc.returncode),
                                            "stdout": _clip(proc.stdout),
                                            "stderr": _clip(proc.stderr),
                                            "interesting": bool(interesting),
                                            "interesting_reason": reason,
                                        }
                                    )
                                )
                            )

                            if interesting and minimize_enabled and a.payload and minimize_max_steps > 0:
                                def _is_interesting(p: str) -> bool:
                                    e2 = dict(step_env)
                                    e2[payload_env_var] = str(p)
                                    e2[suite_env_var] = str(a.suite)
                                    e2[attempt_id_env_var] = "minimize"
                                    if self.policy is not None:
                                        self.policy.validate_command(list(cmd), kind="gate")
                                    pr = self._run_cmd(
                                        cmd=list(cmd),
                                        cwd=cwd,
                                        env=e2,
                                        timeout_seconds=minimize_timeout,
                                        sandbox=sandbox,
                                    )
                                    ok, _why = is_interesting_output(
                                        return_code=int(pr.returncode),
                                        stdout=pr.stdout or "",
                                        stderr=pr.stderr or "",
                                        interesting_regex=interesting_regex,
                                        interesting_on_nonzero=interesting_on_nonzero,
                                    )
                                    return bool(ok)

                                mp = minimize_payload(a.payload, is_interesting=_is_interesting, max_steps=minimize_max_steps)
                                minimized.append(
                                    {
                                        "suite": s,
                                        "attempt_id": a.attempt_id,
                                        "payload": a.payload,
                                        "minimized_payload": mp,
                                    }
                                )

                        suite_summaries.append(
                            {
                                "suite": s,
                                "kind": "cmd",
                                "attempts": suite_attempts,
                                "interesting": suite_interesting,
                            }
                        )

                    attempts_path.write_text("\n".join(attempt_lines).rstrip() + ("\n" if attempt_lines else ""), encoding="utf-8")
                    oracle_artifacts.append(str(attempts_path))
                    minimized_path.write_text(json.dumps(redact_json({"minimized": minimized}), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(minimized_path))

                    # Generate regression test(s) + patch (best-effort) for minimized payloads.
                    patch_chunks: list[str] = []
                    generated_tests: list[str] = []
                    for i, m in enumerate(minimized[:5], start=1):
                        rel = f"tests/test_red_team_regression_{self._safe_key(name)}_{i}.py"
                        test_txt = build_pytest_regression_test(
                            cmd=list(cmd),
                            payload_env_var=payload_env_var,
                            suite_env_var=suite_env_var,
                            attempt_id_env_var=attempt_id_env_var,
                            suite=str(m.get("suite") or "injection"),
                            minimized_payload=str(m.get("minimized_payload") or ""),
                            interesting_regex=interesting_regex,
                        )
                        tpath = regression_dir / Path(rel).name
                        tpath.write_text(test_txt, encoding="utf-8")
                        generated_tests.append(str(tpath))
                        patch_chunks.append(build_new_file_unified_diff(rel, test_txt))
                    if patch_chunks:
                        patch_path.write_text("\n".join(patch_chunks).rstrip() + "\n", encoding="utf-8")
                        oracle_artifacts.append(str(patch_path))
                        index_path = oracle_dir / "generated_tests.json"
                        index_path.write_text(json.dumps({"files": generated_tests}, indent=2), encoding="utf-8")
                        oracle_artifacts.append(str(index_path))

                    duration_ms = int((time.time() - start) * 1000)
                    if runnable_suites == 0:
                        status = "SKIP"
                        rc = 127
                        summary = "SKIPPED: no runnable suites (missing cmd and no scan suites)"
                    else:
                        fail_dep = dep_fail_on_risky and dep_risky_count > 0
                        status = "FAIL" if (interesting_total > 0 or fail_dep) else "PASS"
                        rc = 1 if status == "FAIL" else 0
                        summary = f"red_team_swarm suites={len(suites)} attempts={attempts_total} interesting={interesting_total} dep_risky={dep_risky_count}"

                    run_obj = {
                        "oracle_type": "red_team_swarm",
                        "gate_name": name,
                        "status": status,
                        "duration_ms": duration_ms,
                        "cmd": list(cmd),
                        "attempts_total": attempts_total,
                        "interesting_total": interesting_total,
                        "dependency_confusion_risky_count": dep_risky_count,
                        "skipped_suites": skipped_suites,
                        "suite_summaries": suite_summaries,
                        "artifacts": {
                            "attempts_jsonl": str(attempts_path),
                            "minimized_payloads_json": str(minimized_path),
                            "dependency_confusion_report": str(dep_report_path) if dep_report_path.exists() else None,
                            "regression_tests_patch": str(patch_path) if patch_path.exists() else None,
                        },
                        "summary": summary,
                    }
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    oracle_artifacts.append(str(run_path))

                    log_path.write_text(redact_text(summary + "\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status=status, return_code=rc, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = summary
                        if hard:
                            break
                    continue
                except PolicyError as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"POLICY_REJECTED: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=126, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"Policy rejected red_team_swarm {name}: {e}"
                    if hard:
                        break
                    continue
                except subprocess.TimeoutExpired:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"TIMEOUT after {timeout_seconds}s\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=124, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"{name} timed out after {timeout_seconds}s"
                    if hard:
                        break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"RED_TEAM_SWARM_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"red_team_swarm failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: progressive exposure / canary checks (CanaryGate v1).
            if kind == "gate" and step_type == "canary":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "canary" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "canary", None)
                    if cfg is None:
                        raise ValueError("canary config missing")
                    produce_cmd = list(getattr(cfg, "produce_cmd", []) or [])
                    snapshot_rel = str(getattr(cfg, "snapshot_path", "slo_snapshot.json") or "slo_snapshot.json")
                    thresholds = list(getattr(cfg, "thresholds", []) or [])
                    allow_missing = bool(getattr(cfg, "allow_missing_metrics", False))

                    spec_obj = {
                        "oracle_type": "canary",
                        "gate_name": name,
                        "produce_cmd": list(produce_cmd),
                        "snapshot_path": snapshot_rel,
                        "allow_missing_metrics": allow_missing,
                        "thresholds": [
                            {"metric": str(getattr(t, "metric", "")), "op": str(getattr(t, "op", "<=")), "value": float(getattr(t, "value", 0.0))}
                            for t in thresholds
                        ],
                    }
                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(json.dumps(redact_json(spec_obj), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(spec_path))

                    if produce_cmd:
                        if self.policy is not None:
                            self.policy.validate_command(produce_cmd, kind="gate")
                        proc = self._run_cmd(cmd=produce_cmd, cwd=cwd, env=step_env, timeout_seconds=timeout_seconds, sandbox=sandbox)
                        # Persist producer command output for provenance.
                        prod_path = oracle_dir / "producer_run.json"
                        prod_path.write_text(
                            json.dumps(
                                redact_json(
                                    {
                                        "cmd": list(produce_cmd),
                                        "return_code": int(proc.returncode),
                                        "stdout": proc.stdout,
                                        "stderr": proc.stderr,
                                    }
                                ),
                                indent=2,
                            ),
                            encoding="utf-8",
                        )
                        oracle_artifacts.append(str(prod_path))
                        if proc.returncode != 0:
                            raise ValueError(f"produce_cmd failed rc={proc.returncode}")

                    snap_path = (cwd / snapshot_rel).resolve()
                    if not snap_path.exists() or not snap_path.is_file():
                        raise ValueError(f"snapshot not found: {snapshot_rel}")
                    raw_txt = snap_path.read_text(encoding="utf-8", errors="replace")
                    snap_obj = json.loads(raw_txt)
                    # Support either {"metrics": {...}} or a flat mapping at the root.
                    metrics_obj = snap_obj.get("metrics") if isinstance(snap_obj, dict) else None
                    if not isinstance(metrics_obj, dict):
                        metrics_obj = snap_obj if isinstance(snap_obj, dict) else {}
                    metrics: dict[str, float] = {}
                    for k, v in (metrics_obj or {}).items():
                        if not isinstance(k, str) or not k:
                            continue
                        try:
                            metrics[k] = float(v)  # type: ignore[arg-type]
                        except Exception:
                            continue

                    # Copy snapshot for auditing.
                    snap_copy = oracle_dir / "slo_snapshot.json"
                    try:
                        snap_copy.write_text(raw_txt, encoding="utf-8")
                        oracle_artifacts.append(str(snap_copy))
                    except Exception:
                        pass

                    def _cmp(op: str, actual: float, target: float) -> bool:
                        if op == "<":
                            return actual < target
                        if op == "<=":
                            return actual <= target
                        if op == ">":
                            return actual > target
                        if op == ">=":
                            return actual >= target
                        if op == "==":
                            return actual == target
                        return False

                    checks: list[dict[str, object]] = []
                    ok = True
                    missing: list[str] = []
                    for t in thresholds:
                        m = str(getattr(t, "metric", "") or "")
                        op = str(getattr(t, "op", "<=") or "<=")
                        val = float(getattr(t, "value", 0.0) or 0.0)
                        if m not in metrics:
                            missing.append(m)
                            if not allow_missing:
                                ok = False
                            checks.append({"metric": m, "op": op, "target": val, "actual": None, "ok": False, "missing": True})
                            continue
                        act = float(metrics[m])
                        passed = bool(_cmp(op, act, val))
                        if not passed:
                            ok = False
                        checks.append({"metric": m, "op": op, "target": val, "actual": act, "ok": passed, "missing": False})

                    duration_ms = int((time.time() - start) * 1000)
                    status = "PASS" if ok else "FAIL"
                    msg = f"canary status={status} checks={len(checks)} missing={len(missing)}"
                    run_obj = {
                        "oracle_type": "canary",
                        "gate_name": name,
                        "status": status,
                        "duration_ms": duration_ms,
                        "summary": msg,
                        "snapshot_path": snapshot_rel,
                        "metrics": metrics,
                        "checks": checks,
                    }
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    oracle_artifacts.append(str(run_path))

                    log_path.write_text(redact_text(msg + "\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status=status, return_code=0 if ok else 1, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = msg
                        if hard:
                            break
                    continue
                except PolicyError as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"POLICY_REJECTED: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=126, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"Policy rejected canary {name}: {e}"
                    if hard:
                        break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"CANARY_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"canary failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: rollback evidence (proof artifact validation).
            if kind == "gate" and step_type == "rollback_evidence":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "rollback_evidence" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "rollback_evidence", None)
                    if cfg is None:
                        raise ValueError("rollback_evidence config missing")
                    produce_cmd = list(getattr(cfg, "produce_cmd", []) or [])
                    proof_rel = str(getattr(cfg, "proof_path", "rollback_proof.json") or "rollback_proof.json")

                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(
                        json.dumps(
                            redact_json({"oracle_type": "rollback_evidence", "gate_name": name, "produce_cmd": produce_cmd, "proof_path": proof_rel}),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    oracle_artifacts.append(str(spec_path))

                    if produce_cmd:
                        if self.policy is not None:
                            self.policy.validate_command(produce_cmd, kind="gate")
                        proc = self._run_cmd(cmd=produce_cmd, cwd=cwd, env=step_env, timeout_seconds=timeout_seconds, sandbox=sandbox)
                        prod_path = oracle_dir / "producer_run.json"
                        prod_path.write_text(
                            json.dumps(
                                redact_json({"cmd": produce_cmd, "return_code": int(proc.returncode), "stdout": proc.stdout, "stderr": proc.stderr}),
                                indent=2,
                            ),
                            encoding="utf-8",
                        )
                        oracle_artifacts.append(str(prod_path))
                        if proc.returncode != 0:
                            raise ValueError(f"produce_cmd failed rc={proc.returncode}")

                    proof_path = (cwd / proof_rel).resolve()
                    if not proof_path.exists() or not proof_path.is_file():
                        raise ValueError(f"proof not found: {proof_rel}")
                    proof_txt = proof_path.read_text(encoding="utf-8", errors="replace")
                    proof_obj = json.loads(proof_txt)
                    if not isinstance(proof_obj, dict):
                        raise ValueError("rollback proof must be a JSON object")
                    # Minimal required schema.
                    for req in ["from", "to", "duration_seconds"]:
                        if req not in proof_obj:
                            raise ValueError(f"missing field: {req}")
                    ok = True
                    try:
                        float(proof_obj.get("duration_seconds"))
                    except Exception:
                        ok = False
                    if proof_obj.get("ok") is False or proof_obj.get("success") is False:
                        ok = False

                    # Copy proof into artifacts.
                    copied = oracle_dir / "rollback_proof.json"
                    copied.write_text(proof_txt, encoding="utf-8")
                    oracle_artifacts.append(str(copied))

                    duration_ms = int((time.time() - start) * 1000)
                    status = "PASS" if ok else "FAIL"
                    msg = f"rollback_evidence status={status}"
                    run_obj = {"oracle_type": "rollback_evidence", "gate_name": name, "status": status, "duration_ms": duration_ms, "summary": msg}
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    oracle_artifacts.append(str(run_path))

                    log_path.write_text(redact_text(msg + "\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status=status, return_code=0 if ok else 1, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = msg
                        if hard:
                            break
                    continue
                except PolicyError as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"POLICY_REJECTED: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=126, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"Policy rejected rollback_evidence {name}: {e}"
                    if hard:
                        break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"ROLLBACK_EVIDENCE_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"rollback_evidence failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: contract tests (producer/consumer contract verification via report).
            if kind == "gate" and step_type == "contract_tests":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "contract_tests" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "contract_tests", None)
                    if cfg is None:
                        raise ValueError("contract_tests config missing")
                    produce_cmd = list(getattr(cfg, "produce_cmd", []) or [])
                    report_rel = str(getattr(cfg, "report_path", "contract_report.json") or "contract_report.json")
                    artifact_paths = list(getattr(cfg, "artifact_paths", []) or [])
                    require_pass = bool(getattr(cfg, "require_pass", True))

                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(
                        json.dumps(
                            redact_json(
                                {
                                    "oracle_type": "contract_tests",
                                    "gate_name": name,
                                    "produce_cmd": produce_cmd,
                                    "report_path": report_rel,
                                    "artifact_paths": artifact_paths,
                                    "require_pass": require_pass,
                                }
                            ),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    oracle_artifacts.append(str(spec_path))

                    if produce_cmd:
                        if self.policy is not None:
                            self.policy.validate_command(produce_cmd, kind="gate")
                        proc = self._run_cmd(cmd=produce_cmd, cwd=cwd, env=step_env, timeout_seconds=timeout_seconds, sandbox=sandbox)
                        prod_path = oracle_dir / "producer_run.json"
                        prod_path.write_text(
                            json.dumps(
                                redact_json({"cmd": produce_cmd, "return_code": int(proc.returncode), "stdout": proc.stdout, "stderr": proc.stderr}),
                                indent=2,
                            ),
                            encoding="utf-8",
                        )
                        oracle_artifacts.append(str(prod_path))
                        if proc.returncode != 0:
                            raise ValueError(f"produce_cmd failed rc={proc.returncode}")

                    report_path = (cwd / report_rel).resolve()
                    if not report_path.exists() or not report_path.is_file():
                        raise ValueError(f"report not found: {report_rel}")
                    report_txt = report_path.read_text(encoding="utf-8", errors="replace")
                    report_obj = json.loads(report_txt)
                    if not isinstance(report_obj, dict):
                        raise ValueError("contract report must be a JSON object")

                    ok = True
                    # Heuristic pass flag.
                    status_field = str(report_obj.get("status") or "").upper()
                    if isinstance(report_obj.get("ok"), bool):
                        ok = bool(report_obj.get("ok"))
                    elif status_field in {"PASS", "OK", "SUCCESS"}:
                        ok = True
                    elif status_field in {"FAIL", "FAILED", "ERROR"}:
                        ok = False
                    if require_pass and not ok:
                        ok = False

                    # Copy report + optional artifacts.
                    copied_report = oracle_dir / "contract_report.json"
                    copied_report.write_text(report_txt, encoding="utf-8")
                    oracle_artifacts.append(str(copied_report))
                    copied_extra: list[str] = []
                    for rel in artifact_paths:
                        rr = (rel or "").strip()
                        if not rr:
                            continue
                        ap = (cwd / rr).resolve()
                        if not ap.exists() or not ap.is_file():
                            continue
                        dst = oracle_dir / self._safe_key(Path(rr).name)
                        try:
                            dst.write_text(ap.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                            copied_extra.append(str(dst))
                        except Exception:
                            continue

                    duration_ms = int((time.time() - start) * 1000)
                    status = "PASS" if ok else "FAIL"
                    msg = f"contract_tests status={status}"
                    run_obj = {
                        "oracle_type": "contract_tests",
                        "gate_name": name,
                        "status": status,
                        "duration_ms": duration_ms,
                        "summary": msg,
                        "copied_artifacts": copied_extra,
                    }
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    oracle_artifacts.append(str(run_path))

                    log_path.write_text(redact_text(msg + "\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status=status, return_code=0 if ok else 1, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = msg
                        if hard:
                            break
                    continue
                except PolicyError as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"POLICY_REJECTED: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=126, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"Policy rejected contract_tests {name}: {e}"
                    if hard:
                        break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"CONTRACT_TESTS_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"contract_tests failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: chaos / fault injection (bounded).
            if kind == "gate" and step_type == "chaos":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "chaos" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "chaos", None)
                    if cfg is None:
                        raise ValueError("chaos config missing")
                    faults = list(getattr(cfg, "faults", []) or [])
                    fault_env = str(getattr(cfg, "fault_env_var", "CHAOS_FAULT") or "CHAOS_FAULT")
                    seed_env = str(getattr(cfg, "seed_env_var", "CHAOS_SEED") or "CHAOS_SEED")
                    attempts_per = int(getattr(cfg, "attempts_per_fault", 1) or 1)
                    allow_nonzero = bool(getattr(cfg, "allow_nonzero_exit", False))

                    chaos_cmd = list(cmd)
                    if not chaos_cmd:
                        raise ValueError("chaos gate requires cmd (command to run under faults)")
                    if not faults:
                        raise ValueError("chaos gate requires at least one fault in chaos.faults")

                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(
                        json.dumps(
                            redact_json(
                                {
                                    "oracle_type": "chaos",
                                    "gate_name": name,
                                    "cmd": chaos_cmd,
                                    "faults": list(faults),
                                    "fault_env_var": fault_env,
                                    "seed_env_var": seed_env,
                                    "attempts_per_fault": attempts_per,
                                    "allow_nonzero_exit": allow_nonzero,
                                }
                            ),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    oracle_artifacts.append(str(spec_path))

                    if self.policy is not None:
                        self.policy.validate_command(chaos_cmd, kind="gate")

                    runs: list[dict[str, object]] = []
                    failed_runs = 0
                    for f in faults:
                        for i in range(max(1, attempts_per)):
                            env2 = dict(step_env)
                            env2[fault_env] = str(f)
                            env2[seed_env] = str(int(time.time() * 1000) + i)
                            proc = self._run_cmd(cmd=chaos_cmd, cwd=cwd, env=env2, timeout_seconds=timeout_seconds, sandbox=sandbox)
                            ok = True
                            if not allow_nonzero and int(proc.returncode) != 0:
                                ok = False
                            if not ok:
                                failed_runs += 1
                            runs.append(
                                {
                                    "fault": str(f),
                                    "attempt": int(i),
                                    "ok": bool(ok),
                                    "return_code": int(proc.returncode),
                                    "stdout": proc.stdout,
                                    "stderr": proc.stderr,
                                }
                            )

                    duration_ms = int((time.time() - start) * 1000)
                    status = "PASS" if failed_runs == 0 else "FAIL"
                    rc = 0 if status == "PASS" else 1
                    msg = f"chaos faults={len(faults)} runs={len(runs)} failed_runs={failed_runs}"

                    run_obj = {
                        "oracle_type": "chaos",
                        "gate_name": name,
                        "status": status,
                        "duration_ms": duration_ms,
                        "summary": msg,
                        "runs": runs[:200],  # bound output
                        "failed_runs": int(failed_runs),
                    }
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    oracle_artifacts.append(str(run_path))

                    log_path.write_text(redact_text(msg + "\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status=status, return_code=rc, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = msg
                        if hard:
                            break
                    continue
                except PolicyError as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"POLICY_REJECTED: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=126, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"Policy rejected chaos {name}: {e}"
                    if hard:
                        break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"CHAOS_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"chaos failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: regulatory evidence
            if kind == "gate" and step_type == "regulatory_evidence":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "regulatory_evidence" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "regulatory_evidence", None)
                    framework = str(getattr(cfg, "framework", "CUSTOM") if cfg is not None else "CUSTOM")
                    controls = list(getattr(cfg, "controls", []) or [])
                    template_name = str(getattr(cfg, "template_name", "") if cfg is not None else "").strip()
                    require_nonempty = bool(getattr(cfg, "require_nonempty", True) if cfg is not None else True)
                    max_bytes = int(getattr(cfg, "max_evidence_file_bytes", 250_000) if cfg is not None else 250_000)

                    if not controls and template_name:
                        tmpl = load_regulatory_template(template_name)
                        controls = list(tmpl.get("controls") or [])
                        if framework == "CUSTOM":
                            framework = str(tmpl.get("framework") or framework)

                    spec_obj = {
                        "oracle_type": "regulatory_evidence",
                        "gate_name": name,
                        "framework": framework,
                        "template_name": template_name or None,
                        "require_nonempty": require_nonempty,
                        "max_evidence_file_bytes": max_bytes,
                        "controls": [
                            {
                                "control_id": str(getattr(c, "control_id", "")),
                                "description": str(getattr(c, "description", "")),
                                "required_paths": list(getattr(c, "required_paths", []) or []),
                                "optional": bool(getattr(c, "optional", False)),
                            }
                            for c in controls
                        ],
                    }
                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(json.dumps(redact_json(spec_obj), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(spec_path))

                    def _safe_rel_glob(pat: str) -> str | None:
                        s = (pat or "").strip()
                        if not s:
                            return None
                        # Reject absolute/traversal-ish patterns.
                        if s.startswith(("/", "\\")):
                            return None
                        parts = [x for x in s.split("/") if x]
                        if any(x == ".." for x in parts):
                            return None
                        return s

                    if require_nonempty and not controls:
                        duration_ms = int((time.time() - start) * 1000)
                        msg = "REGULATORY_EVIDENCE_FAIL: controls list is empty\n"
                        run_obj = {
                            "oracle_type": "regulatory_evidence",
                            "gate_name": name,
                            "framework": framework,
                            "status": "FAIL",
                            "duration_ms": duration_ms,
                            "controls_total": 0,
                            "controls_failed": 0,
                            "missing": ["controls_empty"],
                        }
                        run_path = oracle_dir / "oracle_run.json"
                        run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                        run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                        try:
                            run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                            oracle_artifacts.append(str(run_path2))
                        except Exception:
                            pass
                        oracle_artifacts.append(str(run_path))
                        log_path.write_text(redact_text(msg), encoding="utf-8")
                        results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                        log_refs.append(str(log_path))
                        failed.append(name)
                        if primary_error is None:
                            primary_error = "regulatory evidence controls list is empty"
                        if hard:
                            break
                        continue

                    evidence_dir = oracle_dir / "evidence"
                    evidence_dir.mkdir(parents=True, exist_ok=True)

                    report: dict[str, object] = {
                        "framework": framework,
                        "controls": [],
                        "missing_controls": [],
                        "missing_patterns": [],
                        "copied_files": [],
                        "skipped_files": [],
                    }

                    missing_controls: list[str] = []
                    missing_patterns: list[dict[str, str]] = []
                    copied_files: list[str] = []
                    skipped_files: list[dict[str, str]] = []

                    for c in controls:
                        cid = str(getattr(c, "control_id", "")).strip() or "UNKNOWN"
                        req = [p for p in (getattr(c, "required_paths", []) or []) if isinstance(p, str)]
                        opt = bool(getattr(c, "optional", False))

                        found_any = False
                        found_files: list[str] = []
                        for pat0 in req:
                            pat = _safe_rel_glob(pat0)
                            if pat is None:
                                missing_patterns.append({"control_id": cid, "pattern": str(pat0), "reason": "invalid_pattern"})
                                continue
                            # Use glob for simple recursive matching; keep deterministic order.
                            hits = sorted(glob.glob(str((cwd / pat).as_posix()), recursive=True))
                            hits = [h for h in hits if Path(h).exists() and Path(h).is_file()]
                            if not hits:
                                missing_patterns.append({"control_id": cid, "pattern": pat, "reason": "no_match"})
                                continue
                            found_any = True
                            for h in hits:
                                try:
                                    hp = Path(h)
                                    # Ensure file is within cwd.
                                    try:
                                        rel = hp.resolve().relative_to(cwd.resolve())
                                    except Exception:
                                        skipped_files.append({"path": str(hp), "reason": "outside_repo"})
                                        continue
                                    if int(hp.stat().st_size) > max_bytes:
                                        skipped_files.append({"path": str(rel), "reason": "too_large"})
                                        continue
                                    dst = (evidence_dir / rel).resolve()
                                    dst.parent.mkdir(parents=True, exist_ok=True)
                                    dst.write_text(hp.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                                    copied_files.append(str(dst))
                                    found_files.append(str(rel))
                                except Exception:
                                    skipped_files.append({"path": str(h), "reason": "copy_failed"})
                                    continue

                        if req and not found_any and not opt:
                            missing_controls.append(cid)

                        report["controls"].append(
                            {
                                "control_id": cid,
                                "optional": opt,
                                "required_paths": req,
                                "found_files": found_files,
                            }
                        )

                    report["missing_controls"] = missing_controls
                    report["missing_patterns"] = missing_patterns
                    report["copied_files"] = copied_files
                    report["skipped_files"] = skipped_files

                    report_path = oracle_dir / "evidence_report.json"
                    report_path.write_text(json.dumps(redact_json(report), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(report_path))

                    duration_ms = int((time.time() - start) * 1000)
                    status = "PASS" if not missing_controls else "FAIL"
                    rc = 0 if status == "PASS" else 1
                    run_obj = {
                        "oracle_type": "regulatory_evidence",
                        "gate_name": name,
                        "framework": framework,
                        "status": status,
                        "duration_ms": duration_ms,
                        "controls_total": len(controls),
                        "controls_failed": len(missing_controls),
                        "missing_controls": missing_controls,
                        "missing_patterns_count": len(missing_patterns),
                    }
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    oracle_artifacts.append(str(run_path))

                    summary = f"REGULATORY_EVIDENCE_{status}: framework={framework} missing_controls={missing_controls}\n"
                    log_path.write_text(redact_text(summary), encoding="utf-8")
                    results.append(GateResult(name=name, status=status, return_code=rc, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = f"regulatory evidence missing controls: {', '.join(missing_controls) if missing_controls else '(unknown)'}"
                        if hard:
                            break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"REGULATORY_EVIDENCE_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"regulatory evidence failed: {e}"
                    if hard:
                        break
                    continue

            # Special gate type: ADR compliance
            if kind == "gate" and step_type == "adr_compliance":
                start = time.time()
                oracle_dir = (self.artifacts_dir / task_id / "oracle" / "adr_compliance" / name).resolve()
                oracle_dir.mkdir(parents=True, exist_ok=True)
                try:
                    cfg = getattr(step, "adr_compliance", None)
                    doc_globs = list(getattr(cfg, "doc_globs", []) if cfg is not None else [])
                    enforce_on = str(getattr(cfg, "enforce_on", "diff") if cfg is not None else "diff").strip().lower()
                    require_nonempty = bool(getattr(cfg, "require_nonempty", False) if cfg is not None else False)
                    max_files = int(getattr(cfg, "max_files", 50) if cfg is not None else 50)
                    max_file_bytes = int(getattr(cfg, "max_file_bytes", 200_000) if cfg is not None else 200_000)
                    max_hits = int(getattr(cfg, "max_hits", 50) if cfg is not None else 50)

                    override_terms = [str(x).strip().lower() for x in (getattr(cfg, "forbidden_terms", []) or [])]
                    override_terms = [t for t in override_terms if t]

                    idx = build_adr_index(repo_root=cwd, doc_globs=doc_globs, max_files=max_files)
                    inferred_terms = [str(x).strip().lower() for x in (idx.get("inferred_forbidden_terms") or [])]
                    forbidden_terms = override_terms or inferred_terms

                    spec_obj = {
                        "oracle_type": "adr_compliance",
                        "gate_name": name,
                        "doc_globs": doc_globs,
                        "enforce_on": enforce_on,
                        "require_nonempty": require_nonempty,
                        "max_files": max_files,
                        "max_file_bytes": max_file_bytes,
                        "max_hits": max_hits,
                        "forbidden_terms": forbidden_terms,
                        "forbidden_terms_source": ("override" if override_terms else "inferred"),
                    }
                    spec_path = oracle_dir / "oracle_spec.json"
                    spec_path.write_text(json.dumps(redact_json(spec_obj), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(spec_path))

                    index_path = oracle_dir / "adr_index.json"
                    index_path.write_text(json.dumps(redact_json(idx), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(index_path))

                    if require_nonempty and not forbidden_terms:
                        duration_ms = int((time.time() - start) * 1000)
                        run_obj = {
                            "oracle_type": "adr_compliance",
                            "gate_name": name,
                            "status": "FAIL",
                            "duration_ms": duration_ms,
                            "reason": "no_constraints",
                        }
                        run_path = oracle_dir / "oracle_run.json"
                        run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                        run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                        try:
                            run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                            oracle_artifacts.append(str(run_path2))
                        except Exception:
                            pass
                        oracle_artifacts.append(str(run_path))
                        log_path.write_text(redact_text("ADR_COMPLIANCE_FAIL: no constraints (no forbidden terms)\n"), encoding="utf-8")
                        results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                        log_refs.append(str(log_path))
                        failed.append(name)
                        if primary_error is None:
                            primary_error = "ADR compliance has no constraints to enforce"
                        if hard:
                            break
                        continue

                    def _git(args: list[str]) -> tuple[int, str]:
                        try:
                            p = subprocess.run(
                                ["git", *args],
                                cwd=str(cwd),
                                capture_output=True,
                                text=True,
                                timeout=min(8, timeout_seconds),
                            )
                            return int(p.returncode), p.stdout
                        except Exception:
                            return 2, ""

                    changed_files: list[str] = []
                    if enforce_on == "diff":
                        rc0, out0 = _git(["diff", "--name-only"])
                        if rc0 == 0:
                            changed_files = [ln.strip() for ln in out0.splitlines() if ln.strip()]

                    candidates: list[Path] = []
                    if enforce_on == "diff" and not changed_files:
                        # Nothing changed => no opportunity to violate ADR decisions.
                        candidates = []
                    elif enforce_on == "repo":
                        for p in sorted(cwd.rglob("*")):
                            if not p.is_file():
                                continue
                            rel = str(p.relative_to(cwd)).replace("\\", "/")
                            if rel.startswith(".code_assist/"):
                                continue
                            if rel.startswith(".git/"):
                                continue
                            # Don't scan the ADR/RFC docs that define the constraints (they contain the terms by design).
                            if rel in set([str(x) for x in (idx.get("files") or [])]):
                                continue
                            candidates.append(p)
                            if len(candidates) >= max(1, max_files):
                                break
                    else:
                        for rel in changed_files[: max(1, max_files)]:
                            p = (cwd / rel).resolve()
                            if p.exists() and p.is_file():
                                candidates.append(p)

                    hits: list[dict[str, Any]] = []
                    for p in candidates:
                        try:
                            if int(p.stat().st_size) > max_file_bytes:
                                continue
                            rel = str(p.relative_to(cwd)).replace("\\", "/")
                            txt = p.read_text(encoding="utf-8", errors="replace")
                            low = txt.lower()
                            for term in forbidden_terms:
                                if term and term in low:
                                    for ln_no, ln in enumerate(txt.splitlines(), start=1):
                                        if term in ln.lower():
                                            hits.append({"term": term, "path": rel, "line": ln_no, "text": ln[:500]})
                                            if len(hits) >= max_hits:
                                                break
                                if len(hits) >= max_hits:
                                    break
                            if len(hits) >= max_hits:
                                break
                        except Exception:
                            continue

                    report = {
                        "status": ("FAIL" if hits else "PASS"),
                        "forbidden_terms": forbidden_terms,
                        "enforce_on": enforce_on,
                        "files_scanned": [str(p.relative_to(cwd)).replace("\\", "/") for p in candidates],
                        "hits": hits,
                    }
                    report_path = oracle_dir / "adr_compliance_report.json"
                    report_path.write_text(json.dumps(redact_json(report), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(report_path))

                    duration_ms = int((time.time() - start) * 1000)
                    status = "PASS" if not hits else "FAIL"
                    rc = 0 if status == "PASS" else 1
                    run_obj = {"oracle_type": "adr_compliance", "gate_name": name, "status": status, "duration_ms": duration_ms, "hits": len(hits)}
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    oracle_artifacts.append(str(run_path))

                    log_path.write_text(redact_text(f"ADR_COMPLIANCE_{status}: hits={len(hits)} forbidden_terms={forbidden_terms}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status=status, return_code=rc, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    if status == "FAIL":
                        failed.append(name)
                        if primary_error is None:
                            primary_error = "ADR compliance violation: forbidden terms detected"
                        if hard:
                            break
                    continue
                except Exception as e:
                    duration_ms = int((time.time() - start) * 1000)
                    log_path.write_text(redact_text(f"ADR_COMPLIANCE_FAIL: {e}\n"), encoding="utf-8")
                    results.append(GateResult(name=name, status="FAIL", return_code=2, duration_ms=duration_ms, log_path=str(log_path)))
                    log_refs.append(str(log_path))
                    failed.append(name)
                    if primary_error is None:
                        primary_error = f"adr_compliance failed: {e}"
                    if hard:
                        break
                    continue

            # Soak/DAST are wrappers that primarily set a marker env var (cmd execution handled below).
            if kind == "gate" and step_type == "soak":
                cfg = getattr(step, "soak", None)
                k = str(getattr(cfg, "enabled_env_var", "SOAK") if cfg is not None else "SOAK")
                v = str(getattr(cfg, "enabled_env_value", "1") if cfg is not None else "1")
                step_env = dict(step_env)
                step_env[k] = v
            if kind == "gate" and step_type == "dast":
                cfg = getattr(step, "dast", None)
                k = str(getattr(cfg, "enabled_env_var", "DAST") if cfg is not None else "DAST")
                v = str(getattr(cfg, "enabled_env_value", "1") if cfg is not None else "1")
                step_env = dict(step_env)
                step_env[k] = v

            try:
                if self.policy is not None:
                    self.policy.validate_command(cmd, kind=kind)
            except PolicyError as e:
                log_path.write_text(
                    redact_text(f"$ {' '.join(cmd)}\n\nPOLICY_REJECTED: {e}\n"),
                    encoding="utf-8",
                )
                results.append(
                    GateResult(
                        name=name,
                        status="FAIL",
                        return_code=126,
                        duration_ms=0,
                        log_path=str(log_path),
                    )
                )
                log_refs.append(str(log_path))
                failed.append(name)
                if primary_error is None:
                    primary_error = f"Policy rejected {kind} {name}: {e}"
                if hard:
                    break
                continue

            exe = cmd[0] if cmd else ""
            if shutil.which(exe) is None:
                if skip_if_missing:
                    log_path.write_text(
                        redact_text(f"$ {' '.join(cmd)}\n\nSKIPPED: missing executable {exe!r}\n"),
                        encoding="utf-8",
                    )
                    results.append(
                        GateResult(
                            name=name,
                            status="SKIP",
                            return_code=127,
                            duration_ms=0,
                            log_path=str(log_path),
                        )
                    )
                    log_refs.append(str(log_path))
                    continue
                log_path.write_text(
                    redact_text(f"$ {' '.join(cmd)}\n\nFAIL: missing executable {exe!r}\n"),
                    encoding="utf-8",
                )
                results.append(
                    GateResult(
                        name=name,
                        status="FAIL",
                        return_code=127,
                        duration_ms=0,
                        log_path=str(log_path),
                    )
                )
                log_refs.append(str(log_path))
                failed.append(name)
                if primary_error is None:
                    primary_error = f"missing executable {exe!r}"
                if hard:
                    break
                continue

            # Optional: conditionally run cmd gates only when matching files changed in this worktree.
            # This avoids blocking docs-only tasks on repo-wide linters (e.g. ruff) when there is
            # pre-existing lint debt in unrelated files.
            only_globs = list(getattr(step, "only_if_changed_globs", []) or [])
            skip_if_no_match = bool(getattr(step, "skip_if_no_changed_match", False))
            matched_changed: list[str] = []
            if only_globs and skip_if_no_match:
                changed: list[str] = []
                try:
                    p1 = subprocess.run(["git", "diff", "--name-only"], cwd=str(cwd), capture_output=True, text=True)
                    p2 = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=str(cwd), capture_output=True, text=True)
                    for ln in (p1.stdout or "").splitlines() + (p2.stdout or "").splitlines():
                        s = (ln or "").strip()
                        if s:
                            changed.append(s.replace("\\", "/"))
                    # Include untracked files (new files) so gates can run when new matching files are introduced.
                    # `git diff --name-only` does not include untracked paths.
                    p3 = subprocess.run(["git", "ls-files", "--others", "--exclude-standard"], cwd=str(cwd), capture_output=True, text=True)
                    for ln in (p3.stdout or "").splitlines():
                        s = (ln or "").strip()
                        if s:
                            changed.append(s.replace("\\", "/"))
                except Exception:
                    changed = []

                for rel in changed:
                    try:
                        if any(Path(rel).match(g) for g in only_globs):
                            matched_changed.append(rel)
                    except Exception:
                        continue

                if not matched_changed:
                    log_path.write_text(
                        redact_text(
                            f"$ {' '.join(cmd)}\n\nSKIPPED: no changed files matched only_if_changed_globs={only_globs} (changed={len(changed)})\n"
                        ),
                        encoding="utf-8",
                    )
                    results.append(
                        GateResult(
                            name=name,
                            status="SKIP",
                            return_code=127,
                            duration_ms=0,
                            log_path=str(log_path),
                        )
                    )
                    log_refs.append(str(log_path))
                    continue

                # If we're running a Ruff gate and the profile is configured to run only when matching
                # files change, scope Ruff to just the matched changed files. This prevents repo-wide
                # format/lint debt (unrelated to the current change) from blocking progress.
                #
                # Typical profiles use `ruff ... .`; replace the trailing "." with the matched file list.
                try:
                    if cmd and cmd[0] == "ruff" and cmd[-1] == ".":
                        # Deterministic ordering; cap to avoid pathological argv sizes.
                        files = sorted(set(str(x) for x in matched_changed if x))
                        if files:
                            cmd = list(cmd[:-1]) + files[:200]
                except Exception:
                    pass

            start = time.time()
            try:
                # Production ergonomics: many repos rely on importing local packages/modules without
                # an editable install. In hardened environments (e.g. PYTHONSAFEPATH), the repo
                # root may not be on sys.path. Make pytest runs behave like "run from repo root"
                # by ensuring PYTHONPATH includes the cwd (without overriding explicit user env).
                #
                # Only apply to pytest invocations; other commands shouldn't be affected.
                if cmd and cmd[0] in {"pytest", "python"} and ("pytest" in cmd):
                    try:
                        cwd_s = str(cwd)
                        cur = str(step_env.get("PYTHONPATH") or "")
                        if not cur:
                            step_env = dict(step_env)
                            step_env["PYTHONPATH"] = cwd_s
                        else:
                            parts = [p for p in cur.split(os.pathsep) if p]
                            if cwd_s not in parts:
                                step_env = dict(step_env)
                                step_env["PYTHONPATH"] = cwd_s + os.pathsep + cur
                    except Exception:
                        pass
                # Optional code coverage: wrap pytest under coverage.py when enabled and available.
                cmd_to_run = cmd
                env_to_run = step_env
                try:
                    if coverage_ctx is not None and isinstance(coverage_ctx, dict):
                        enabled = bool(coverage_ctx.get("enabled", False))
                        available = bool(coverage_ctx.get("available", False))
                        python_cmd = str(coverage_ctx.get("python_cmd") or "python")
                        cov_dir = Path(str(coverage_ctx.get("coverage_dir") or "")).resolve()
                        cmd_to_run, env_to_run = self._maybe_wrap_pytest_with_coverage(
                            cmd=cmd_to_run,
                            env=env_to_run,
                            python_cmd=python_cmd,
                            coverage_dir=cov_dir,
                            enabled=enabled,
                            available=available,
                            sandbox=sandbox,
                        )
                except Exception:
                    cmd_to_run = cmd
                    env_to_run = step_env
                proc = self._run_cmd(cmd=cmd_to_run, cwd=cwd, env=env_to_run, timeout_seconds=timeout_seconds, sandbox=sandbox)
            except FileNotFoundError as e:
                if sandbox is not None and sandbox.skip_if_missing:
                    log_path.write_text(
                        redact_text(f"$ {' '.join(cmd)}\n\nSKIPPED: missing sandbox dependency {str(e)}\n"),
                        encoding="utf-8",
                    )
                    results.append(
                        GateResult(
                            name=name,
                            status="SKIP",
                            return_code=127,
                            duration_ms=0,
                            log_path=str(log_path),
                        )
                    )
                    log_refs.append(str(log_path))
                    continue
                log_path.write_text(
                    redact_text(f"$ {' '.join(cmd)}\n\nFAIL: missing dependency {str(e)}\n"),
                    encoding="utf-8",
                )
                results.append(
                    GateResult(
                        name=name,
                        status="FAIL",
                        return_code=127,
                        duration_ms=0,
                        log_path=str(log_path),
                    )
                )
                log_refs.append(str(log_path))
                failed.append(name)
                if primary_error is None:
                    primary_error = f"missing dependency {str(e)}"
                if hard:
                    break
                continue
            except subprocess.TimeoutExpired as e:
                duration_ms = int((time.time() - start) * 1000)
                log_path.write_text(
                    redact_text(f"$ {' '.join(cmd)}\n\nTIMEOUT after {timeout_seconds}s\n\nSTDOUT:\n{getattr(e, 'stdout', '')}\n\nSTDERR:\n{getattr(e, 'stderr', '')}\n"),
                    encoding="utf-8",
                )
                results.append(
                    GateResult(
                        name=name,
                        status="FAIL",
                        return_code=124,
                        duration_ms=duration_ms,
                        log_path=str(log_path),
                    )
                )
                log_refs.append(str(log_path))
                failed.append(name)
                if primary_error is None:
                    primary_error = f"{name} timed out after {timeout_seconds}s"
                if hard:
                    break
                continue

            duration_ms = int((time.time() - start) * 1000)
            oracle_note = ""
            if oracle_artifacts:
                oracle_note = "\nORACLE_ARTIFACTS:\n" + "\n".join(f"- {p}" for p in oracle_artifacts) + "\n"
            # Log the executed command (may be instrumented for coverage).
            try:
                executed_cmd = cmd_to_run  # type: ignore[name-defined]
            except Exception:
                executed_cmd = cmd
            log_text = f"$ {' '.join(executed_cmd)}\n{oracle_note}\nSTDOUT:\n{proc.stdout}\n\nSTDERR:\n{proc.stderr}\n"
            log_path.write_text(redact_text(log_text), encoding="utf-8")

            status = "PASS" if proc.returncode == 0 else "FAIL"

            # Flake control (Task 18): rerun failing gates and persist variance + rerun outcomes.
            if status == "FAIL":
                flake = getattr(step, "flake", None) or (getattr(profile, "flake", None) if profile is not None else None)
                if flake is not None and bool(getattr(flake, "enabled", True)) and cmd:
                    try:
                        oracle_dir = (self.artifacts_dir / task_id / "oracle" / "flake_control" / name).resolve()
                        oracle_dir.mkdir(parents=True, exist_ok=True)
                        k_same = max(0, int(getattr(flake, "rerun_same_seed", 0) or 0))
                        k_diff = max(0, int(getattr(flake, "rerun_different_seed", 0) or 0))
                        seed_env_var = str(getattr(flake, "seed_env_var", "CODE_ASSIST_RERUN_SEED") or "CODE_ASSIST_RERUN_SEED")
                        seed_start = getattr(flake, "seed_start", None)
                        if seed_start is None:
                            seed_start = int(time.time() * 1000) % 1_000_000_000
                        seed_start = int(seed_start)
                        propagate = list(getattr(flake, "propagate_seed_env_vars", []) or [])
                        allow_pass_if_flaky = bool(getattr(flake, "allow_pass_if_flaky", False))

                        def _hash(s: str) -> str:
                            import hashlib

                            return hashlib.sha256((s or "").encode("utf-8", errors="replace")).hexdigest()

                        def _run_one(seed: int | None, *, label: str) -> dict[str, object]:
                            rem = timeout_seconds
                            if suite_deadline_ts is not None:
                                rem = max(1, min(rem, int(suite_deadline_ts - time.time())))
                            e2 = dict(step_env)
                            if seed is not None:
                                e2[seed_env_var] = str(seed)
                                for k in propagate:
                                    e2[str(k)] = str(seed)
                            st = time.time()
                            p2 = self._run_cmd(cmd=cmd, cwd=cwd, env=e2, timeout_seconds=rem, sandbox=sandbox)
                            dm = int((time.time() - st) * 1000)
                            return {
                                "label": label,
                                "seed": seed,
                                "return_code": int(p2.returncode),
                                "duration_ms": int(dm),
                                "stdout_sha256": _hash(p2.stdout),
                                "stderr_sha256": _hash(p2.stderr),
                                "ok": bool(p2.returncode == 0),
                            }

                        # Initial result record (without capturing full output).
                        initial = {
                            "label": "initial",
                            "seed": None,
                            "return_code": int(proc.returncode),
                            "duration_ms": int(duration_ms),
                            "stdout_sha256": _hash(proc.stdout),
                            "stderr_sha256": _hash(proc.stderr),
                            "ok": False,
                        }
                        reruns_same = [_run_one(seed_start, label=f"same_seed_{i+1}") for i in range(k_same)]
                        reruns_diff = [_run_one(seed_start + i + 1, label=f"diff_seed_{i+1}") for i in range(k_diff)]
                        all_runs = [initial] + reruns_same + reruns_diff

                        oks = [bool(r.get("ok")) for r in all_runs]
                        any_pass = any(oks)
                        any_fail = any(not x for x in oks)
                        same_mix = (any(bool(r.get("ok")) for r in reruns_same) and any(not bool(r.get("ok")) for r in reruns_same)) if reruns_same else False
                        diff_mix = (any(bool(r.get("ok")) for r in reruns_diff) and any(not bool(r.get("ok")) for r in reruns_diff)) if reruns_diff else False

                        classification = "deterministic_failure"
                        if any_pass and any_fail:
                            classification = "flaky" if same_mix else ("seed_sensitive" if (diff_mix or reruns_diff) else "flaky")
                        else:
                            # All failed: if outputs vary, treat as environment-sensitive.
                            outs = {(r.get("stdout_sha256"), r.get("stderr_sha256")) for r in reruns_same + reruns_diff}
                            if len(outs) > 1:
                                classification = "env_sensitive"

                        run_obj = {
                            "oracle_type": "flake_control",
                            "gate_name": name,
                            "run_key": run_key,
                            "classification": classification,
                            "seed_env_var": seed_env_var,
                            "seed_start": seed_start,
                            "rerun_same_seed": k_same,
                            "rerun_different_seed": k_diff,
                            "runs": all_runs,
                        }
                        run_path = oracle_dir / "oracle_run.json"
                        run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                        run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                        oracle_artifacts.append(str(run_path))
                        try:
                            run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                            oracle_artifacts.append(str(run_path2))
                        except Exception:
                            pass

                        # Conservative default: still fail. Optionally allow pass if flake policy says so.
                        if allow_pass_if_flaky and any_pass:
                            status = "PASS"
                    except Exception:
                        pass

            # Persist oracle run output for docs_as_tests (inputs were written above).
            if kind == "gate" and step_type == "docs_as_tests":
                try:
                    oracle_dir = (self.artifacts_dir / task_id / "oracle" / "docs_as_tests" / name).resolve()
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(
                        json.dumps(
                            redact_json(
                                {
                                    "oracle_type": "docs_as_tests",
                                    "gate_name": name,
                                    "status": status,
                                    "return_code": proc.returncode,
                                    "duration_ms": duration_ms,
                                }
                            ),
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    oracle_artifacts.append(str(run_path))
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass
                    # Keep junit.xml as a stable "latest" path for compatibility.
                    try:
                        junit_latest = oracle_dir / "junit.xml"
                        junit_run = oracle_dir / f"junit.{safe_run}.xml"
                        if junit_run.exists():
                            junit_latest.write_text(junit_run.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                    except Exception:
                        pass
                except Exception:
                    pass
            # Persist oracle run output for properties/invariants.
            if kind == "gate" and step_type == "properties":
                try:
                    oracle_dir = (self.artifacts_dir / task_id / "oracle" / "properties" / name).resolve()
                    cfg = getattr(step, "properties", None)
                    seed_env_var = str(getattr(cfg, "hypothesis_seed_env_var", "HYPOTHESIS_SEED") if cfg is not None else "HYPOTHESIS_SEED")
                    seed_val = step_env.get(seed_env_var)

                    # If Hypothesis generated counterexamples, capture them as durable artifacts (best-effort).
                    hyp_src = (cwd / ".hypothesis").resolve()
                    hyp_dst = oracle_dir / "hypothesis" / safe_run
                    hyp_copied = False
                    if status == "FAIL" and hyp_src.exists() and hyp_src.is_dir():
                        try:
                            if hyp_dst.exists():
                                shutil.rmtree(hyp_dst, ignore_errors=True)
                            shutil.copytree(hyp_src, hyp_dst, dirs_exist_ok=True)
                            oracle_artifacts.append(str(hyp_dst))
                            hyp_copied = True
                        except Exception:
                            hyp_copied = False

                    run_obj = {
                        "oracle_type": "properties",
                        "gate_name": name,
                        "status": status,
                        "return_code": proc.returncode,
                        "duration_ms": duration_ms,
                        "hypothesis_seed_env_var": seed_env_var,
                        "hypothesis_seed": seed_val,
                        "hypothesis_copied": hyp_copied,
                    }
                    run_path = oracle_dir / "oracle_run.json"
                    run_path2 = oracle_dir / f"oracle_run.{safe_run}.json"
                    run_path.write_text(json.dumps(redact_json(run_obj), indent=2), encoding="utf-8")
                    oracle_artifacts.append(str(run_path))
                    try:
                        run_path2.write_text(run_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                        oracle_artifacts.append(str(run_path2))
                    except Exception:
                        pass

                    if status == "FAIL":
                        (oracle_dir / "pin_instructions.md").write_text(
                            "\n".join(
                                [
                                    "# Property counterexample (MVP promotion artifact)",
                                    "",
                                    "This properties gate failed. Artifacts captured:",
                                    "- `generated_tests/` contains the generated invariant tests",
                                    "- `hypothesis/` (if present) contains Hypothesis' example database/counterexamples",
                                    "",
                                    "To promote into a pinned regression test:",
                                    "- Copy the relevant failing invariant into a permanent test file in your repo (e.g. `tests/regressions/`).",
                                    "- If Hypothesis produced a minimal example, encode that example explicitly as a unit test input.",
                                    "",
                                ]
                            )
                            + "\n",
                            encoding="utf-8",
                        )
                        # MVP "counterexample → spec patch" artifact.
                        seed_txt = f"\nSeed: {seed_val}\n" if seed_val else "\n"
                        (oracle_dir / "spec_patch.md").write_text(
                            "\n".join(
                                [
                                    "# Suggested Spec Patch (MVP)",
                                    "",
                                    "This properties gate found a counterexample. Consider updating your specs so this failure is prevented earlier.",
                                    "",
                                    "Suggested addition (example):",
                                    "",
                                    "```markdown",
                                    "INVARIANT: regression_properties_counterexample",
                                    "```python",
                                    "# Pin the minimal failing example as a deterministic regression test.",
                                    "# (Copy inputs from oracle artifacts under this gate.)",
                                    "def test_regression_properties_counterexample():",
                                    "    raise NotImplementedError",
                                    "```",
                                    "```",
                                    "",
                                    seed_txt.strip(),
                                ]
                            )
                            + "\n",
                            encoding="utf-8",
                        )
                except Exception:
                    pass
            results.append(
                GateResult(
                    name=name,
                    status=status,
                    return_code=proc.returncode,
                    duration_ms=duration_ms,
                    log_path=str(log_path),
                )
            )
            log_refs.append(str(log_path))

            if status == "FAIL":
                failed.append(name)
                if primary_error is None:
                    tail = (proc.stderr or proc.stdout)[-5000:]
                    primary_error = redact_text(tail.strip() or f"{name} failed with code {proc.returncode}")
                if hard:
                    break

        return results, failed, log_refs, primary_error

    def _quality_from_generated_python(self, *, generated_files: list[str]) -> dict[str, object]:
        """
        Deterministic, cheap quality analyzer for generated python tests (docs_as_tests/properties).

        We do not attempt deep semantic understanding; this is a guardrail metric to detect
        obviously-weak oracles (e.g., lots of `assert True` or grep-based "tests").
        """
        import ast

        total_files = 0
        total_asserts = 0
        trivial_asserts = 0
        grep_based_checks = 0

        for gf in list(generated_files or []):
            p = Path(gf)
            if not p.exists() or not p.is_file() or p.suffix != ".py":
                continue
            total_files += 1
            txt = p.read_text(encoding="utf-8", errors="replace")
            # grep-based checks are a common weak pattern in auto-drafted contracts.
            if "git','grep" in txt.replace(" ", "") or "git\",\"grep" in txt.replace(" ", ""):
                grep_based_checks += 1
            try:
                tree = ast.parse(txt)
            except Exception:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Assert):
                    total_asserts += 1
                    if isinstance(node.test, ast.Constant) and node.test.value in {True, False}:
                        trivial_asserts += 1
                if isinstance(node, ast.Raise):
                    exc = getattr(node, "exc", None)
                    if isinstance(exc, ast.Call):
                        fn = getattr(exc, "func", None)
                        if isinstance(fn, ast.Name) and fn.id == "AssertionError":
                            total_asserts += 1

        return {
            "total_files": int(total_files),
            "total_asserts": int(total_asserts),
            "trivial_asserts": int(trivial_asserts),
            "grep_based_checks": int(grep_based_checks),
        }

    def run(
        self,
        *,
        task_id: str,
        profile: VerifyProfile,
        cwd: Path,
        extra_env: dict[str, str] | None = None,
        run_key: str = "run",
        lvs: dict[str, object] | None = None,
        suite_timeout_seconds: int | None = None,
        oracle_coverage_settings: dict[str, object] | None = None,
    ) -> Verdict:
        safe_run = self._safe_key(run_key)
        setup_dir = self.artifacts_dir / task_id / "setup" / safe_run
        gates_dir = self.artifacts_dir / task_id / "gates" / safe_run
        gates_dir.mkdir(parents=True, exist_ok=True)
        suite_deadline_ts: float | None = None
        if suite_timeout_seconds is not None:
            suite_deadline_ts = time.time() + max(1, int(suite_timeout_seconds))

        setup_results: list[GateResult] = []
        gate_results: list[GateResult] = []
        failed_gates: list[str] = []
        log_refs: list[str] = []
        primary_error: Optional[str] = None

        sandbox = profile.sandbox
        env = os.environ.copy()
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        if extra_env:
            env.update({str(k): str(v) for k, v in extra_env.items()})

        # Optional code coverage (line coverage) when oracle_coverage.coverage_threshold is configured.
        # This is best-effort and never blocks verification execution; enforcement happens later
        # (PASS can be downgraded by policy).
        coverage_ctx: dict[str, object] | None = None
        try:
            thr = None
            if isinstance(oracle_coverage_settings, dict):
                thr = oracle_coverage_settings.get("coverage_threshold")
            coverage_enabled = thr is not None
            coverage_dir = (self.artifacts_dir / task_id / "coverage" / safe_run).resolve()
            python_cmd = "python"
            # Prefer a python command that is likely to exist in the verify environment.
            try:
                python_cmd = str(env.get("CODE_ASSIST_PYTHON") or "python")
            except Exception:
                python_cmd = "python"
            coverage_available = self._coverage_tool_available(python_cmd=python_cmd, cwd=cwd, env=env, sandbox=sandbox) if coverage_enabled else False
            coverage_ctx = {
                "enabled": bool(coverage_enabled),
                "available": bool(coverage_available),
                "python_cmd": str(python_cmd),
                "coverage_dir": str(coverage_dir),
            }
        except Exception:
            coverage_ctx = None

        # Preflight: run setup-free gates (currently: spec_lint) BEFORE running setup.
        #
        # Motivation:
        # - SpecLint is a pure repo-content lint (no venv, no external tools).
        # - Running expensive setup first is wasted work when SpecLint fails hard.
        preflight_gates: list[object] = []
        remaining_gates: list[object] = []
        for g in list(profile.gates or []):
            try:
                if getattr(g, "type", "cmd") == "spec_lint":
                    preflight_gates.append(g)
                else:
                    remaining_gates.append(g)
            except Exception:
                remaining_gates.append(g)

        # EnvCapsule artifacts: capture the environment/toolchain inputs for this verify run.
        envcapsule_path: str | None = None
        try:
            ep = write_envcapsule(artifacts_dir=self.artifacts_dir, task_id=task_id, run_key=run_key, cwd=cwd, env=env, sandbox=sandbox)
            envcapsule_path = str(ep)
        except Exception:
            pass

        # Run preflight gates first (if any).
        preflight_hard_failed = False
        if preflight_gates:
            hard_by_name: dict[str, bool] = {}
            for g in preflight_gates:
                try:
                    hard_by_name[str(getattr(g, "name", ""))] = bool(getattr(g, "hard", True))
                except Exception:
                    pass
            pre_results, pre_failed, pre_log_refs, pre_primary = self._run_steps(
                kind="gate",
                task_id=task_id,
                run_key=run_key,
                steps=list(preflight_gates),
                cwd=cwd,
                sandbox=sandbox,
                out_dir=gates_dir,
                env=env,
                profile=profile,
                suite_deadline_ts=suite_deadline_ts,
                lvs=lvs,
                coverage_ctx=coverage_ctx,
            )
            gate_results.extend(pre_results)
            log_refs.extend(pre_log_refs)
            failed_gates.extend(pre_failed)
            if primary_error is None and pre_primary is not None:
                primary_error = pre_primary
            # Only short-circuit the rest of verification when a *hard* preflight gate fails.
            for r in pre_results:
                if r.status != "FAIL":
                    continue
                if hard_by_name.get(str(r.name), True):
                    preflight_hard_failed = True
                    break

        # If a hard preflight gate failed, short-circuit without running setup or remaining gates.
        if not preflight_hard_failed:
            setup_failed: list[str] = []
            if profile.setup:
                setup_results, setup_failed, setup_log_refs, setup_primary = self._run_steps(
                    kind="setup",
                    task_id=task_id,
                    run_key=run_key,
                    steps=list(profile.setup),
                    cwd=cwd,
                    sandbox=sandbox,
                    out_dir=setup_dir,
                    env=env,
                    profile=profile,
                    suite_deadline_ts=suite_deadline_ts,
                    lvs=None,
                    coverage_ctx=coverage_ctx,
                )
                log_refs.extend(setup_log_refs)
                if setup_failed:
                    failed_gates.extend(setup_failed)
                if primary_error is None and setup_primary is not None:
                    primary_error = setup_primary

            # Preserve original semantics: if setup fails, do not run gates.
            if not setup_failed and remaining_gates:
                more_results, gate_failed, gate_log_refs, gate_primary = self._run_steps(
                    kind="gate",
                    task_id=task_id,
                    run_key=run_key,
                    steps=list(remaining_gates),
                    cwd=cwd,
                    sandbox=sandbox,
                    out_dir=gates_dir,
                    env=env,
                    profile=profile,
                    suite_deadline_ts=suite_deadline_ts,
                    lvs=lvs,
                    coverage_ctx=coverage_ctx,
                )
                gate_results.extend(more_results)
                log_refs.extend(gate_log_refs)
                failed_gates.extend(gate_failed)
                if primary_error is None and gate_primary is not None:
                    primary_error = gate_primary

        # Finalize coverage artifacts (combine + xml) for this run (best-effort).
        try:
            if coverage_ctx is not None and bool(coverage_ctx.get("enabled")) and bool(coverage_ctx.get("available")):
                cov_dir = Path(str(coverage_ctx.get("coverage_dir") or "")).resolve()
                py = str(coverage_ctx.get("python_cmd") or "python")
                if cov_dir.exists() and cov_dir.is_dir():
                    # Only attempt if we have parallel-mode data files.
                    data_files = list(cov_dir.glob(".coverage.*"))
                    if data_files:
                        subprocess.run([py, "-m", "coverage", "combine"], cwd=str(cov_dir), env=env, capture_output=True, text=True, timeout=60)
                        subprocess.run([py, "-m", "coverage", "xml", "-o", "coverage.xml"], cwd=str(cov_dir), env=env, capture_output=True, text=True, timeout=60)
        except Exception:
            pass

        # Replay metadata + helper script (best-effort): makes this verification run re-executable.
        replay_path: str | None = None
        try:
            replay_dir = (self.artifacts_dir / task_id / "replay").resolve()
            replay_dir.mkdir(parents=True, exist_ok=True)
            replay_obj = {
                "task_id": task_id,
                "run_key": run_key,
                "safe_run": safe_run,
                "cwd": str(cwd),
                "profile": profile.model_dump(mode="json"),
                "sandbox": (sandbox.model_dump(mode="json") if sandbox is not None else None),
                "envcapsule_path": envcapsule_path,
            }
            rp = (replay_dir / f"{safe_run}.json").resolve()
            rp.write_text(json.dumps(redact_json(replay_obj), indent=2), encoding="utf-8")
            replay_path = str(rp)

            # Replay helper script prefers the first-class CLI verify entrypoint so
            # special gate types (docs_as_tests, fuzz, traces, etc.) replay correctly.
            sh = (replay_dir / f"{safe_run}.sh").resolve()
            sh.write_text(
                "\n".join(
                    [
                        "#!/usr/bin/env bash",
                        "set -euo pipefail",
                        "",
                        'REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || true)"',
                        'if [ -z "${REPO_ROOT}" ]; then',
                        "  echo \"error: must run inside a git repo\" >&2",
                        "  exit 2",
                        "fi",
                        "",
                        f'code-assist task-verify --repo \"${{REPO_ROOT}}\" --task-id {task_id} --verify-profile {profile.name} --run-key replay-{safe_run}',
                        "",
                        f"# Replay metadata: {rp.name}",
                        "",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            try:
                os.chmod(sh, 0o755)
            except Exception:
                pass
        except Exception:
            replay_path = replay_path

        verdict = Verdict(
            task_id=task_id,
            status="PASS" if not failed_gates else "FAIL",
            setup_results=setup_results,
            failed_gates=failed_gates,
            gate_results=gate_results,
            primary_error=primary_error,
            log_refs=log_refs,
            envcapsule_path=envcapsule_path,
            replay_path=replay_path,
        )
        verdict_path = self.artifacts_dir / task_id / "verdict.json"
        verdict_path.parent.mkdir(parents=True, exist_ok=True)
        verdict_path.write_text(json.dumps(redact_json(verdict.model_dump(mode="json")), indent=2), encoding="utf-8")
        # Also store a per-run verdict for durability in CI / matrix runs.
        try:
            per_run = (self.artifacts_dir / task_id / "verdicts").resolve()
            per_run.mkdir(parents=True, exist_ok=True)
            (per_run / f"{safe_run}.json").write_text(
                json.dumps(redact_json(verdict.model_dump(mode="json")), indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

        # Blackboard dual-write (best-effort).
        if self.blackboard is not None:
            try:
                # Verdict artifact
                verdict_artifact_id = self.blackboard.upsert(
                    artifact_type=ArtifactType.verdict,
                    task_id=task_id,
                    node_id=None,
                    artifact_key=str(safe_run),
                    knowledge_source=KnowledgeSource.verifier,
                    status="complete",
                    path=str(verdict_path),
                    tags=[f"run:{safe_run}", f"status:{verdict.status}"],
                    searchable_text=str(verdict.primary_error or "")[:2000] if verdict.primary_error else None,
                    indexed_fields={
                        "run_key": str(run_key),
                        "safe_run": str(safe_run),
                        "status": str(verdict.status),
                    },
                    content={
                        "status": verdict.status,
                        "failed_gates": list(verdict.failed_gates or []),
                        "primary_error": verdict.primary_error,
                        "log_refs": list(verdict.log_refs or []),
                        "envcapsule_path": getattr(verdict, "envcapsule_path", None),
                        "replay_path": getattr(verdict, "replay_path", None),
                    },
                )

                # Minimal oracle_output artifacts for each gate result (including cmd gates).
                for gr in list(verdict.gate_results or []):
                    try:
                        self.blackboard.upsert(
                            artifact_type=ArtifactType.oracle_output,
                            task_id=task_id,
                            node_id=None,
                            artifact_key=f"{safe_run}:{gr.name}",
                            knowledge_source=KnowledgeSource.verifier,
                            status="complete",
                            path=str(gr.log_path),
                            tags=[f"run:{safe_run}", f"gate:{gr.name}", f"status:{gr.status}"],
                            searchable_text=None,
                            indexed_fields={
                                "run_key": str(run_key),
                                "safe_run": str(safe_run),
                                "gate_name": str(gr.name),
                                "gate_status": str(gr.status),
                                "return_code": int(gr.return_code),
                            },
                            content={
                                "gate_name": gr.name,
                                "status": gr.status,
                                "return_code": int(gr.return_code),
                                "duration_ms": int(gr.duration_ms),
                                "log_path": str(gr.log_path),
                            },
                            references=[verdict_artifact_id],
                        )
                    except Exception:
                        continue
            except Exception:
                pass
        return verdict

    def _run_steps_parallel(
        self,
        *,
        kind: str,
        task_id: str,
        run_key: str,
        steps: list[object],
        cwd: Path,
        sandbox: SandboxSpec | None,
        out_dir: Path,
        env: dict[str, str],
        profile: VerifyProfile | None = None,
        suite_deadline_ts: float | None = None,
        lvs: dict[str, object] | None = None,
        coverage_ctx: dict[str, object] | None = None,
    ) -> tuple[list[GateResult], list[str], list[str], Optional[str]]:
        """
        Priority 2.2: Parallel gate execution (experimental, opt-in).
        
        Runs independent gates in parallel batches. Currently assumes all gates are independent.
        Future enhancement: detect and respect gate dependencies.
        """
        import os
        max_parallel = 4
        try:
            max_parallel = int((os.environ.get("CODE_ASSIST_MAX_PARALLEL_GATES") or "4").strip() or "4")
        except Exception:
            pass
        max_parallel = max(1, min(8, max_parallel))  # Cap at 8 for safety
        
        results: list[GateResult] = []
        failed: list[str] = []
        log_refs: list[str] = []
        primary_error: Optional[str] = None
        
        out_dir.mkdir(parents=True, exist_ok=True)
        safe_run = self._safe_key(run_key)
        
        # For now, run gates in parallel batches (assuming independence)
        # Future: use dependency graph from parallel_execution module
        
        def run_single_step(step: object) -> tuple[GateResult, list[str], Optional[str]]:
            """Run a single step and return result."""
            # This is a simplified version - in practice, we'd extract the gate execution logic
            # For now, fall back to sequential execution for safety
            # TODO: Extract gate execution into a separate method for true parallelization
            return self._run_steps_sequential(
                kind=kind,
                task_id=task_id,
                run_key=run_key,
                steps=[step],
                cwd=cwd,
                sandbox=sandbox,
                out_dir=out_dir,
                env=env,
                profile=profile,
                suite_deadline_ts=suite_deadline_ts,
                lvs=lvs,
                coverage_ctx=coverage_ctx,
            )
        
        # For safety, use sequential execution for now
        # Parallel execution requires extracting gate execution logic into a separate method
        # This is left as a TODO for future enhancement
        return self._run_steps_sequential(
            kind=kind,
            task_id=task_id,
            run_key=run_key,
            steps=steps,
            cwd=cwd,
            sandbox=sandbox,
            out_dir=out_dir,
            env=env,
            profile=profile,
            suite_deadline_ts=suite_deadline_ts,
            lvs=lvs,
            coverage_ctx=coverage_ctx,
        )


