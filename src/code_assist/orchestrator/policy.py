from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Iterable


class PolicyError(RuntimeError):
    pass


@dataclass(frozen=True)
class PolicyConfig:
    forbidden_prefixes: tuple[str, ...] = (".git/", ".code_assist/")
    max_patch_bytes: int = 500_000
    max_files_touched: int = 50
    deny_path_regexes: tuple[str, ...] = (
        r"(^|/)\.env(\.|$)",
        r"(^|/)\.env\..+",
        r"(^|/)id_rsa(\.|$)",
        r"(^|/)id_ed25519(\.|$)",
        r"\.pem$",
        r"\.key$",
        r"\.p12$",
        r"\.pfx$",
    )


class PolicyEngine:
    def __init__(self, config: PolicyConfig | None = None):
        self.config = config or PolicyConfig()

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

    def validate_patch_text(self, patch_text: str) -> None:
        if len(patch_text.encode("utf-8")) > self.config.max_patch_bytes:
            raise PolicyError(f"Patch too large (> {self.config.max_patch_bytes} bytes)")

        if "GIT binary patch" in patch_text or "Binary files " in patch_text:
            raise PolicyError("Binary patches are not allowed")

        touched = self.touched_paths(patch_text)
        if len(touched) > self.config.max_files_touched:
            raise PolicyError(f"Patch touches too many files ({len(touched)} > {self.config.max_files_touched})")

        deny = [re.compile(x) for x in self.config.deny_path_regexes]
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
            for rx in deny:
                if rx.search(norm):
                    raise PolicyError(f"Patch touches denied path {norm!r}")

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


