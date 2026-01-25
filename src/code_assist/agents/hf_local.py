from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

from code_assist.agents.base import GeneratedProposal, WorkAgent
from code_assist.agents.openai_compat_common import extract_first_json_object
from code_assist.orchestrator.models import Proposal
from code_assist.orchestrator.patch_utils import normalize_patch_text


@dataclass(frozen=True)
class HFLocalConfig:
    model_id: str
    cache_dir: str
    local_files_only: bool = True
    device: str | None = None  # "cpu" | "cuda" | "auto"
    max_new_tokens: int = 512
    temperature: float = 0.2
    # Restrict which physical GPUs torch can see (e.g. "0,1"). If unset, defaults to
    # CODE_ASSIST_CUDA_VISIBLE_DEVICES or "0,1".
    cuda_visible_devices: str | None = None


class HFLocalAgent(WorkAgent):
    """
    Local HuggingFace/transformers agent (compute-aware, best-effort).

    This intentionally lazy-imports torch/transformers so the core package works without HF deps.
    """

    name = "hf_local"

    def __init__(self, config: HFLocalConfig):
        self.config = config

    @classmethod
    def from_params(cls, params: dict[str, str]) -> "HFLocalAgent":
        # Defaults are handled in orchestrator config; params can override.
        model_id = str(params.get("model_id") or params.get("hf_model_id") or "meta-llama/Llama-3.2-3B-Instruct")
        cache_dir = str(params.get("cache_dir") or params.get("hf_cache_dir") or "/data/checkpoints")
        local_files_only = str(params.get("local_files_only") or "true").lower() in {"1", "true", "yes", "y"}
        if "hf_local_files_only" in params:
            local_files_only = str(params.get("hf_local_files_only") or "true").lower() in {"1", "true", "yes", "y"}
        device = params.get("device") or params.get("hf_device")
        max_new_tokens = int(params.get("max_new_tokens") or params.get("hf_max_new_tokens") or 512)
        # Prefer HF-specific temperature (the orchestrator base params also carry OpenAI's "temperature",
        # which may be 0.0 and is incompatible with sampling-based generation).
        temperature = float(params.get("hf_temperature") or params.get("temperature") or 0.2)
        cuda_visible_devices = (
            str(params.get("cuda_visible_devices") or params.get("hf_cuda_visible_devices") or "").strip() or None
        )
        return cls(
            HFLocalConfig(
                model_id=model_id,
                cache_dir=cache_dir,
                local_files_only=local_files_only,
                device=device,
                max_new_tokens=max_new_tokens,
                temperature=temperature,
                cuda_visible_devices=cuda_visible_devices,
            )
        )

    def _apply_cuda_visible_devices(self) -> None:
        # Must be set before torch initializes CUDA to reliably take effect.
        val = (self.config.cuda_visible_devices or os.environ.get("CODE_ASSIST_CUDA_VISIBLE_DEVICES") or "0,1").strip()
        if val:
            os.environ["CUDA_VISIBLE_DEVICES"] = val

    def _kernel_prompt(self) -> str:
        return (
            "You are a Work Agent producing an UNTRUSTED proposal for an Orchestrator.\n"
            "Non-negotiables:\n"
            "- Output MUST be valid JSON ONLY (no markdown).\n"
            "- Include a single unified diff patch as 'patch' that applies with `git apply`.\n"
            "- Do minimal changes.\n"
            "- Do not edit .git/ or .code_assist/.\n"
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
        # Kept for backward compatibility; delegate to shared robust extractor.
        return extract_first_json_object(s)

    def propose_fix(
        self,
        *,
        task_id: str,
        repo_root: Path,
        worktree: Path,
        context_pack_path: Path,
        attempt: int,
    ) -> GeneratedProposal:
        self._apply_cuda_visible_devices()
        try:
            import torch
            from transformers import AutoModelForCausalLM, AutoTokenizer
        except Exception as e:
            raise RuntimeError(
                "hf_local requires optional deps: transformers + torch. "
                "Install into your dedicated code-assist runtime env with "
                "`python -m pip install -e '.[hf]'` (repo) or `python -m pip install 'code-assist[hf]'` (package). "
                "For CUDA/GPU builds, install torch following PyTorch's instructions for your platform."
            ) from e

        pack_text = Path(context_pack_path).read_text(encoding="utf-8")
        user = (
            f"task_id={task_id}\n"
            f"attempt={attempt}\n"
            f"repo_root={repo_root}\n"
            f"worktree={worktree}\n\n"
            "Here is the context pack JSON:\n"
            f"{pack_text}\n"
        )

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
            torch_dtype=torch.float16 if torch.cuda.is_available() else None,
            device_map="auto" if torch.cuda.is_available() else None,
        )

        messages = [
            {"role": "system", "content": self._kernel_prompt()},
            {"role": "user", "content": user},
        ]

        if hasattr(tokenizer, "apply_chat_template"):
            text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            inputs = tokenizer(text, return_tensors="pt")
        else:
            text = self._kernel_prompt() + "\n\n" + user
            inputs = tokenizer(text, return_tensors="pt")

        if torch.cuda.is_available():
            inputs = {k: v.to(model.device) for k, v in inputs.items()}

        temp = float(self.config.temperature)
        gen_kwargs: dict[str, Any] = {"max_new_tokens": int(self.config.max_new_tokens)}
        # transformers requires temperature>0 when sampling; when temp<=0, switch to greedy decoding.
        if temp > 0.0:
            gen_kwargs["do_sample"] = True
            gen_kwargs["temperature"] = temp
        else:
            gen_kwargs["do_sample"] = False
            # Some models ship generation_config with temperature=0.0; keep a safe positive value even for greedy.
            # NOTE: We still prefer greedy decoding in this branch (do_sample=False).
            gen_kwargs["temperature"] = 1.0

        def _force_greedy_kwargs() -> dict[str, Any]:
            # Be extra defensive: some transformers versions validate temperature even when a model's own
            # generation_config is inconsistent. Force a consistent greedy configuration.
            try:
                if hasattr(model, "generation_config") and model.generation_config is not None:
                    setattr(model.generation_config, "do_sample", False)
                    setattr(model.generation_config, "temperature", 1.0)
            except Exception:
                pass
            return {"max_new_tokens": int(self.config.max_new_tokens), "do_sample": False, "temperature": 1.0}

        try:
            gen = model.generate(**inputs, **gen_kwargs)
        except Exception as e:
            msg = str(e)
            # Common HF error when temperature=0.0 is combined with sampling (often via model generation_config).
            if "temperature" in msg and "do_sample" in msg and "greedy" in msg:
                gen = model.generate(**inputs, **_force_greedy_kwargs())
            else:
                raise
        out = tokenizer.decode(gen[0], skip_special_tokens=True)
        obj = self._extract_json(out)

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


