# Architectural Improvements & Enhancement Opportunities

## Executive Summary

While the system is **fully ASI-compliant**, there are significant opportunities for architectural improvements that would enhance:
- **Search efficiency** (better candidate prioritization)
- **Performance** (caching, parallelization, optimization)
- **Scalability** (concurrent tasks, large codebases)
- **Observability** (better metrics, debugging, introspection)
- **Code quality** (abstractions, maintainability)

This document identifies concrete, actionable improvements organized by priority and impact.

---

## Priority 1: Search & Scheduler Enhancements

### 1.1 Global Candidate Frontier (High Impact)

**Current State**: 
- Flat inbox with bounded rotating window
- Myopic candidate selection (deterministic judge over bounded set)
- No persistent global frontier

**Problem**: 
- Candidates are evaluated in isolation
- No cross-attempt learning about candidate quality
- Can't prioritize promising candidates across attempts

**Improvement**:
```python
# New: CandidateFrontier class
@dataclass
class CandidateFrontier:
    """Global priority queue for candidates across attempts/nodes."""
    task_id: str
    node_id: str | None
    candidates: PriorityQueue[CandidateNode]  # Priority by VOI score
    
@dataclass
class CandidateNode:
    proposal_key: str
    source: str  # "agent", "enumerator.skill", "enumerator.episodic", etc.
    voi_score: float  # Value of Information
    estimated_cost: float
    estimated_pass_prob: float
    coverage_delta: float | None
    confidence_delta: float | None
    provenance: dict[str, Any]  # "derived_from", "mutates", "refines_contract"
```

**Benefits**:
- Best-first search across attempts
- Better compute allocation
- Cross-attempt learning

**Implementation Path**:
1. **Phase 1 (Observability)**: Log candidate features to decision records (no behavior change)
2. **Phase 2 (Schema)**: Define candidate-frontier schema in knowledge store
3. **Phase 3 (Integration)**: Integrate with existing judge (backward compatible)

**Code Location**: `src/code_assist/orchestrator/orchestrator.py:_candidate_allocation()`

---

### 1.2 Candidate DAG (Medium-High Impact)

**Current State**:
- Flat inbox (no relationships between candidates)
- No tracking of candidate derivations/refinements

**Problem**:
- Can't track how candidates relate to each other
- Can't reuse partial solutions
- Can't build on previous attempts systematically

**Improvement**:
```python
@dataclass
class CandidateDAG:
    """DAG of candidate relationships."""
    nodes: dict[str, CandidateNode]
    edges: list[CandidateEdge]  # "derived_from", "mutates", "refines_contract"
    
@dataclass
class CandidateEdge:
    from_key: str
    to_key: str
    edge_type: str  # "derived_from", "mutates", "refines_contract"
    metadata: dict[str, Any]
```

**Benefits**:
- Track candidate provenance
- Reuse partial solutions
- Systematic refinement chains
- Better debugging (see candidate evolution)

**Implementation Path**:
1. **Phase 1**: Add provenance tracking to proposals
2. **Phase 2**: Store candidate relationships in knowledge store
3. **Phase 3**: Use DAG for candidate generation (derive from previous candidates)

**Code Location**: `src/code_assist/orchestrator/orchestrator.py` (proposal generation)

---

### 1.3 Rich Value-of-Information (VOI) Models (High Impact)

**Current State**:
- Coarse UCB (only agent vs enumerator)
- Simple deterministic judge (size + evidence preference)
- LVS only orders gates, not candidates

**Problem**:
- Can't prioritize candidates by expected value
- Wastes compute on low-value candidates
- No unified cost/benefit model

**Improvement**:
```python
def compute_candidate_voi(
    *,
    candidate: Proposal,
    task_context: TaskContext,
    historical_stats: dict[str, Any],
) -> float:
    """
    Compute Value of Information for a candidate.
    
    VOI = (Expected Pass Probability * Coverage Gain) / Estimated Cost
    """
    cost = estimate_candidate_cost(candidate)
    pass_prob = estimate_pass_probability(candidate, historical_stats)
    coverage_gain = estimate_coverage_gain(candidate, task_context)
    confidence_gain = estimate_confidence_gain(candidate, task_context)
    
    # Risk adjustment
    risk_tier = classify_risk_tier(candidate)
    risk_multiplier = 1.0 if risk_tier == "low" else 0.5
    
    return (pass_prob * (coverage_gain + confidence_gain) * risk_multiplier) / cost
```

**Benefits**:
- Optimal compute allocation
- Prioritize high-value candidates
- Better convergence rate

**Implementation Path**:
1. **Phase 1**: Add VOI computation (logging only)
2. **Phase 2**: Use VOI for candidate ordering (opt-in flag)
3. **Phase 3**: Make VOI-based ordering default

**Code Location**: `src/code_assist/orchestrator/orchestrator.py:_evaluate_candidate_patch()`

---

### 1.4 Richer Bucket Taxonomy (Medium Impact)

**Current State**:
- Coarse buckets: `cand.agent`, `cand.enumerator`
- UCB only distinguishes agent vs enumerator

**Problem**:
- Can't learn which enumerator sources are most valuable
- Can't optimize allocation within enumerator

**Improvement**:
```python
# Split enumerator buckets
BUCKETS = [
    "cand.agent",
    "cand.enumerator.skill",
    "cand.enumerator.episodic",
    "cand.enumerator.contract",
    "cand.enumerator.grammar",
]
```

**Benefits**:
- Finer-grained allocation learning
- Better understanding of which sources work best
- More adaptive scheduling

**Implementation Path**:
1. **Phase 1**: Add bucket taxonomy to proposal metadata
2. **Phase 2**: Update bucket stats to use new taxonomy
3. **Phase 3**: Update UCB to use finer-grained buckets

**Code Location**: `src/code_assist/orchestrator/event_log.py` (bucket stats)

---

## Priority 2: Performance Optimizations

### 2.1 Context Pack Caching (High Impact)

**Current State**:
- World model is cached (by git HEAD)
- Context packs are rebuilt every attempt
- No caching of compiled context packs

**Problem**:
- Redundant computation (same context pack for same inputs)
- Slow agent startup (context pack compilation is expensive)

**Improvement**:
```python
def compile(
    self,
    *,
    task: Task,
    verify_profile: str,
    failure_bundle: dict[str, Any] | None,
    # ... other params
) -> Path:
    # Compute cache key
    cache_key = compute_context_pack_cache_key(
        task_id=task.task_id,
        verify_profile=verify_profile,
        node_id=node.node_id if node else None,
        worktree_head=git_head(worktree),
        pack_kind=pack_kind,
    )
    
    # Check cache
    cached = self.knowledge.get_context_pack_cache(key=cache_key)
    if cached and cached.get("valid"):
        return Path(cached["path"])
    
    # Build context pack (existing logic)
    path = self._build_context_pack(...)
    
    # Cache result
    self.knowledge.set_context_pack_cache(key=cache_key, path=str(path))
    return path
```

**Benefits**:
- Faster agent startup (reuse cached context packs)
- Reduced compute cost
- Better responsiveness

**Code Location**: `src/code_assist/orchestrator/context_pack.py:compile()`

---

### 2.2 Parallel Gate Execution (Medium-High Impact)

**Current State**:
- Gates execute sequentially (LVS orders them, but runs one at a time)
- No parallelization of independent gates

**Problem**:
- Slow verification (gates run one after another)
- Wasted time (independent gates could run in parallel)

**Improvement**:
```python
def _run_steps_parallel(
    self,
    *,
    steps: list[GateSpec],
    max_parallel: int = 4,
) -> list[GateResult]:
    """
    Run gates in parallel (respecting dependencies).
    """
    # Build dependency graph
    deps = build_gate_dependencies(steps)
    
    # Topological sort
    execution_order = topological_sort(deps)
    
    # Execute in parallel batches
    results = []
    with ThreadPoolExecutor(max_workers=max_parallel) as executor:
        for batch in execution_order:
            futures = [executor.submit(self._run_single_gate, step) for step in batch]
            batch_results = [f.result() for f in futures]
            results.extend(batch_results)
    
    return results
```

**Benefits**:
- Faster verification (parallel gate execution)
- Better resource utilization
- Reduced wall-clock time

**Code Location**: `src/code_assist/orchestrator/verification.py:_run_steps()`

---

### 2.3 Incremental World Model Updates (Medium Impact)

**Current State**:
- World model is rebuilt on every context pack compile
- Only cached by git HEAD (not incremental)

**Problem**:
- Redundant computation (rebuilds unchanged parts)
- Slow for large codebases

**Improvement**:
```python
def build_incremental(
    self,
    *,
    worktree: Path,
    previous_world_model: dict[str, Any] | None,
) -> dict[str, Any]:
    """
    Incrementally update world model (only changed files).
    """
    if previous_world_model is None:
        return self.build(worktree=worktree)
    
    # Compute changed files
    changed_files = compute_changed_files(
        worktree=worktree,
        previous_head=previous_world_model.get("git", {}).get("head"),
    )
    
    # Update only changed parts
    world_model = previous_world_model.copy()
    for file_path in changed_files:
        update_world_model_file(world_model, file_path)
    
    return world_model
```

**Benefits**:
- Faster world model updates
- Better scalability for large codebases
- Reduced compute cost

**Code Location**: `src/code_assist/orchestrator/world_model.py:build()`

---

### 2.4 Proposal Deduplication (Low-Medium Impact)

**Current State**:
- Basic deduplication via proposal hashes
- No semantic deduplication (similar patches treated as different)

**Problem**:
- Wastes compute on semantically identical proposals
- Can't reuse similar patches

**Improvement**:
```python
def is_semantically_duplicate(
    *,
    proposal1: Proposal,
    proposal2: Proposal,
    similarity_threshold: float = 0.95,
) -> bool:
    """
    Check if two proposals are semantically similar.
    """
    # Compare patch content (normalized)
    patch1 = normalize_patch(proposal1.patch_text)
    patch2 = normalize_patch(proposal2.patch_text)
    
    # Compute similarity (edit distance, normalized)
    similarity = compute_patch_similarity(patch1, patch2)
    
    return similarity >= similarity_threshold
```

**Benefits**:
- Avoid redundant evaluation
- Better compute efficiency
- Faster convergence

**Code Location**: `src/code_assist/orchestrator/inbox.py` (deduplication logic)

---

## Priority 3: Scalability Improvements

### 3.1 Concurrent Task Execution (High Impact)

**Current State**:
- Tasks run sequentially (one at a time per repo)
- Worker queue exists but limited parallelism

**Problem**:
- Can't process multiple tasks simultaneously
- Wasted compute (idle while waiting for I/O)

**Improvement**:
```python
class ConcurrentOrchestrator:
    """
    Orchestrator that can run multiple tasks concurrently.
    """
    def __init__(self, max_concurrent: int = 4):
        self.max_concurrent = max_concurrent
        self.semaphore = asyncio.Semaphore(max_concurrent)
    
    async def run_task_async(
        self,
        *,
        task_id: str,
        **kwargs,
    ) -> Verdict:
        async with self.semaphore:
            # Run task (existing logic, but async)
            return await self._run_task_internal(task_id=task_id, **kwargs)
```

**Benefits**:
- Better resource utilization
- Faster task processing
- Better scalability

**Code Location**: `src/code_assist/orchestrator/orchestrator.py` (new async wrapper)

---

### 3.2 Large Codebase Optimizations (Medium Impact)

**Current State**:
- Indexes all files (can be slow for large repos)
- Context packs include full repo structure

**Problem**:
- Slow indexing for large codebases
- Large context packs (token limits, slow agent processing)

**Improvement**:
```python
# Smart indexing (only relevant files)
def index_relevant_files(
    *,
    worktree: Path,
    task_context: TaskContext,
    max_files: int = 1000,
) -> IndexStats:
    """
    Index only files relevant to the task.
    """
    # Use task objective to filter files
    relevant_paths = filter_relevant_paths(
        all_paths=git_ls_files(worktree),
        objective=task_context.objective,
        max_files=max_files,
    )
    
    # Index only relevant files
    return indexer.index_paths(paths=relevant_paths)
```

**Benefits**:
- Faster indexing
- Smaller context packs
- Better scalability

**Code Location**: `src/code_assist/retrieval/indexer.py:refresh()`

---

### 3.3 Distributed Execution (Low Priority, High Complexity)

**Current State**:
- Single-machine execution
- No distributed task processing

**Problem**:
- Limited by single machine resources
- Can't scale horizontally

**Improvement**:
- Use distributed task queue (Celery, RQ, etc.)
- Distribute verification across workers
- Shared knowledge store (Redis, PostgreSQL)

**Benefits**:
- Horizontal scaling
- Better resource utilization
- Higher throughput

**Code Location**: New module `src/code_assist/orchestrator/distributed.py`

---

## Priority 4: Observability & Debugging

### 4.1 Enhanced Decision Records (Medium Impact)

**Current State**:
- Decision records exist but limited metadata
- No candidate features logged

**Problem**:
- Hard to debug why candidates were chosen
- Can't analyze decision quality

**Improvement**:
```python
@dataclass
class EnhancedDecisionRecord:
    """Enhanced decision record with candidate features."""
    proposal_key: str
    source: str
    voi_score: float | None
    estimated_cost: float | None
    estimated_pass_prob: float | None
    coverage_delta: float | None
    confidence_delta: float | None
    provenance: dict[str, Any]
    outcome: dict[str, Any]  # Post-verify outcome
```

**Benefits**:
- Better debugging
- Decision quality analysis
- Learning from past decisions

**Code Location**: `src/code_assist/orchestrator/orchestrator.py` (decision record creation)

---

### 4.2 Metrics & Monitoring (Medium Impact)

**Current State**:
- Basic metrics (task metrics, bucket stats)
- No real-time monitoring

**Problem**:
- Hard to understand system performance
- No alerts for issues

**Improvement**:
```python
class MetricsCollector:
    """
    Collect and expose system metrics.
    """
    def record_gate_execution(
        self,
        *,
        gate_name: str,
        duration_ms: float,
        status: str,
    ):
        # Record to metrics store (Prometheus, StatsD, etc.)
        pass
    
    def record_candidate_evaluation(
        self,
        *,
        source: str,
        voi_score: float,
        outcome: str,
    ):
        # Record candidate metrics
        pass
```

**Benefits**:
- Better observability
- Performance monitoring
- Issue detection

**Code Location**: New module `src/code_assist/orchestrator/metrics.py`

---

### 4.3 Interactive Debugging Tools (Low Priority)

**Current State**:
- CLI and dashboard exist
- Limited debugging capabilities

**Problem**:
- Hard to debug complex failures
- No interactive exploration

**Improvement**:
- Interactive debugger (step through task execution)
- Candidate exploration UI (visualize candidate DAG)
- Failure analysis tools (root cause analysis)

**Benefits**:
- Better debugging experience
- Faster issue resolution
- Better understanding of system behavior

**Code Location**: New module `src/code_assist/orchestrator/debugger.py`

---

## Priority 5: Code Quality & Maintainability

### 5.1 Better Abstractions (Medium Impact)

**Current State**:
- Large orchestrator class (7000+ lines)
- Some code duplication

**Problem**:
- Hard to maintain
- Hard to test
- Hard to extend

**Improvement**:
```python
# Extract search strategy
class SearchStrategy(ABC):
    @abstractmethod
    def generate_candidates(self, context: SearchContext) -> list[Proposal]:
        pass

class AgentSearchStrategy(SearchStrategy):
    def generate_candidates(self, context: SearchContext) -> list[Proposal]:
        # Agent-based generation
        pass

class EnumeratorSearchStrategy(SearchStrategy):
    def generate_candidates(self, context: SearchContext) -> list[Proposal]:
        # Enumerator-based generation
        pass
```

**Benefits**:
- Better testability
- Easier to extend
- Better maintainability

**Code Location**: Refactor `src/code_assist/orchestrator/orchestrator.py`

---

### 5.2 Type Safety Improvements (Low-Medium Impact)

**Current State**:
- Some type hints, but not comprehensive
- Many `dict[str, Any]` types

**Problem**:
- Type errors at runtime
- Hard to refactor safely

**Improvement**:
- Add comprehensive type hints
- Use TypedDict for structured dicts
- Use Pydantic models where appropriate

**Benefits**:
- Better IDE support
- Catch errors earlier
- Easier refactoring

**Code Location**: Throughout codebase

---

## Implementation Roadmap

### Phase 1: Foundation (Weeks 1-2)
1. ✅ Enhanced decision records (logging only)
2. ✅ Richer bucket taxonomy
3. ✅ Context pack caching

### Phase 2: Search Improvements (Weeks 3-4)
1. ✅ Candidate frontier schema
2. ✅ VOI computation (logging)
3. ✅ Candidate DAG tracking

### Phase 3: Performance (Weeks 5-6)
1. ✅ Parallel gate execution
2. ✅ Incremental world model updates
3. ✅ Proposal deduplication

### Phase 4: Scalability (Weeks 7-8)
1. ✅ Concurrent task execution
2. ✅ Large codebase optimizations
3. ✅ Metrics & monitoring

### Phase 5: Polish (Weeks 9-10)
1. ✅ Code quality improvements
2. ✅ Type safety
3. ✅ Documentation

---

## Conclusion

While the system is **fully ASI-compliant**, these improvements would significantly enhance:
- **Efficiency**: Better search, caching, parallelization
- **Scalability**: Concurrent execution, large codebase support
- **Observability**: Better metrics, debugging, introspection
- **Maintainability**: Better abstractions, type safety

The improvements are organized by priority and can be implemented incrementally without breaking existing functionality.
