"""
Parallel execution support for gates and other operations.

This module implements Priority 2.2 (Parallel Gate Execution) from ARCHITECTURAL_IMPROVEMENTS.md.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable


def build_gate_dependencies(steps: list[Any]) -> dict[str, list[str]]:
    """
    Build dependency graph for gates.
    
    Currently assumes gates are independent unless they have explicit dependencies.
    In the future, this could be enhanced to detect implicit dependencies.
    """
    deps: dict[str, list[str]] = {}
    step_names: dict[str, Any] = {}
    
    # Build name mapping
    for step in steps:
        name = str(getattr(step, "name", "") or "")
        if name:
            step_names[name] = step
            deps[name] = []
    
    # Check for explicit dependencies (if added in future)
    for step in steps:
        name = str(getattr(step, "name", "") or "")
        if hasattr(step, "depends_on") and step.depends_on:
            deps[name] = list(step.depends_on)
    
    return deps


def topological_sort(deps: dict[str, list[str]]) -> list[list[str]]:
    """
    Topological sort of dependencies.
    
    Returns batches of nodes that can be executed in parallel.
    """
    # Build reverse dependencies
    in_degree: dict[str, int] = {node: 0 for node in deps}
    for node, node_deps in deps.items():
        for dep in node_deps:
            if dep in in_degree:
                in_degree[node] += 1
    
    # Kahn's algorithm
    batches: list[list[str]] = []
    queue = [node for node, degree in in_degree.items() if degree == 0]
    
    while queue:
        batch = list(queue)
        queue = []
        batches.append(batch)
        
        for node in batch:
            # Find nodes that depend on this one
            for other_node, other_deps in deps.items():
                if node in other_deps:
                    in_degree[other_node] -= 1
                    if in_degree[other_node] == 0:
                        queue.append(other_node)
    
    return batches


def execute_parallel_batches(
    items: list[Any],
    execute_fn: Callable[[Any], Any],
    max_parallel: int = 4,
    get_name: Callable[[Any], str] | None = None,
    get_dependencies: Callable[[Any], list[str]] | None = None,
) -> list[Any]:
    """
    Execute items in parallel batches respecting dependencies.
    
    Args:
        items: List of items to execute
        execute_fn: Function to execute each item
        max_parallel: Maximum parallel executions
        get_name: Function to get item name (for dependency tracking)
        get_dependencies: Function to get item dependencies
    
    Returns:
        List of results in execution order
    """
    if not items:
        return []
    
    # Build dependency graph
    if get_name and get_dependencies:
        deps: dict[str, list[str]] = {}
        name_to_item: dict[str, Any] = {}
        for item in items:
            name = get_name(item)
            deps[name] = get_dependencies(item)
            name_to_item[name] = item
    else:
        # Assume all items are independent
        deps = {str(i): [] for i in range(len(items))}
        name_to_item = {str(i): items[i] for i in range(len(items))}
    
    # Topological sort
    batches = topological_sort(deps)
    
    # Execute batches in parallel
    results: list[Any] = []
    with ThreadPoolExecutor(max_workers=max_parallel) as executor:
        for batch in batches:
            # Submit all items in this batch
            futures = {
                executor.submit(execute_fn, name_to_item[name]): name
                for name in batch
            }
            
            # Collect results as they complete
            for future in as_completed(futures):
                try:
                    result = future.result()
                    results.append(result)
                except Exception as e:
                    # Store error in result
                    results.append({"error": str(e), "item": futures[future]})
    
    return results
