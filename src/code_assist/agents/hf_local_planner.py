from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

from code_assist.agents.openai_compat_common import extract_first_json_object
from code_assist.agents.plan_base import GeneratedPlan, GeneratedPlanningSearch, PlanAgent
from code_assist.orchestrator.models import TaskPlan


@dataclass(frozen=True)
class HFLocalPlannerConfig:
    model_id: str
    cache_dir: str
    local_files_only: bool = True
    device: str | None = None  # "cpu" | "cuda" | "auto"
    max_new_tokens: int = 900
    temperature: float = 0.2
    # Restrict which physical GPUs torch can see (e.g. "0,1"). If unset, defaults to
    # CODE_ASSIST_CUDA_VISIBLE_DEVICES or "0,1".
    cuda_visible_devices: str | None = None
    # Optional PlanLint feedback JSON to guide plan repair retries (provided by orchestrator).
    plan_feedback_json: str | None = None


class HFLocalPlannerAgent(PlanAgent):
    """
    Local HuggingFace/transformers planner agent.

    This is the planner analogue of `hf_local` (work agent):
    - outputs JSON only (TaskPlan v1)
    - lazy-imports torch/transformers so core package works without HF deps
    """

    name = "hf_local_planner"

    def __init__(self, config: HFLocalPlannerConfig):
        self.config = config

    @classmethod
    def from_params(cls, params: dict[str, str]) -> "HFLocalPlannerAgent":
        model_id = str(params.get("model_id") or params.get("hf_model_id") or "meta-llama/Llama-3.2-3B-Instruct")
        cache_dir = str(params.get("cache_dir") or params.get("hf_cache_dir") or "/data/checkpoints")
        local_files_only = str(params.get("local_files_only") or "true").lower() in {"1", "true", "yes", "y"}
        if "hf_local_files_only" in params:
            local_files_only = str(params.get("hf_local_files_only") or "true").lower() in {"1", "true", "yes", "y"}
        device = params.get("device") or params.get("hf_device")
        max_new_tokens = int(params.get("max_new_tokens") or params.get("hf_max_new_tokens") or 900)
        temperature = float(params.get("hf_temperature") or params.get("temperature") or 0.2)
        feedback = (params.get("plan_feedback_json") or "").strip() or None
        cuda_visible_devices = (
            str(params.get("cuda_visible_devices") or params.get("hf_cuda_visible_devices") or "").strip() or None
        )
        return cls(
            HFLocalPlannerConfig(
                model_id=model_id,
                cache_dir=cache_dir,
                local_files_only=local_files_only,
                device=device,
                max_new_tokens=max_new_tokens,
                temperature=temperature,
                cuda_visible_devices=cuda_visible_devices,
                plan_feedback_json=feedback,
            )
        )

    def _kernel_prompt(self) -> str:
        return (
            "You are a Planner Agent producing an UNTRUSTED multi-step plan (a DAG) for an Orchestrator.\n"
            "Non-negotiables:\n"
            "- Output MUST be valid JSON ONLY (no markdown).\n"
            "- Produce a small DAG with explicit dependencies.\n"
            "- Each node MUST include: node_id, title, objective, depends_on, verify_profile, budget, acceptance_criteria.\n"
            "- budget MUST include: max_repairs, candidates_per_attempt, agent, agent_params.\n"
            "- For bugfix/feature tasks: include allowed_prefixes per node to constrain edits.\n"
            "- Objectives must be concrete and scoped; avoid vague placeholders.\n"
            "- depends_on MUST ONLY reference node_id values that exist in this plan.\n"
            "- NEVER use literal placeholders like \"string\", \"node_id\", or \"...\" in the actual plan.\n"
            "\n"
            "JSON schema (TaskPlan v1):\n"
            "{\n"
            '  "version": 1,\n'
            '  "task_id": "T-0001",\n'
            '  "nodes": [\n'
            "    {\n"
            '      "node_id": "retrieve",\n'
            '      "title": "Gather context",\n'
            '      "objective": "Review signals and locate relevant code/docs",\n'
            '      "depends_on": [],\n'
            '      "verify_profile": "no_gates",\n'
            '      "allowed_prefixes": [],\n'
            '      "budget": {\n'
            '        "max_repairs": 0,\n'
            '        "candidates_per_attempt": 1,\n'
            '        "agent": null,\n'
            '        "agent_params": {}\n'
            "      },\n"
            '      "acceptance_criteria": ["Context gathered; ready to implement."]\n'
            "    },\n"
            "    {\n"
            '      "node_id": "implement",\n'
            '      "title": "Implement objective",\n'
            '      "objective": "Make the requested changes",\n'
            '      "depends_on": ["retrieve"],\n'
            '      "verify_profile": "default",\n'
            '      "allowed_prefixes": ["docs/", "README.md"],\n'
            '      "budget": {\n'
            '        "max_repairs": 3,\n'
            '        "candidates_per_attempt": 1,\n'
            '        "agent": null,\n'
            '        "agent_params": {}\n'
            "      },\n"
            '      "acceptance_criteria": ["All verification gates pass for the chosen verify_profile."]\n'
            "    },\n"
            "    {\n"
            '      "node_id": "finalize",\n'
            '      "title": "Finalize",\n'
            '      "objective": "Re-run verification and ensure clean state for promotion",\n'
            '      "depends_on": ["implement"],\n'
            '      "verify_profile": "default",\n'
            '      "allowed_prefixes": [],\n'
            '      "budget": {\n'
            '        "max_repairs": 0,\n'
            '        "candidates_per_attempt": 1,\n'
            '        "agent": null,\n'
            '        "agent_params": {}\n'
            "      },\n"
            '      "acceptance_criteria": ["No remaining failing gates."]\n'
            "    }\n"
            "  ],\n"
            '  "notes": ["..."]\n'
            "}\n"
        )

    def _search_prompt(self) -> str:
        return (
            "You are a Planner Agent producing a READ-ONLY search request for an Orchestrator.\n"
            "Goal: propose a few high-signal repo searches that would ground a better plan.\n"
            "Non-negotiables:\n"
            "- Output MUST be valid JSON ONLY (no markdown).\n"
            "- Output schema:\n"
            "{\n"
            '  "patterns": ["literal or regex patterns, short"],\n'
            '  "notes": ["optional rationale"]\n'
            "}\n"
            "Rules:\n"
            "- Prefer 3-8 patterns.\n"
            "- Use concrete tokens: function/class names, filenames, config keys.\n"
            "- Avoid overly broad patterns like '.' or 'TODO'.\n"
        )

    def _extract_json(self, s: str) -> dict[str, Any]:
        return extract_first_json_object(s)

    def _is_cuda_oom(self, e: BaseException) -> bool:
        msg = str(e).lower()
        return ("cuda out of memory" in msg) or ("cublas" in msg and "alloc" in msg) or ("out of memory" in msg and "cuda" in msg)

    def _generate_json(self, *, tokenizer, model, system: str, user: str, max_new_tokens: int | None = None) -> dict[str, Any]:
        # Mirror `HFLocalAgent` behavior: use chat template if available.
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        if hasattr(tokenizer, "apply_chat_template"):
            text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            inputs = tokenizer(text, return_tensors="pt")
        else:
            text = system + "\n\n" + user
            inputs = tokenizer(text, return_tensors="pt")

        # Move inputs to device if needed.
        try:
            import torch  # type: ignore

            if torch.cuda.is_available():
                inputs = {k: v.to(model.device) for k, v in inputs.items()}
        except Exception:
            pass

        temp = float(self.config.temperature)
        mnt = int(max_new_tokens if max_new_tokens is not None else self.config.max_new_tokens)
        gen_kwargs: dict[str, Any] = {"max_new_tokens": mnt}
        if temp > 0.0:
            gen_kwargs["do_sample"] = True
            gen_kwargs["temperature"] = temp
        else:
            gen_kwargs["do_sample"] = False
            gen_kwargs["temperature"] = 1.0

        def _force_greedy_kwargs() -> dict[str, Any]:
            try:
                if hasattr(model, "generation_config") and model.generation_config is not None:
                    setattr(model.generation_config, "do_sample", False)
                    setattr(model.generation_config, "temperature", 1.0)
            except Exception:
                pass
            return {"max_new_tokens": mnt, "do_sample": False, "temperature": 1.0}

        try:
            gen = model.generate(**inputs, **gen_kwargs)
        except Exception as e:
            msg = str(e)
            if "temperature" in msg and "do_sample" in msg and "greedy" in msg:
                gen = model.generate(**inputs, **_force_greedy_kwargs())
            else:
                raise
        out = tokenizer.decode(gen[0], skip_special_tokens=True)
        return self._extract_json(out)

    def _load_model(self, *, device_override: str | None = None):
        # Must be set before torch initializes CUDA to reliably take effect.
        val = (self.config.cuda_visible_devices or os.environ.get("CODE_ASSIST_CUDA_VISIBLE_DEVICES") or "0,1").strip()
        if val:
            os.environ["CUDA_VISIBLE_DEVICES"] = val
        try:
            import torch  # type: ignore
            from transformers import AutoModelForCausalLM, AutoTokenizer  # type: ignore
        except Exception as e:
            raise RuntimeError(
                "hf_local_planner requires optional deps: transformers + torch. "
                "Install into your dedicated code-assist runtime env with "
                "`python -m pip install -e '.[hf]'` (repo) or `python -m pip install 'code-assist[hf]'` (package). "
                "For CUDA/GPU builds, install torch following PyTorch's instructions for your platform."
            ) from e

        cfg_device = (device_override or self.config.device or "auto").strip().lower()
        use_cuda = torch.cuda.is_available() and cfg_device in {"auto", "cuda"}

        tokenizer = AutoTokenizer.from_pretrained(
            self.config.model_id,
            cache_dir=self.config.cache_dir,
            local_files_only=self.config.local_files_only,
            use_fast=True,
        )
        model = AutoModelForCausalLM.from_pretrained(
            self.config.model_id,
            cache_dir=self.config.cache_dir,
            local_files_only=self.config.local_files_only,
            torch_dtype=torch.float16 if use_cuda else None,
            device_map="auto" if use_cuda else None,
        )
        return tokenizer, model

    def propose_plan(
        self,
        *,
        task_id: str,
        repo_root: Path,
        objective: str,
        task_type: str,
        verify_profile: str,
        max_repairs: int,
        planning_context_pack_path: Path | None = None,
    ) -> GeneratedPlan:
        pack_text = ""
        try:
            if planning_context_pack_path is not None and Path(planning_context_pack_path).exists():
                pack_text = Path(planning_context_pack_path).read_text(encoding="utf-8", errors="replace")
        except Exception:
            pack_text = ""

        feedback = (self.config.plan_feedback_json or "").strip()
        feedback_block = f"\nPlanLint feedback (must fix):\n{feedback}\n" if feedback else ""

        user = (
            f"task_id={task_id}\n"
            f"repo_root={repo_root}\n"
            f"task_type={task_type}\n"
            f"verify_profile={verify_profile}\n"
            f"max_repairs={max_repairs}\n"
            f"planning_context_pack_path={str(planning_context_pack_path) if planning_context_pack_path is not None else ''}\n"
            f"{feedback_block}\n"
            "Planning context pack JSON (repo map / docs / manifests / retrieval snippets):\n"
            f"{pack_text}\n\n"
            f"Objective:\n{objective}\n"
        )

        tokenizer, model = self._load_model()
        try:
            obj = self._generate_json(tokenizer=tokenizer, model=model, system=self._kernel_prompt(), user=user)
        except Exception as e:
            # Reliability: if GPU planning OOMs, retry once on CPU automatically.
            if self._is_cuda_oom(e):
                try:
                    import torch  # type: ignore

                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception:
                    pass
                tokenizer2, model2 = self._load_model(device_override="cpu")
                # Reduce token budget on CPU retry to keep turnaround bounded.
                prev = int(self.config.max_new_tokens)
                obj = self._generate_json(
                    tokenizer=tokenizer2,
                    model=model2,
                    system=self._kernel_prompt(),
                    user=user,
                    max_new_tokens=min(prev, 450),
                )
            else:
                raise
        plan = TaskPlan.model_validate(obj)
        plan.task_id = task_id
        return GeneratedPlan(plan=plan)

    def propose_planning_search(
        self,
        *,
        task_id: str,
        repo_root: Path,
        objective: str,
        task_type: str,
        verify_profile: str,
        max_repairs: int,
        planning_context_pack_path: Path | None = None,
    ) -> GeneratedPlanningSearch:
        pack_text = ""
        try:
            if planning_context_pack_path is not None and Path(planning_context_pack_path).exists():
                pack_text = Path(planning_context_pack_path).read_text(encoding="utf-8", errors="replace")
        except Exception:
            pack_text = ""

        user = (
            f"task_id={task_id}\n"
            f"repo_root={repo_root}\n"
            f"task_type={task_type}\n"
            f"verify_profile={verify_profile}\n"
            f"max_repairs={max_repairs}\n"
            f"planning_context_pack_path={str(planning_context_pack_path) if planning_context_pack_path is not None else ''}\n\n"
            "Planning context pack JSON:\n"
            f"{pack_text}\n\n"
            f"Objective:\n{objective}\n"
        )

        tokenizer, model = self._load_model()
        obj = self._generate_json(tokenizer=tokenizer, model=model, system=self._search_prompt(), user=user)
        pats = obj.get("patterns")
        if not isinstance(pats, list):
            return GeneratedPlanningSearch(patterns=[])
        out: list[str] = []
        for p in pats:
            if isinstance(p, str):
                s = p.strip()
                if s:
                    out.append(s[:200])
        return GeneratedPlanningSearch(patterns=out)


