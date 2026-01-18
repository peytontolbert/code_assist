from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_assist.agents.plan_base import GeneratedPlan, PlanAgent
from code_assist.orchestrator.models import TaskPlan
from code_assist.orchestrator.budget import (
    assert_within_daily_budget,
    BudgetExceeded,
    estimate_cost_usd,
    estimate_tokens_from_text,
    record_spend,
)


@dataclass(frozen=True)
class OpenAICompatPlannerConfig:
    base_url: str
    api_key: str
    model: str
    temperature: float = 0.0
    max_tokens: int = 1600
    timeout_seconds: int = 120


class OpenAICompatPlannerAgent(PlanAgent):
    """
    OpenAI-compatible Chat Completions planner agent.

    Env vars by default:
    - CODE_ASSIST_OPENAI_BASE_URL (default: https://api.openai.com)
    - CODE_ASSIST_OPENAI_API_KEY (required)
    - CODE_ASSIST_OPENAI_MODEL (default: gpt-4o-mini)
    """

    name = "openai_compat_planner"

    def __init__(self, config: OpenAICompatPlannerConfig):
        self.config = config

    @classmethod
    def from_env_or_params(cls, params: dict[str, str]) -> "OpenAICompatPlannerAgent":
        enabled = (params.get("openai_enabled") or params.get("enabled") or os.environ.get("CODE_ASSIST_OPENAI_ENABLED", "")).strip().lower()
        if enabled in {"0", "false", "no", "off"}:
            raise RuntimeError("OpenAI is disabled (set openai.enabled=true in config.yml or CODE_ASSIST_OPENAI_ENABLED=1)")
        base_url = params.get("base_url") or os.environ.get("CODE_ASSIST_OPENAI_BASE_URL", "https://api.openai.com")
        api_key = params.get("api_key") or os.environ.get("CODE_ASSIST_OPENAI_API_KEY", "")
        if not api_key:
            raise RuntimeError("Missing OpenAI API key (set CODE_ASSIST_OPENAI_API_KEY or pass api_key=...)")
        model = params.get("model") or os.environ.get("CODE_ASSIST_OPENAI_MODEL", "gpt-4o-mini")
        temperature = float(params.get("temperature") or os.environ.get("CODE_ASSIST_OPENAI_TEMPERATURE", "0"))
        max_tokens = int(params.get("max_tokens") or os.environ.get("CODE_ASSIST_OPENAI_MAX_TOKENS", "1600"))
        timeout_seconds = int(params.get("timeout_seconds") or os.environ.get("CODE_ASSIST_OPENAI_TIMEOUT_SECONDS", "120"))
        return cls(
            OpenAICompatPlannerConfig(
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
            "You are a Planner Agent producing an UNTRUSTED multi-step plan (a DAG) for an Orchestrator.\n"
            "Non-negotiables:\n"
            "- Output MUST be valid JSON ONLY (no markdown).\n"
            "- Produce a small DAG with explicit dependencies.\n"
            "- Each node MUST include: node_id, title, objective, depends_on, verify_profile, budget.\n"
            "- budget MUST include: max_repairs, candidates_per_attempt, agent, agent_params.\n"
            "- Use verify_profile names as provided; default to the given verify_profile.\n"
            "\n"
            "JSON schema (TaskPlan v1):\n"
            "{\n"
            '  "version": 1,\n'
            '  "task_id": "T-0001",\n'
            '  "nodes": [\n'
            "    {\n"
            '      "node_id": "string",\n'
            '      "title": "string",\n'
            '      "objective": "string",\n'
            '      "depends_on": ["node_id", "..."],\n'
            '      "verify_profile": "default",\n'
            '      "budget": {\n'
            '        "max_repairs": 5,\n'
            '        "candidates_per_attempt": 1,\n'
            '        "agent": null,\n'
            '        "agent_params": {}\n'
            "      },\n"
            '      "acceptance_criteria": ["..."]\n'
            "    }\n"
            "  ],\n"
            '  "notes": ["..."]\n'
            "}\n"
        )

    def _extract_json(self, s: str) -> dict[str, Any]:
        s = s.strip()
        if s.startswith("{") and s.endswith("}"):
            return json.loads(s)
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

    def propose_plan(
        self,
        *,
        task_id: str,
        repo_root: Path,
        objective: str,
        task_type: str,
        verify_profile: str,
        max_repairs: int,
    ) -> GeneratedPlan:
        # Budget pre-check (best-effort estimate).
        try:
            db_path = repo_root / ".code_assist" / "db.sqlite3"
            est_in = estimate_tokens_from_text(self._kernel_prompt() + objective)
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
                        f"repo_root={repo_root}\n"
                        f"task_type={task_type}\n"
                        f"verify_profile={verify_profile}\n"
                        f"max_repairs={max_repairs}\n"
                        "\n"
                        f"Objective:\n{objective}\n"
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
        content = resp["choices"][0]["message"]["content"]
        obj = self._extract_json(content)
        plan = TaskPlan.model_validate(obj)
        # Ensure the planner didn't mismatch task_id.
        plan.task_id = task_id
        return GeneratedPlan(plan=plan)


