from __future__ import annotations

import json
import os
import hashlib
import urllib.request
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_assist.agents.base import GeneratedProposal, WorkAgent
from code_assist.agents.openai_compat_common import extract_chat_completions_content, extract_first_json_object
from code_assist.orchestrator.models import Proposal
from code_assist.orchestrator.patch_utils import normalize_patch_text
from code_assist.orchestrator.budget import (
    assert_within_daily_budget,
    BudgetExceeded,
    estimate_cost_usd,
    estimate_tokens_from_text,
    record_spend,
)


@dataclass(frozen=True)
class OpenAICompatConfig:
    base_url: str
    api_key: str
    model: str
    temperature: float = 0.0
    max_tokens: int = 1400
    timeout_seconds: int = 120


class OpenAICompatAgent(WorkAgent):
    """
    OpenAI-compatible Chat Completions agent.

    Uses env vars by default:
    - CODE_ASSIST_OPENAI_BASE_URL (default: https://api.openai.com)
    - CODE_ASSIST_OPENAI_API_KEY (required)
    - CODE_ASSIST_OPENAI_MODEL (default: gpt-4o-mini)
    """

    name = "openai_compat"

    def __init__(self, config: OpenAICompatConfig):
        self.config = config

    @classmethod
    def from_env(cls) -> "OpenAICompatAgent":
        enabled = os.environ.get("CODE_ASSIST_OPENAI_ENABLED", "").strip().lower()
        if enabled in {"0", "false", "no", "off"}:
            raise RuntimeError("OpenAI is disabled (set openai.enabled=true in config.yml or CODE_ASSIST_OPENAI_ENABLED=1)")
        base_url = os.environ.get("CODE_ASSIST_OPENAI_BASE_URL", "https://api.openai.com").rstrip("/")
        api_key = os.environ.get("CODE_ASSIST_OPENAI_API_KEY", "")
        if not api_key:
            raise RuntimeError("Missing CODE_ASSIST_OPENAI_API_KEY")
        model = os.environ.get("CODE_ASSIST_OPENAI_MODEL", "gpt-4o-mini")
        temp = float(os.environ.get("CODE_ASSIST_OPENAI_TEMPERATURE", "0"))
        max_tokens = int(os.environ.get("CODE_ASSIST_OPENAI_MAX_TOKENS", "1400"))
        return cls(OpenAICompatConfig(base_url=base_url, api_key=api_key, model=model, temperature=temp, max_tokens=max_tokens))

    @classmethod
    def from_env_or_params(cls, params: dict[str, str]) -> "OpenAICompatAgent":
        """
        Create from params with env fallback.

        Supported params:
        - openai_enabled / enabled (true/false)
        - base_url
        - api_key
        - model
        - temperature
        - max_tokens
        - timeout_seconds
        """
        enabled = (params.get("openai_enabled") or params.get("enabled") or os.environ.get("CODE_ASSIST_OPENAI_ENABLED", "")).strip().lower()
        if enabled in {"0", "false", "no", "off"}:
            raise RuntimeError("OpenAI is disabled (set openai.enabled=true in config.yml or CODE_ASSIST_OPENAI_ENABLED=1)")
        base_url = params.get("base_url") or os.environ.get("CODE_ASSIST_OPENAI_BASE_URL", "https://api.openai.com")
        api_key = params.get("api_key") or os.environ.get("CODE_ASSIST_OPENAI_API_KEY", "")
        if not api_key:
            raise RuntimeError("Missing OpenAI API key (set CODE_ASSIST_OPENAI_API_KEY or pass api_key=...)")
        model = params.get("model") or os.environ.get("CODE_ASSIST_OPENAI_MODEL", "gpt-4o-mini")
        temperature = float(params.get("temperature") or os.environ.get("CODE_ASSIST_OPENAI_TEMPERATURE", "0"))
        max_tokens = int(params.get("max_tokens") or os.environ.get("CODE_ASSIST_OPENAI_MAX_TOKENS", "1400"))
        timeout_seconds = int(params.get("timeout_seconds") or os.environ.get("CODE_ASSIST_OPENAI_TIMEOUT_SECONDS", "120"))
        return cls(
            OpenAICompatConfig(
                base_url=str(base_url).rstrip("/"),
                api_key=api_key,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
            )
        )

    def _kernel_prompt(self) -> str:
        return (
            "You are a Work Agent producing an UNTRUSTED proposal for an Orchestrator.\n"
            "Non-negotiables:\n"
            "- Output MUST be valid JSON ONLY (no markdown).\n"
            "- Include a single unified diff patch as 'patch' that applies with `git apply`.\n"
            "- Do minimal changes.\n"
            "- Do not edit .git/ or .code_assist/.\n"
            "- If unsure, propose the smallest plausible fix.\n"
            "\n"
            "JSON schema:\n"
            "{\n"
            '  "summary": "...",\n'
            '  "files_changed": ["..."],\n'
            '  "risk_level": "low|medium|high",\n'
            '  "how_to_test": ["..."],\n'
            '  "assumptions": ["..."],\n'
            '  "notes": ["..."],\n'
            '  "patch": "diff --git ...\\n..."\n'
            "}\n"
        )

    @property
    def kernel_version(self) -> str:
        # Include model + prompt version.
        return f"openai_compat:{self.config.model}:prompt-v1"

    @property
    def prompt_hash(self) -> str:
        p = self._kernel_prompt().encode("utf-8")
        return hashlib.sha256(p).hexdigest()[:16]

    def _extract_json(self, s: str) -> dict[str, Any]:
        # Kept for backward compatibility; delegate to shared robust extractor.
        return extract_first_json_object(s)

    def _post(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config.api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout_seconds) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            # Provide body if present; OpenAI-compatible APIs often return JSON error payloads.
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
            raise RuntimeError(f"OpenAI-compatible request failed: HTTP {e.code} {e.reason}. Body: {body[:1000]}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(f"OpenAI-compatible request failed: {e}") from e

    def propose_fix(
        self,
        *,
        task_id: str,
        repo_root: Path,
        worktree: Path,
        context_pack_path: Path,
        attempt: int,
    ) -> GeneratedProposal:
        pack_text = Path(context_pack_path).read_text(encoding="utf-8")
        # Budget pre-check (best-effort estimate).
        try:
            db_path = repo_root / ".code_assist" / "db.sqlite3"
            est_in = estimate_tokens_from_text(self._kernel_prompt() + pack_text)
            est_out = int(self.config.max_tokens)
            est_cost = estimate_cost_usd(model=self.config.model, input_tokens=est_in, output_tokens=est_out)
            assert_within_daily_budget(db_path=db_path, additional_usd_estimate=est_cost)
        except BudgetExceeded:
            raise
        except Exception:
            pass
        payload = {
            "model": self.config.model,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
            "messages": [
                {"role": "system", "content": self._kernel_prompt()},
                {
                    "role": "user",
                    "content": (
                        f"task_id={task_id}\n"
                        f"attempt={attempt}\n"
                        f"repo_root={repo_root}\n"
                        f"worktree={worktree}\n"
                        "\n"
                        "Here is the context pack JSON:\n"
                        f"{pack_text}\n"
                    ),
                },
            ],
        }
        url = f"{self.config.base_url}/v1/chat/completions"
        resp = self._post(url, payload)
        # Record spend if usage is available.
        try:
            db_path = repo_root / ".code_assist" / "db.sqlite3"
            usage = resp.get("usage") if isinstance(resp, dict) else None
            if isinstance(usage, dict):
                in_tok = int(usage.get("prompt_tokens") or 0)
                out_tok = int(usage.get("completion_tokens") or 0)
                cost = estimate_cost_usd(model=self.config.model, input_tokens=in_tok, output_tokens=out_tok)
                record_spend(db_path=db_path, provider="openai_compat", model=self.config.model, input_tokens=in_tok, output_tokens=out_tok, cost_usd=cost)
        except Exception:
            pass
        content = extract_chat_completions_content(resp)
        obj = self._extract_json(content)

        patch = obj.get("patch")
        if not isinstance(patch, str) or "diff --git" not in patch:
            raise ValueError("Model JSON missing a valid unified diff under 'patch'")
        patch = normalize_patch_text(patch)

        proposal = Proposal(
            task_id=task_id,
            summary=str(obj.get("summary", "Proposed fix")),
            patch_path="",
            files_changed=list(obj.get("files_changed") or []),
            risk_level=str(obj.get("risk_level", "medium")),
            how_to_test=list(obj.get("how_to_test") or []),
            assumptions=list(obj.get("assumptions") or []),
            notes=list(obj.get("notes") or []),
        )
        return GeneratedProposal(proposal=proposal, patch_text=patch)


