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

    @property
    def kernel_version(self) -> str:
        """Version string for the agent's kernel (model + config)."""
        # Include model_id in version to track which model is being used
        model_id = getattr(self.config, "model_id", "unknown")
        # Extract a short identifier (e.g., "Llama-3.2-3B" from "meta-llama/Llama-3.2-3B-Instruct")
        if "/" in model_id:
            model_id = model_id.split("/")[-1]
        return f"hf_local:{model_id}"

    @property
    def prompt_hash(self) -> str | None:
        """Optional stable fingerprint of the effective prompt/template."""
        # Could compute a hash of the prompt template if we had one
        # For now, return None as the prompt is not versioned separately
        return None

    def __init__(self, config: HFLocalConfig):
        self.config = config
        self._model = None
        self._tokenizer = None
        self._model_loaded = False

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
            "- Include a single *complete* unified diff patch as 'patch' that applies with `git apply`.\n"
            "- Do NOT use placeholders like '...' anywhere in the patch.\n"
            "- Patch paths must be real files in this repo.\n"
            "- Your patch MUST only touch allowed files for the current node (the context pack includes allowed_prefixes).\n"
            "- Do minimal changes.\n"
            "- Do not edit .git/ or .code_assist/.\n"
            "\n"
            "Required JSON keys:\n"
            "- summary (string)\n"
            "- files_changed (array of strings)\n"
            "- risk_level (low|medium|high)\n"
            "- how_to_test (array of strings)\n"
            "- assumptions (array of strings)\n"
            "- notes (array of strings)\n"
            "- patch (string): a COMPLETE unified diff that starts with `diff --git a/... b/...` and includes\n"
            "  `--- a/...` and `+++ b/...` headers.\n"
        )

    def _extract_json(self, s: str) -> dict[str, Any]:
        # Kept for backward compatibility; delegate to shared robust extractor.
        return extract_first_json_object(s)

    def _load_model_and_tokenizer(self):
        """Lazy-load model and tokenizer, caching them for subsequent calls."""
        if self._model_loaded and self._model is not None and self._tokenizer is not None:
            return self._tokenizer, self._model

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

        # Test torch actually works (catches native library symbol errors that occur at runtime)
        try:
            _ = torch.tensor([1.0])
            # Test CUDA availability check which can trigger symbol resolution
            if torch.cuda.is_available():
                _ = torch.cuda.device_count()
        except Exception as e:
            error_msg = str(e)
            if "undefined symbol" in error_msg or "iJIT_NotifyEvent" in error_msg:
                raise RuntimeError(
                    f"torch native library error: {error_msg}\n"
                    "This indicates a corrupted or incompatible torch installation. "
                    "The torch import succeeded but runtime symbol resolution failed.\n"
                    "Try reinstalling torch:\n"
                    "  python -m pip uninstall torch\n"
                    "  python -m pip install torch --index-url https://download.pytorch.org/whl/cpu\n"
                    "Or for CUDA: follow PyTorch's official installation instructions for your platform."
                ) from e
            raise

        try:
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
        except Exception as e:
            error_msg = str(e)
            if "undefined symbol" in error_msg or "iJIT_NotifyEvent" in error_msg:
                raise RuntimeError(
                    f"torch native library error during model loading: {error_msg}\n"
                    "This indicates a corrupted or incompatible torch installation. "
                    "The torch import succeeded but runtime symbol resolution failed.\n"
                    "Try reinstalling torch:\n"
                    "  python -m pip uninstall torch\n"
                    "  python -m pip install torch --index-url https://download.pytorch.org/whl/cpu\n"
                    "Or for CUDA: follow PyTorch's official installation instructions for your platform."
                ) from e
            raise
        except Exception as e:
            error_msg = str(e)
            if "undefined symbol" in error_msg or "iJIT_NotifyEvent" in error_msg:
                raise RuntimeError(
                    f"torch native library error during model loading: {error_msg}\n"
                    "This indicates a corrupted or incompatible torch installation. "
                    "Try reinstalling torch:\n"
                    "  python -m pip uninstall torch\n"
                    "  python -m pip install torch --index-url https://download.pytorch.org/whl/cpu\n"
                    "Or for CUDA: follow PyTorch's official installation instructions for your platform."
                ) from e
            raise

        # Cache for reuse
        self._tokenizer = tokenizer
        self._model = model
        self._model_loaded = True
        return tokenizer, model

    def propose_fix(
        self,
        *,
        task_id: str,
        repo_root: Path,
        worktree: Path,
        context_pack_path: Path,
        attempt: int,
    ) -> GeneratedProposal:
        import torch
        import json
        
        # Load model and tokenizer (cached after first load)
        tokenizer, model = self._load_model_and_tokenizer()

        pack_text = Path(context_pack_path).read_text(encoding="utf-8")
        try:
            pack_obj = json.loads(pack_text)
        except Exception:
            pack_obj = {}
        allowed_prefixes = (
            ((pack_obj.get("node_action_space") or {}).get("allowed_prefixes") or [])
            if isinstance(pack_obj, dict)
            else []
        )
        allowed_prefixes = [p for p in allowed_prefixes if isinstance(p, str) and p]
        user = (
            f"task_id={task_id}\n"
            f"attempt={attempt}\n"
            f"repo_root={repo_root}\n"
            f"worktree={worktree}\n\n"
            f"Allowed prefixes for this node: {allowed_prefixes}\n\n"
            "Here is the context pack JSON:\n"
            f"{pack_text}\n"
        )

        def _run(messages: list[dict[str, str]]) -> str:
            if hasattr(tokenizer, "apply_chat_template"):
                text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
                inputs = tokenizer(text, return_tensors="pt")
            else:
                text = "\n\n".join(m["content"] for m in messages if m.get("content"))
                inputs = tokenizer(text, return_tensors="pt")

            # Handle device placement: when device_map="auto" is used, model.device might not exist
            # or the model might be split across devices. Get device from model parameters.
            if torch.cuda.is_available():
                # Get device from the first parameter - this works for both single device and device_map="auto"
                try:
                    target_device = next(model.parameters()).device
                except (StopIteration, AttributeError):
                    # Fallback: if model has no parameters or device attribute, use default
                    if hasattr(model, "device") and not isinstance(model.device, dict):
                        target_device = model.device
                    else:
                        target_device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
                inputs = {k: v.to(target_device) for k, v in inputs.items()}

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
            return tokenizer.decode(gen[0], skip_special_tokens=True)

        last_error: Exception | None = None
        for retry in range(3):
            messages: list[dict[str, str]] = [
                {"role": "system", "content": self._kernel_prompt()},
                {"role": "user", "content": user},
            ]
            if retry and last_error is not None:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Your previous output was rejected.\n"
                            f"Reason: {last_error}\n\n"
                            "Regenerate VALID JSON ONLY with ALL required fields, especially 'patch'.\n"
                            "- The 'patch' field MUST be a string containing a complete unified diff.\n"
                            "- Do NOT include any placeholder tokens in diff headers.\n"
                            "- Choose real file paths from the repo.\n"
                            "- Only touch files under the allowed prefixes.\n"
                            "- If there are truly no doc changes needed, return an empty patch string \"\" and explain in notes.\n"
                        ),
                    }
                )
            try:
                out = _run(messages)
                obj = self._extract_json(out)
                patch = obj.get("patch")
                if not isinstance(patch, str):
                    keys = list(obj.keys()) if isinstance(obj, dict) else []
                    raise ValueError(
                        f"Model JSON missing required 'patch' field (must be a string). "
                        f"Found keys: {keys if keys else 'none'}"
                    )
                patch = normalize_patch_text(patch)
                # Allow explicit no-op.
                if patch.strip() == "":
                    raise ValueError("Model returned an empty patch")

                # Guard against placeholder diffs like `diff --git...` / `...` which `git apply` will reject.
                if "diff --git..." in patch or any(line.strip() == "..." for line in patch.splitlines()):
                    raise ValueError("Model returned a placeholder diff; patch must be complete and contain no '...'")
                # Guard against placeholder tokens in patch headers (but allow '<'/'>' in file content).
                header_lines = [
                    line
                    for line in patch.splitlines()
                    if line.startswith("diff --git ") or line.startswith("--- ") or line.startswith("+++ ")
                ]
                if any("<" in line or ">" in line for line in header_lines):
                    raise ValueError("Model returned placeholder tokens in diff headers; patch must use real paths")
                lines = patch.splitlines()
                has_diff_header = any(line.startswith("diff --git a/") and " b/" in line for line in lines)
                has_minus_header = any(line.startswith("--- a/") for line in lines)
                has_plus_header = any(line.startswith("+++ b/") for line in lines)
                if not (has_diff_header and has_minus_header and has_plus_header):
                    raise ValueError(
                        "Model JSON missing a complete `git apply` unified diff under 'patch' "
                        "(must include `diff --git a/... b/...`, `--- a/...`, and `+++ b/...` headers)"
                    )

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
            except Exception as e:
                last_error = e
                continue

        # If all retries failed, surface the last error (or a generic failure).
        raise RuntimeError(f"hf_local failed to produce a valid patch after retries: {last_error}") from last_error


