from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional

from code_assist.orchestrator.models import GateResult, VerifyProfile, Verdict


class VerificationRunner:
    def __init__(self, artifacts_dir: Path):
        self.artifacts_dir = artifacts_dir

    def run(self, *, task_id: str, profile: VerifyProfile, cwd: Path) -> Verdict:
        gates_dir = self.artifacts_dir / task_id / "gates"
        gates_dir.mkdir(parents=True, exist_ok=True)

        gate_results: list[GateResult] = []
        failed_gates: list[str] = []
        log_refs: list[str] = []
        primary_error: Optional[str] = None

        for gate in profile.gates:
            log_path = gates_dir / f"{gate.name}.log"
            if gate.skip_if_missing and shutil.which(gate.cmd[0]) is None:
                log_path.write_text(
                    f"$ {' '.join(gate.cmd)}\n\nSKIPPED: missing executable {gate.cmd[0]!r}\n",
                    encoding="utf-8",
                )
                gate_results.append(
                    GateResult(
                        name=gate.name,
                        status="SKIP",
                        return_code=127,
                        duration_ms=0,
                        log_path=str(log_path),
                    )
                )
                log_refs.append(str(log_path))
                continue
            start = time.time()
            env = os.environ.copy()
            # Avoid polluting repos/worktrees with Python bytecode during verification runs.
            env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
            proc = subprocess.run(
                gate.cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                env=env,
                timeout=gate.timeout_seconds,
            )
            duration_ms = int((time.time() - start) * 1000)
            log_text = f"$ {' '.join(gate.cmd)}\n\nSTDOUT:\n{proc.stdout}\n\nSTDERR:\n{proc.stderr}\n"
            log_path.write_text(log_text, encoding="utf-8")

            status = "PASS" if proc.returncode == 0 else "FAIL"
            gate_results.append(
                GateResult(
                    name=gate.name,
                    status=status,
                    return_code=proc.returncode,
                    duration_ms=duration_ms,
                    log_path=str(log_path),
                )
            )
            log_refs.append(str(log_path))

            if status == "FAIL":
                failed_gates.append(gate.name)
                if primary_error is None:
                    # Store a short tail of stderr/stdout to make diagnosis deterministic.
                    tail = (proc.stderr or proc.stdout)[-5000:]
                    primary_error = tail.strip() or f"{gate.name} failed with code {proc.returncode}"
                if gate.hard:
                    break

        verdict = Verdict(
            task_id=task_id,
            status="PASS" if not failed_gates else "FAIL",
            failed_gates=failed_gates,
            gate_results=gate_results,
            primary_error=primary_error,
            log_refs=log_refs,
        )
        verdict_path = self.artifacts_dir / task_id / "verdict.json"
        verdict_path.parent.mkdir(parents=True, exist_ok=True)
        verdict_path.write_text(json.dumps(verdict.model_dump(mode="json"), indent=2), encoding="utf-8")
        return verdict


