from __future__ import annotations

import json
from pathlib import Path

from code_assist.agents.base import GeneratedProposal, WorkAgent
from code_assist.orchestrator.models import Proposal


class MockAgent(WorkAgent):
    """
    Deterministic agent for tests/demos.

    Strategy:
    - Reads the context pack's failure bundle
    - If it sees the demo bug signature, returns the known patch
    - Otherwise returns a no-op patch (which should fail gates)
    """

    name = "mock"

    @property
    def kernel_version(self) -> str:
        return "mock-v1"

    def propose_fix(
        self,
        *,
        task_id: str,
        repo_root: Path,
        worktree: Path,
        context_pack_path: Path,
        attempt: int,
    ) -> GeneratedProposal:
        pack = json.loads(Path(context_pack_path).read_text(encoding="utf-8"))
        primary_error = ((pack.get("failure_bundle") or {}).get("verdict") or {}).get("primary_error") or ""

        # A tiny, explicit rule for our demo test repo.
        if "assert add(2, 3) == 5" in primary_error or "test_math.py" in primary_error:
            target = worktree / "demo" / "math.py"
            old_text = target.read_text(encoding="utf-8")
            if "return a - b" not in old_text:
                raise RuntimeError("MockAgent expected demo/math.py to contain 'return a - b'")
            new_text = old_text.replace("return a - b", "return a + b", 1)

            old_lines = old_text.splitlines()
            new_lines = new_text.splitlines()
            n = len(old_lines)
            patch_lines: list[str] = [
                "diff --git a/demo/math.py b/demo/math.py",
                "index 1111111..3333333 100644",
                "--- a/demo/math.py",
                "+++ b/demo/math.py",
                f"@@ -1,{n} +1,{n} @@",
            ]
            for o, nn in zip(old_lines, new_lines):
                if o == nn:
                    patch_lines.append(f" {o}")
                else:
                    patch_lines.append(f"-{o}")
                    patch_lines.append(f"+{nn}")
            patch = "\n".join(patch_lines) + "\n"
            proposal = Proposal(
                task_id=task_id,
                summary="Fix add() implementation",
                patch_path="",  # filled by orchestrator when persisted
                files_changed=["demo/math.py"],
                risk_level="low",
                how_to_test=["python -m pytest -q"],
                assumptions=[],
                notes=["MockAgent deterministic rule matched demo failure signature and generated a patch from worktree content."],
            )
            return GeneratedProposal(proposal=proposal, patch_text=patch)

        # Generic fallback: make a tiny, apply-clean change to an existing tracked file.
        # (Creating README.md can conflict if it already exists, even untracked.)
        tracked = ((pack.get("repo_map") or {}).get("tracked_files_sample") or []) if isinstance(pack, dict) else []
        tracked = [p for p in tracked if isinstance(p, str) and p and not p.startswith(".code_assist/")]
        node_action_space = (pack.get("node_action_space") or {}) if isinstance(pack, dict) else {}
        allowed_prefixes = node_action_space.get("allowed_prefixes") or []
        allowed_prefixes = [p for p in allowed_prefixes if isinstance(p, str) and p]

        def _is_allowed_path(path: str) -> bool:
            # Exact match allowance for single-file entries like "README.md"
            if path in allowed_prefixes:
                return True
            return any(path.startswith(prefix) for prefix in allowed_prefixes if prefix.endswith("/"))

        if allowed_prefixes:
            tracked_allowed = [p for p in tracked if _is_allowed_path(p)]
        else:
            tracked_allowed = tracked

        # Prefer markdown docs for docs-oriented action spaces, else fall back to README.md, else any allowed file.
        target_rel = (
            next((p for p in tracked_allowed if p.startswith("docs/") and p.endswith(".md")), None)
            or (("README.md" if _is_allowed_path("README.md") else None) if allowed_prefixes else "README.md")
            or (tracked_allowed[0] if tracked_allowed else None)
        )
        if target_rel is None:
            target_rel = "README.md"

        target = worktree / target_rel
        old_text = target.read_text(encoding="utf-8", errors="replace") if target.exists() else ""
        # Keep the change tiny and deterministic, but try to be non-disruptive in docs files.
        if target_rel.endswith(".py"):
            suffix = f"\n# noop (mock fallback attempt {attempt})\n"
        else:
            suffix = f"\nnoop (mock fallback attempt {attempt})\n"
        new_text = old_text + suffix

        old_lines = old_text.splitlines()
        new_lines = new_text.splitlines()
        n_old = max(1, len(old_lines))
        n_new = max(1, len(new_lines))

        patch_lines: list[str] = [
            f"diff --git a/{target_rel} b/{target_rel}",
            "index 1111111..2222222 100644",
            f"--- a/{target_rel}",
            f"+++ b/{target_rel}",
            f"@@ -1,{n_old} +1,{n_new} @@",
        ]
        # Full-file style patch (small + deterministic for tests/demos).
        for o in old_lines:
            patch_lines.append(f" {o}")
        for nn in new_lines[len(old_lines) :]:
            patch_lines.append(f"+{nn}")
        noop = "\n".join(patch_lines) + "\n"
        proposal = Proposal(
            task_id=task_id,
            summary="No-op change (mock fallback)",
            patch_path="",
            files_changed=[target_rel],
            risk_level="low",
            how_to_test=["python -m pytest -q"],
            assumptions=[],
            notes=["MockAgent fallback (expected to fail gates)."],
        )
        return GeneratedProposal(proposal=proposal, patch_text=noop)


