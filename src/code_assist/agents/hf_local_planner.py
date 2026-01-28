from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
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
    context_chunk_chars: int = 8000
    context_chunk_tokens: int = 0
    # Restrict which physical GPUs torch can see (e.g. "0,1"). If unset, defaults to
    # CODE_ASSIST_CUDA_VISIBLE_DEVICES or "0,1".
    cuda_visible_devices: str | None = None
    # Optional PlanLint feedback JSON to guide plan repair retries (provided by orchestrator).
    plan_feedback_json: str | None = None
    require_cuda: bool = False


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
        context_chunk_chars = int(params.get("context_chunk_chars") or params.get("hf_context_chunk_chars") or 8000)
        context_chunk_tokens = int(params.get("context_chunk_tokens") or params.get("hf_context_chunk_tokens") or 0)
        cuda_visible_devices = (
            str(params.get("cuda_visible_devices") or params.get("hf_cuda_visible_devices") or "").strip() or None
        )
        require_cuda = str(params.get("require_cuda") or params.get("hf_require_cuda") or "false").lower() in {"1", "true", "yes", "y"}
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
                context_chunk_chars=context_chunk_chars,
                context_chunk_tokens=context_chunk_tokens,
                require_cuda=require_cuda,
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
            "- NOTE: allowed_prefixes (if needed) will be derived by the Contract Compiler from node objectives/contracts.\n"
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
                if buf:
                    chunks.append("".join(buf))
                    buf = []
                    buf_len = 0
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
            if "".join(chunks) != text:
                return self._chunk_text_char(text), "char"
            return chunks, "token"
        return self._chunk_text_char(text), "char"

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

        # Fail fast if the prompt would exceed model context length.
        try:
            max_len = int(getattr(tokenizer, "model_max_length", 0) or 0)
        except Exception:
            max_len = 0
        try:
            input_len = int(inputs.get("input_ids").shape[-1])  # type: ignore[union-attr]
        except Exception:
            input_len = 0

        # Move inputs to device if needed.
        try:
            import torch  # type: ignore

            if torch.cuda.is_available():
                inputs = {k: v.to(model.device) for k, v in inputs.items()}
        except Exception:
            pass

        temp = float(self.config.temperature)
        mnt = int(max_new_tokens if max_new_tokens is not None else self.config.max_new_tokens)
        if max_len and max_len < 1_000_000:
            total_needed = input_len + mnt
            if total_needed > max_len:
                raise RuntimeError(
                    "hf_local_planner prompt exceeds model context window. "
                    f"input_tokens={input_len} max_new_tokens={mnt} total={total_needed} model_max_length={max_len}. "
                    "Reduce planning context pack size (domain_knowledge/world_model bounds), or use a larger-context model."
                )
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
        wants_cuda = cfg_device in {"auto", "cuda"} or cfg_device.startswith("cuda")
        if bool(self.config.require_cuda) and not torch.cuda.is_available():
            raise RuntimeError("hf_local_planner requires CUDA but torch.cuda.is_available() is False")
        use_cuda = torch.cuda.is_available() and wants_cuda
        device_map = None
        if use_cuda:
            device_map = "auto" if cfg_device in {"auto", "cuda"} else {"": cfg_device}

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
            device_map=device_map if use_cuda else None,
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

        tokenizer, model = self._load_model()
        # Map→reduce planner:
        # The previous approach concatenated ALL chunks into ONE prompt, which is "lossless" in content
        # but still yields enormous prefill costs (e.g. 100k tokens). Here we process every chunk in
        # bounded calls, persist chunk-level evidence for auditability, then synthesize the final plan.
        chunks, chunking_mode = self._chunk_text(pack_text, tokenizer=tokenizer)
        total = len(chunks) if chunks else 0
        context_hash = hashlib.sha256(pack_text.encode("utf-8")).hexdigest()

        evidence_dir = (Path(repo_root) / ".code_assist" / "artifacts" / task_id / "planner_evidence").resolve()
        try:
            evidence_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            # Best-effort: if we can't write evidence, still proceed.
            evidence_dir = None

        evidence_index: dict[str, Any] = {
            "task_id": task_id,
            "planning_context_pack_path": str(planning_context_pack_path) if planning_context_pack_path is not None else "",
            "pack_sha256": context_hash,
            "pack_chars": len(pack_text),
            "chunking": {
                "mode": chunking_mode,
                "chunk_chars": int(self.config.context_chunk_chars),
                "chunk_tokens": int(self.config.context_chunk_tokens),
                "total_chunks": total,
            },
            "chunks": [],
        }

        extractor_system = (
            "You are an Evidence Extractor for a planning system.\n"
            "Input: ONE chunk of a larger Planning Context Pack JSON.\n"
            "Output: valid JSON ONLY (no markdown).\n"
            "Rules:\n"
            "- Be terse and structured.\n"
            "- Only claim facts that are directly supported by the chunk.\n"
            "- Include short quotes (<=200 chars) to ground key claims.\n"
            "- Do NOT invent file paths, configs, or APIs.\n"
            "Schema:\n"
            "{\n"
            '  "version": 1,\n'
            '  "chunk_index": 1,\n'
            '  "chunk_total": 1,\n'
            '  "signals": [\n'
            "    {\n"
            '      "kind": "file|config|command|constraint|risk|goal|gate|other",\n'
            '      "ref": "optional short identifier (e.g. file path or config key)",\n'
            '      "value": "short statement",\n'
            '      "quote": "optional short quote"\n'
            "    }\n"
            "  ],\n"
            '  "notes": ["optional short notes"]\n'
            "}\n"
        )

        evidence: list[dict[str, Any]] = []
        if chunks:
            for idx, chunk in enumerate(chunks, start=1):
                chunk_sha = hashlib.sha256(chunk.encode("utf-8")).hexdigest()
                chunk_meta = {"i": idx, "sha256": chunk_sha, "chars": len(chunk)}
                evidence_index["chunks"].append(chunk_meta)
                extractor_user = (
                    f"task_id={task_id}\n"
                    f"repo_root={repo_root}\n"
                    f"task_type={task_type}\n"
                    f"verify_profile={verify_profile}\n"
                    f"objective={objective}\n"
                    f"pack_sha256={context_hash}\n"
                    f"chunk_index={idx}\n"
                    f"chunk_total={total}\n"
                    f"chunk_sha256={chunk_sha}\n\n"
                    "Chunk content (treat as raw text; it is part of a larger JSON document):\n"
                    f"{chunk}\n"
                )
                obj_i = self._generate_json(
                    tokenizer=tokenizer,
                    model=model,
                    system=extractor_system,
                    user=extractor_user,
                    max_new_tokens=280,
                )
                if not isinstance(obj_i, dict):
                    obj_i = {"version": 1, "chunk_index": idx, "chunk_total": total, "signals": [], "notes": ["non_dict_output"]}
                # Hard-normalize indices for audit determinism.
                obj_i["chunk_index"] = idx
                obj_i["chunk_total"] = total
                evidence.append(obj_i)
                if evidence_dir is not None:
                    try:
                        out_p = evidence_dir / f"chunk-{idx:04d}.json"
                        out_p.write_text(json.dumps(obj_i, indent=2), encoding="utf-8")
                    except Exception:
                        pass
        if evidence_dir is not None:
            try:
                (evidence_dir / "index.json").write_text(json.dumps(evidence_index, indent=2), encoding="utf-8")
            except Exception:
                pass

        reduce_user = (
            f"task_id={task_id}\n"
            f"repo_root={repo_root}\n"
            f"task_type={task_type}\n"
            f"verify_profile={verify_profile}\n"
            f"max_repairs={max_repairs}\n"
            f"planning_context_pack_path={str(planning_context_pack_path) if planning_context_pack_path is not None else ''}\n"
            f"{feedback_block}\n"
            "Planning evidence extracted from ALL context chunks (JSON list):\n"
            f"{json.dumps(evidence, ensure_ascii=False)}\n\n"
            "Objective:\n"
            f"{objective}\n"
        )
        try:
            obj = self._generate_json(tokenizer=tokenizer, model=model, system=self._kernel_prompt(), user=reduce_user)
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
                    user=reduce_user,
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

        tokenizer, model = self._load_model()
        chunked_pack = ""
        chunks, chunking_mode = self._chunk_text(pack_text, tokenizer=tokenizer)
        if chunks:
            total = len(chunks)
            context_hash = hashlib.sha256(pack_text.encode("utf-8")).hexdigest()
            meta = (
                f"[Context metadata] chars={len(pack_text)} sha256={context_hash} "
                f"chunk_chars={int(self.config.context_chunk_chars)} chunk_tokens={int(self.config.context_chunk_tokens)} "
                f"total_chunks={total} chunking={chunking_mode}"
            )
            chunked_pack = meta + "\n\n" + "\n\n".join(
                [f"[Context chunk {i}/{total}]\n{chunk}" for i, chunk in enumerate(chunks, start=1)]
            )
        user = (
            f"task_id={task_id}\n"
            f"repo_root={repo_root}\n"
            f"task_type={task_type}\n"
            f"verify_profile={verify_profile}\n"
            f"max_repairs={max_repairs}\n"
            f"planning_context_pack_path={str(planning_context_pack_path) if planning_context_pack_path is not None else ''}\n\n"
            "Planning context pack JSON:\n"
            f"{chunked_pack or pack_text}\n\n"
            f"Objective:\n{objective}\n"
        )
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

