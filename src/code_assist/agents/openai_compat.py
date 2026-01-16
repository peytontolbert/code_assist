from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_assist.agents.base import GeneratedProposal, WorkAgent
from code_assist.orchestrator.models import Proposal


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
        - base_url
        - api_key
        - model
        - temperature
        - max_tokens
        - timeout_seconds
        """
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

    def _extract_json(self, s: str) -> dict[str, Any]:
        s = s.strip()
        if s.startswith("{") and s.endswith("}"):
            return json.loads(s)
        # Try to salvage first JSON object in text.
        m = re.search(r"\{[\s\S]*\}", s)
        if not m:
            raise ValueError("Model response did not contain a JSON object")
        return json.loads(m.group(0))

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
        with urllib.request.urlopen(req, timeout=self.config.timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8"))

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
        content = resp["choices"][0]["message"]["content"]
        obj = self._extract_json(content)

        patch = obj.get("patch")
        if not isinstance(patch, str) or "diff --git" not in patch:
            raise ValueError("Model JSON missing a valid unified diff under 'patch'")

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


