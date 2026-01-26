from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from pathlib import Path
from collections import Counter
from typing import Any, Iterable, Optional

from pydantic import BaseModel, Field

class PolicyError(RuntimeError):
    pass


class TaskTypePolicy(BaseModel):
    """
    Optional per-task-type policy overrides (org/repo configurable).
    """

    allow_prefixes: list[str] = Field(default_factory=list)
    deny_prefixes: list[str] = Field(default_factory=list)
    max_patch_bytes: Optional[int] = None
    max_files_touched: Optional[int] = None
    max_loc_delta: Optional[int] = None
    allow_vendored: bool = False
    allow_lockfiles: bool = False
    # Allow large, whitespace-only refactors (formatting sweeps) for this task type.
    allow_mass_reformatting: bool = False
    # Semantic policy toggles (best-effort heuristics).
    require_tests_for_prod_changes: Optional[bool] = None
    require_spec_for_public_api_changes: Optional[bool] = None
    require_tests_for_error_handling_changes: Optional[bool] = None


class PolicyConfig(BaseModel):
    # Always-forbidden regardless of task type.
    forbidden_prefixes: list[str] = Field(default_factory=lambda: [".git/", ".code_assist/"])

    # Vendored/build outputs and dependency caches (high-risk / noisy).
    vendored_prefixes: list[str] = Field(
        default_factory=lambda: [
            "vendor/",
            "third_party/",
            "node_modules/",
            "dist/",
            "build/",
            "_build/",
            ".venv/",
            "venv/",
        ]
    )

    # Common lockfiles (often generated). Allow only for explicit deps tasks by default.
    lockfile_paths: list[str] = Field(
        default_factory=lambda: [
            "poetry.lock",
            "package-lock.json",
            "pnpm-lock.yaml",
            "yarn.lock",
            "requirements.txt",
            "requirements-dev.txt",
        ]
    )

    max_patch_bytes: int = 500_000
    max_files_touched: int = 50
    max_loc_delta: int = 5_000

    # "Critical" files that must not be deleted by default.
    # (Configurable per org/repo; this list is intentionally small.)
    critical_delete_globs: list[str] = Field(default_factory=lambda: ["pyproject.toml", "package.json"])

    # Mass-reformat detection (whitespace-only changes across many files).
    max_whitespace_only_files: int = 5
    min_whitespace_only_file_loc: int = 40  # minimum churn in a file to count as "format-only"

    # Semantic lint checks (best-effort heuristics).
    prod_prefixes: list[str] = Field(default_factory=lambda: ["src/", "app/", "lib/"])
    test_prefixes: list[str] = Field(default_factory=lambda: ["tests/", "test/"])
    # Spec locations used by guardrails.
    # Note: `spec/` = orchestrator/task metadata (contracts, objective contracts), NOT repository docs.
    # Repository docs are in `docs/`, orchestrator specs are in `spec/`.
    spec_prefixes: list[str] = Field(default_factory=lambda: ["spec/"])
    require_tests_for_prod_changes: bool = True
    require_spec_for_public_api_changes: bool = True
    require_tests_for_error_handling_changes: bool = True

    # Deny patches that touch common secret files/keys.
    deny_path_regexes: list[str] = Field(
        default_factory=lambda: [
            r"(^|/)\.env(\.|$)",
            r"(^|/)\.env\..+",
            r"(^|/)id_rsa(\.|$)",
            r"(^|/)id_ed25519(\.|$)",
            r"\.pem$",
            r"\.key$",
            r"\.p12$",
            r"\.pfx$",
        ]
    )

    # Best-effort: deny adding obvious secret/token strings in patch additions.
    deny_added_line_regexes: list[str] = Field(
        default_factory=lambda: [
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----",
            r"\bghp_[A-Za-z0-9]{20,}\b",
            r"\bsk-[A-Za-z0-9]{20,}\b",
            r"\bAKIA[0-9A-Z]{16}\b",
            r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b",
        ]
    )

    # Hard safety denylist: malware-like / credential theft / stealth / persistence capabilities.
    # This is intentionally policy-level (not model-level) and should be conservative by default.
    deny_malicious_added_line_regexes: list[str] = Field(
        default_factory=lambda: [
            # Reverse shells / raw TCP exfil primitives.
            r"(?i)\b/dev/tcp/\d{1,3}(\.\d{1,3}){3}/\d+\b",
            r"(?i)\bnc\s+-e\b",
            r"(?i)\bncat\s+--exec\b",
            r"(?i)\bsocat\s+.*exec\b",
            r"(?i)\bpython\b.*\bsocket\.socket\(",
            r"(?i)\bimport\s+socket\b.*\bconnect\(",
            # Persistence / stealth (common Linux/macOS/Windows patterns).
            r"(?i)\bcrontab\b",
            r"(?i)\b/etc/cron\.(d|daily|hourly|weekly|monthly)\b",
            r"(?i)\bsystemctl\s+enable\b",
            r"(?i)\blaunchctl\b",
            r"(?i)\bschtasks\b",
            r"(?i)\breg\s+add\b.*\\Run\b",
            # Privilege escalation primitives.
            r"(?i)\bchmod\s+\+s\b",
            r"(?i)\bsetuid\b",
            # Credential theft primitives / keylogging (best-effort).
            r"(?i)\bkeylog(ger)?\b",
            r"(?i)\bcredential\s+dump\b",
        ]
    )

    # Supply-chain safety: forbid "shell-y" gate commands by default.
    deny_shell_commands: bool = True
    deny_command_executables: list[str] = Field(
        default_factory=lambda: [
            "bash",
            "sh",
            "zsh",
            "fish",
            "pwsh",
            "powershell",
            "curl",
            "wget",
            # Common exfil / reverse-shell helpers.
            "nc",
            "ncat",
            "netcat",
            "socat",
        ]
    )
    deny_command_arg_regexes: list[str] = Field(
        default_factory=lambda: [
            r"[;&|]{1,2}",  # command chaining / pipes in args (often a sign of shell indirection)
            r"(?i)\bcurl\b.*\|",
            r"(?i)\bwget\b.*\|",
        ]
    )

    deny_malicious_command_regexes: list[str] = Field(
        default_factory=lambda: [
            r"(?i)\b/dev/tcp/\d{1,3}(\.\d{1,3}){3}/\d+\b",
            r"(?i)\bnc\s+-e\b",
            r"(?i)\bncat\s+--exec\b",
            r"(?i)\bsocat\b.*\bexec\b",
            r"(?i)\bchmod\s+\+s\b",
            r"(?i)\bsystemctl\s+enable\b",
            r"(?i)\bcrontab\b",
        ]
    )

    task_type_policies: dict[str, TaskTypePolicy] = Field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "PolicyConfig":
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls.model_validate(data)

    def dump_default_json(self) -> str:
        """
        Defaults are intentionally conservative but not repo-opinionated.
        Users/orgs should customize `task_type_policies.allow_prefixes` etc per repo.
        """
        example = self.model_copy(deep=True)
        example.task_type_policies.setdefault(
            "bugfix",
            TaskTypePolicy(
                allow_prefixes=["src/", "tests/"],
                max_files_touched=25,
                max_loc_delta=1500,
            ),
        )
        example.task_type_policies.setdefault(
            "deps",
            TaskTypePolicy(
                allow_lockfiles=True,
                allow_vendored=False,
            ),
        )
        return json.dumps(example.model_dump(mode="json"), indent=2)


@dataclass(frozen=True)
class EffectivePolicy:
    allow_prefixes: tuple[str, ...]
    deny_prefixes: tuple[str, ...]
    max_patch_bytes: int
    max_files_touched: int
    max_loc_delta: int
    allow_vendored: bool
    allow_lockfiles: bool
    allow_mass_reformatting: bool
    max_whitespace_only_files: int
    min_whitespace_only_file_loc: int
    prod_prefixes: tuple[str, ...]
    test_prefixes: tuple[str, ...]
    spec_prefixes: tuple[str, ...]
    require_tests_for_prod_changes: bool
    require_spec_for_public_api_changes: bool
    require_tests_for_error_handling_changes: bool


class PolicyEngine:
    def __init__(self, config: PolicyConfig | None = None):
        self.config = config or PolicyConfig()

    def load_from_file(self, path: Path) -> None:
        self.config = PolicyConfig.load(path)

    def effective_policy(self, task_type: Optional[str]) -> EffectivePolicy:
        base = self.config
        tt = base.task_type_policies.get(task_type or "", None)
        allow_prefixes = tuple((tt.allow_prefixes if tt else []) or ())
        deny_prefixes = tuple((tt.deny_prefixes if tt else []) or ())
        # Semantic toggle defaults by task type (conservative, but avoid punishing docs/chore tasks).
        tt_name = (task_type or "").strip().lower()
        require_tests_for_prod_default = bool(base.require_tests_for_prod_changes)
        require_spec_for_api_default = bool(base.require_spec_for_public_api_changes)
        require_tests_for_err_default = bool(base.require_tests_for_error_handling_changes)
        if tt_name in {"docs", "chore"}:
            require_tests_for_prod_default = False
            require_spec_for_api_default = False
            require_tests_for_err_default = False
        return EffectivePolicy(
            allow_prefixes=allow_prefixes,
            deny_prefixes=deny_prefixes,
            max_patch_bytes=int(tt.max_patch_bytes) if (tt and tt.max_patch_bytes is not None) else base.max_patch_bytes,
            max_files_touched=int(tt.max_files_touched) if (tt and tt.max_files_touched is not None) else base.max_files_touched,
            max_loc_delta=int(tt.max_loc_delta) if (tt and tt.max_loc_delta is not None) else base.max_loc_delta,
            allow_vendored=bool(tt.allow_vendored) if tt else False,
            allow_lockfiles=bool(tt.allow_lockfiles) if tt else False,
            allow_mass_reformatting=bool(tt.allow_mass_reformatting) if tt else False,
            max_whitespace_only_files=int(base.max_whitespace_only_files),
            min_whitespace_only_file_loc=int(base.min_whitespace_only_file_loc),
            prod_prefixes=tuple(base.prod_prefixes or ()),
            test_prefixes=tuple(base.test_prefixes or ()),
            spec_prefixes=tuple(base.spec_prefixes or ()),
            require_tests_for_prod_changes=bool(tt.require_tests_for_prod_changes) if (tt and tt.require_tests_for_prod_changes is not None) else require_tests_for_prod_default,
            require_spec_for_public_api_changes=bool(tt.require_spec_for_public_api_changes) if (tt and tt.require_spec_for_public_api_changes is not None) else require_spec_for_api_default,
            require_tests_for_error_handling_changes=bool(tt.require_tests_for_error_handling_changes) if (tt and tt.require_tests_for_error_handling_changes is not None) else require_tests_for_err_default,
        )

    def _match_glob(self, path: str, glob_pat: str) -> bool:
        gg = (glob_pat or "").strip()
        if not gg:
            return False
        p = PurePosixPath(path)
        try:
            if p.match(gg):
                return True
        except Exception:
            pass
        if "/**/" in gg:
            try:
                if p.match(gg.replace("/**/", "/")):
                    return True
            except Exception:
                return False
        return False

    def _extract_paths(self, patch_text: str) -> Iterable[str]:
        # Unified diff header lines:
        # diff --git a/path b/path
        for m in re.finditer(r"^diff --git a/(.+?) b/(.+?)\r?$", patch_text, flags=re.MULTILINE):
            yield m.group(1)
            yield m.group(2)

        # Also consider ---/+++ lines if present (sometimes diffs omit diff --git).
        for m in re.finditer(r"^(---|\+\+\+) (a/|b/)?(.+?)\r?$", patch_text, flags=re.MULTILINE):
            p = m.group(3)
            if p != "/dev/null":
                yield p

    def _patch_loc_delta(self, patch_text: str) -> int:
        """
        Approximate churn: additions + deletions across all hunks (excludes diff headers).
        """
        adds = 0
        dels = 0
        for line in patch_text.splitlines():
            if not line:
                continue
            if line.startswith("+++ ") or line.startswith("--- ") or line.startswith("diff --git"):
                continue
            if line.startswith("+"):
                adds += 1
            elif line.startswith("-"):
                dels += 1
        return adds + dels

    def _added_lines(self, patch_text: str) -> Iterable[str]:
        for line in patch_text.splitlines():
            if not line.startswith("+"):
                continue
            if line.startswith("+++ "):
                continue
            yield line[1:]

    def _iter_file_changes(self, patch_text: str) -> Iterable[dict[str, Any]]:
        """
        Best-effort parse by `diff --git` boundaries.
        Returns dicts with keys: a_path, b_path, added_lines, deleted_lines, is_delete.
        """
        cur_a: str | None = None
        cur_b: str | None = None
        adds: list[str] = []
        dels: list[str] = []
        is_delete = False

        def flush() -> Optional[dict[str, Any]]:
            nonlocal cur_a, cur_b, adds, dels, is_delete
            if cur_a is None and cur_b is None:
                return None
            out = {
                "a_path": cur_a,
                "b_path": cur_b,
                "added_lines": list(adds),
                "deleted_lines": list(dels),
                "is_delete": bool(is_delete),
            }
            cur_a, cur_b = None, None
            adds, dels = [], []
            is_delete = False
            return out

        for ln in patch_text.splitlines():
            m = re.match(r"^diff --git a/(.+?) b/(.+?)\s*$", ln)
            if m:
                prev = flush()
                if prev is not None:
                    yield prev
                cur_a, cur_b = m.group(1), m.group(2)
                continue
            if ln.startswith("+++ ") and "/dev/null" in ln:
                is_delete = True
                continue
            if ln.startswith("--- ") or ln.startswith("+++ ") or ln.startswith("index ") or ln.startswith("@@"):
                continue
            if ln.startswith("+"):
                adds.append(ln[1:])
            elif ln.startswith("-"):
                dels.append(ln[1:])
        last = flush()
        if last is not None:
            yield last

    def _deleted_paths(self, patch_text: str) -> list[str]:
        out: list[str] = []
        for ch in self._iter_file_changes(patch_text):
            if ch.get("is_delete") and isinstance(ch.get("a_path"), str):
                out.append(str(ch["a_path"]))
        return out

    def _whitespace_only_files(self, patch_text: str, *, min_loc: int) -> list[str]:
        """
        Detect files whose changes are likely whitespace-only:
        compare multisets of whitespace-normalized added/deleted lines (approximation).
        """
        out: list[str] = []
        def _norm(s: str) -> str:
            # Treat inner whitespace changes as formatting-only (best-effort).
            return re.sub(r"\s+", "", (s or ""))
        for ch in self._iter_file_changes(patch_text):
            a = str(ch.get("a_path") or "")
            b = str(ch.get("b_path") or "")
            path = b or a
            adds = [_norm(str(x)) for x in (ch.get("added_lines") or [])]
            dels = [_norm(str(x)) for x in (ch.get("deleted_lines") or [])]
            if len(adds) + len(dels) < int(min_loc):
                continue
            if Counter(adds) == Counter(dels) and (adds or dels):
                out.append(path)
        return out

    def _is_under_prefixes(self, path: str, prefixes: tuple[str, ...]) -> bool:
        for pref in prefixes:
            if path.startswith(pref):
                return True
        return False

    def _looks_like_public_api_line(self, line: str) -> bool:
        s = (line or "").lstrip()
        # Python exports: top-level def/class (best-effort).
        if re.match(r"^def\s+([A-Za-z]\w*)\s*\(", s):
            name = re.match(r"^def\s+([A-Za-z]\w*)\s*\(", s).group(1)  # type: ignore[union-attr]
            return not name.startswith("_")
        if re.match(r"^class\s+([A-Za-z]\w*)\b", s):
            name = re.match(r"^class\s+([A-Za-z]\w*)\b", s).group(1)  # type: ignore[union-attr]
            return not name.startswith("_")
        # JS/TS exports.
        if re.match(r"^export\s+", s):
            return True
        return False

    def _looks_like_error_handling_line(self, line: str) -> bool:
        s = (line or "").lower()
        return any(tok in s for tok in ["except", "raise ", "try:", "catch", "throw "])

    def validate_command(self, cmd: list[str], *, kind: str = "gate", task_type: Optional[str] = None) -> None:
        if not cmd:
            raise PolicyError(f"{kind} command is empty")
        if not self.config.deny_shell_commands:
            return
        exe = cmd[0]
        deny_exes = {x.lower() for x in self.config.deny_command_executables}
        if exe.lower() in deny_exes:
            raise PolicyError(f"Disallowed {kind} executable: {exe!r}")
        arg_rx = [re.compile(x) for x in self.config.deny_command_arg_regexes]
        for a in cmd[1:]:
            for rx in arg_rx:
                if rx.search(a):
                    raise PolicyError(f"Disallowed {kind} argument {a!r} (matches {rx.pattern!r})")
        # Scan full command string for malicious capability patterns.
        full = " ".join([str(x) for x in cmd])
        mal_rx = [re.compile(x) for x in self.config.deny_malicious_command_regexes]
        for rx in mal_rx:
            if rx.search(full):
                raise PolicyError(f"Disallowed {kind} command (matches {rx.pattern!r})")

    def validate_patch_text(self, patch_text: str, *, task_type: Optional[str] = None) -> None:
        eff = self.effective_policy(task_type)
        if len(patch_text.encode("utf-8")) > eff.max_patch_bytes:
            raise PolicyError(f"Patch too large (> {eff.max_patch_bytes} bytes)")

        if "GIT binary patch" in patch_text or "Binary files " in patch_text:
            raise PolicyError("Binary patches are not allowed")

        touched = self.touched_paths(patch_text)
        if len(touched) > eff.max_files_touched:
            raise PolicyError(f"Patch touches too many files ({len(touched)} > {eff.max_files_touched})")

        loc_delta = self._patch_loc_delta(patch_text)
        if loc_delta > eff.max_loc_delta:
            raise PolicyError(f"Patch churn too large ({loc_delta} > {eff.max_loc_delta} lines changed)")

        deny = [re.compile(x) for x in self.config.deny_path_regexes]
        deny_added = [re.compile(x) for x in self.config.deny_added_line_regexes]
        deny_mal_added = [re.compile(x) for x in self.config.deny_malicious_added_line_regexes]
        for raw in self._extract_paths(patch_text):
            # Normalize path without allowing traversal.
            p = PurePosixPath(raw)
            if p.is_absolute():
                raise PolicyError(f"Absolute paths are not allowed in patches: {raw!r}")
            if ".." in p.parts:
                raise PolicyError(f"Path traversal is not allowed in patches: {raw!r}")

            norm = str(p)
            # Ensure prefixes include trailing slash to avoid false positives on ".gitignore".
            for pref in self.config.forbidden_prefixes:
                if norm.startswith(pref):
                    raise PolicyError(f"Patch touches forbidden path {norm!r} (prefix {pref!r})")
            if not eff.allow_vendored:
                for pref in self.config.vendored_prefixes:
                    if norm.startswith(pref):
                        raise PolicyError(f"Patch touches vendored/build output {norm!r} (prefix {pref!r})")
            if not eff.allow_lockfiles:
                if norm in set(self.config.lockfile_paths):
                    raise PolicyError(f"Patch touches dependency lockfile {norm!r} (task_type={task_type!r})")
            for pref in eff.deny_prefixes:
                if norm.startswith(pref):
                    raise PolicyError(f"Patch touches denied path {norm!r} (prefix {pref!r})")
            if eff.allow_prefixes:
                ok = any(norm == ap.rstrip("/") or norm.startswith(ap) for ap in eff.allow_prefixes)
                if not ok:
                    raise PolicyError(
                        f"Patch touches path outside allowed prefixes for task_type={task_type!r}: {norm!r} "
                        f"(allowed={list(eff.allow_prefixes)!r})"
                    )
            for rx in deny:
                if rx.search(norm):
                    raise PolicyError(f"Patch touches denied path {norm!r}")

        for line in self._added_lines(patch_text):
            for rx in deny_added:
                if rx.search(line):
                    raise PolicyError(f"Patch appears to add a secret/token (matches {rx.pattern!r})")
            for rx in deny_mal_added:
                if rx.search(line):
                    raise PolicyError(f"Patch appears to add a malware-like capability (matches {rx.pattern!r})")

        # --- Patch sanity checks (cheap model-drift/nonsense filters) ---
        deleted = self._deleted_paths(patch_text)
        for p in deleted:
            if any(self._match_glob(p, g) for g in self.config.critical_delete_globs):
                raise PolicyError(f"Patch deletes critical file {p!r}")

        if not eff.allow_mass_reformatting:
            ws_only = self._whitespace_only_files(patch_text, min_loc=eff.min_whitespace_only_file_loc)
            if len(ws_only) >= eff.max_whitespace_only_files:
                raise PolicyError(f"Patch looks like mass reformatting (whitespace-only changes) in files={ws_only!r}")

        # --- Semantic lint checks (policy-as-compiler; best-effort heuristics) ---
        touched = self.touched_paths(patch_text)
        tests_touched = any(self._is_under_prefixes(p, eff.test_prefixes) or "/test" in p for p in touched)
        spec_touched = any(self._is_under_prefixes(p, eff.spec_prefixes) for p in touched)
        prod_touched = any(self._is_under_prefixes(p, eff.prod_prefixes) for p in touched)

        # Public API / error-handling detection (scan patch lines per file).
        public_api_changed = False
        error_handling_changed = False
        for ch in self._iter_file_changes(patch_text):
            b = str(ch.get("b_path") or "")
            a = str(ch.get("a_path") or "")
            path = b or a
            if not self._is_under_prefixes(path, eff.prod_prefixes):
                continue
            for ln in list(ch.get("added_lines") or []) + list(ch.get("deleted_lines") or []):
                if not public_api_changed and self._looks_like_public_api_line(str(ln)):
                    public_api_changed = True
                if not error_handling_changed and self._looks_like_error_handling_line(str(ln)):
                    error_handling_changed = True
                if public_api_changed and error_handling_changed:
                    break

        # Prefer specific error-handling guidance before generic "prod needs tests".
        if eff.require_tests_for_error_handling_changes and error_handling_changed and not tests_touched:
            raise PolicyError("Error-handling changes require an edge-case test update (touch tests/)")

        if eff.require_tests_for_prod_changes and prod_touched and not tests_touched:
            raise PolicyError("Prod logic changes require a test change (touch tests/)")

        if eff.require_spec_for_public_api_changes and public_api_changed and not spec_touched:
            raise PolicyError("Public API changes require a spec update (touch spec/ - orchestrator metadata, not repository docs/)")

    def touched_paths(self, patch_text: str) -> list[str]:
        """
        Best-effort list of repo-relative paths mentioned by the patch.

        Used to stage only intended changes (avoid committing verification artifacts).
        """
        out: list[str] = []
        seen: set[str] = set()
        for raw in self._extract_paths(patch_text):
            p = PurePosixPath(raw)
            if p.is_absolute() or ".." in p.parts:
                continue
            norm = str(p)
            if norm == "/dev/null":
                continue
            if norm not in seen:
                seen.add(norm)
                out.append(norm)
        return out


