from __future__ import annotations

from code_assist.orchestrator.orchestrator import Orchestrator


def test_orchestrator_rejects_artifact_path_traversal(git_repo):
    orch = Orchestrator.for_repo(git_repo, agent="mock")
    orch.init_repo_state()
    task = orch.create_task(objective="x", task_type="bugfix")

    try:
        orch._write_artifact_json(task_id=task.task_id, relpath="../evil.json", obj={"x": 1})
        assert False, "expected ValueError for traversal relpath"
    except ValueError:
        pass


