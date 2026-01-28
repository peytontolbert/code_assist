from __future__ import annotations

from dataclasses import dataclass
import hashlib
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
    context_chunk_chars: int = 8000
    context_chunk_tokens: int = 0
    # Restrict which physical GPUs torch can see (e.g. "0,1"). If unset, defaults to
    # CODE_ASSIST_CUDA_VISIBLE_DEVICES or "0,1".
    cuda_visible_devices: str | None = None
    require_cuda: bool = False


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
        context_chunk_chars = int(params.get("context_chunk_chars") or params.get("hf_context_chunk_chars") or 8000)
        context_chunk_tokens = int(params.get("context_chunk_tokens") or params.get("hf_context_chunk_tokens") or 0)
        cuda_visible_devices = (
            str(params.get("cuda_visible_devices") or params.get("hf_cuda_visible_devices") or "").strip() or None
        )
        require_cuda = str(params.get("require_cuda") or params.get("hf_require_cuda") or "false").lower() in {"1", "true", "yes", "y"}
        return cls(
            HFLocalConfig(
                model_id=model_id,
                cache_dir=cache_dir,
                local_files_only=local_files_only,
                device=device,
                max_new_tokens=max_new_tokens,
                temperature=temperature,
                context_chunk_chars=context_chunk_chars,
                context_chunk_tokens=context_chunk_tokens,
                cuda_visible_devices=cuda_visible_devices,
                require_cuda=require_cuda,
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

    def _chunk_text_char(self, text: str) -> list[str]:
        chunk_size = max(1000, int(self.config.context_chunk_chars))
        if not text:
            return []
        if len(text) <= chunk_size:
            return [text]
        chunks: list[str] = []
        buf: list[str] = []
        buf_len = 0
        for line in text.splitlines(keepends=True):
            if len(line) > chunk_size:
                # Flush current buffer first to preserve ordering.
                if buf:
                    chunks.append("".join(buf))
                    buf = []
                    buf_len = 0
                # Split oversized line into chunk-sized slices.
                for i in range(0, len(line), chunk_size):
                    chunks.append(line[i : i + chunk_size])
                continue
            if buf_len + len(line) > chunk_size and buf:
                chunks.append("".join(buf))
                buf = []
                buf_len = 0
            buf.append(line)
            buf_len += len(line)
        if buf:
            chunks.append("".join(buf))
        return chunks

    def _chunk_text(self, text: str, *, tokenizer: Any | None = None) -> tuple[list[str], str]:
        token_chunk_limit = int(getattr(self.config, "context_chunk_tokens", 0) or 0)
        if tokenizer is not None and token_chunk_limit > 0:
            try:
                max_len = int(getattr(tokenizer, "model_max_length", 0) or 0)
            except Exception:
                max_len = 0
            # Keep a safety margin for system/user framing and JSON parsing.
            if max_len and max_len < 1_000_000:
                if max_len <= 512:
                    token_chunk_limit = min(token_chunk_limit, max_len)
                else:
                    token_chunk_limit = min(token_chunk_limit, max(256, max_len - 512))
            if token_chunk_limit <= 0:
                return self._chunk_text_char(text), "char"
            try:
                token_ids = tokenizer.encode(text, add_special_tokens=False)
            except Exception:
                token_ids = []
            if not token_ids:
                return self._chunk_text_char(text), "char"
            if len(token_ids) <= token_chunk_limit:
                return [text], "token"
            chunks: list[str] = []
            for i in range(0, len(token_ids), token_chunk_limit):
                piece = tokenizer.decode(token_ids[i : i + token_chunk_limit], skip_special_tokens=True)
                chunks.append(piece)
            # Integrity check: if decode/concat diverges, fall back to char chunking.
            if "".join(chunks) != text:
                return self._chunk_text_char(text), "char"
            return chunks, "token"
        return self._chunk_text_char(text), "char"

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
        if bool(self.config.require_cuda) and not torch.cuda.is_available():
            raise RuntimeError("hf_local requires CUDA but torch.cuda.is_available() is False")

        try:
            tokenizer = AutoTokenizer.from_pretrained(
                self.config.model_id,
                cache_dir=self.config.cache_dir,
                local_files_only=self.config.local_files_only,
                use_fast=True,
            )
            cfg_device = (self.config.device or "auto").strip().lower()
            wants_cuda = cfg_device in {"auto", "cuda"} or cfg_device.startswith("cuda")
            use_cuda = torch.cuda.is_available() and wants_cuda
            device_map = None
            if use_cuda:
                device_map = "auto" if cfg_device in {"auto", "cuda"} else {"": cfg_device}
            model = AutoModelForCausalLM.from_pretrained(
                self.config.model_id,
                cache_dir=self.config.cache_dir,
                local_files_only=self.config.local_files_only,
                torch_dtype=torch.float16 if use_cuda else None,
                device_map=device_map if use_cuda else None,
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

        pack_text = Path(context_pack_path).read_text(encoding="utf-8", errors="replace")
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
        context_chunks, chunking_mode = self._chunk_text(pack_text, tokenizer=tokenizer)
        context_hash = hashlib.sha256(pack_text.encode("utf-8")).hexdigest()
        total_chunks = len(context_chunks)
        user = (
            f"task_id={task_id}\n"
            f"attempt={attempt}\n"
            f"repo_root={repo_root}\n"
            f"worktree={worktree}\n\n"
            f"Allowed prefixes for this node: {allowed_prefixes}\n\n"
            "Context pack JSON is provided in chunked form below. Treat all chunks as a single document.\n"
            f"Context metadata: chars={len(pack_text)}, sha256={context_hash}, "
            f"chunk_chars={int(self.config.context_chunk_chars)}, chunk_tokens={int(self.config.context_chunk_tokens)}, "
            f"total_chunks={total_chunks}, chunking={chunking_mode}\n"
        )

        def _run(messages: list[dict[str, str]]) -> str:
            if hasattr(tokenizer, "apply_chat_template"):
                text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
                inputs = tokenizer(text, return_tensors="pt")
            else:
                text = "\n\n".join(m["content"] for m in messages if m.get("content"))
                inputs = tokenizer(text, return_tensors="pt")

            # Fail fast if the prompt would exceed model context length.
            try:
                max_len = int(getattr(tokenizer, "model_max_length", 0) or 0)
            except Exception:
                max_len = 0
            try:
                input_len = int(inputs.get("input_ids").shape[-1])  # type: ignore[union-attr]
            except Exception:
                input_len = 0
            if max_len and max_len < 1_000_000:
                total_needed = input_len + int(self.config.max_new_tokens)
                if total_needed > max_len:
                    raise RuntimeError(
                        "hf_local prompt exceeds model context window. "
                        f"input_tokens={input_len} max_new_tokens={int(self.config.max_new_tokens)} "
                        f"total={total_needed} model_max_length={max_len}. "
                        "Reduce context pack size (domain_knowledge/world_model bounds), or use a larger-context model."
                    )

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
            messages: list[dict[str, str]] = [{"role": "system", "content": self._kernel_prompt()}]
            messages.append({"role": "user", "content": user})
            if context_chunks:
                total_chunks = len(context_chunks)
                for idx, chunk in enumerate(context_chunks, start=1):
                    messages.append(
                        {
                            "role": "user",
                            "content": f"[Context chunk {idx}/{total_chunks}]\n{chunk}",
                        }
                    )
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
