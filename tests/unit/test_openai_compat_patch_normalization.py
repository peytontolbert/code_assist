from __future__ import annotations

from pathlib import Path

from code_assist.agents.openai_compat import OpenAICompatAgent, OpenAICompatConfig


class _StubOpenAICompatAgent(OpenAICompatAgent):
    def __init__(self):
        super().__init__(OpenAICompatConfig(base_url="http://x", api_key="k", model="m", timeout_seconds=1))

    def _post(self, url: str, payload: dict):  # type: ignore[override]
        # Return a patch with CRLF and no trailing newline.
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            "{"
                            "\"summary\":\"x\","
                            "\"files_changed\":[\"a.txt\"],"
                            "\"risk_level\":\"low\","
                            "\"how_to_test\":[],"
                            "\"assumptions\":[],"
                            "\"notes\":[],"
                            "\"patch\":\"diff --git a/a.txt b/a.txt\\r\\n--- a/a.txt\\r\\n+++ b/a.txt\\r\\n@@\\r\\n+hi\""
                            "}"
                        )
                    }
                }
            ]
        }


def test_openai_compat_normalizes_patch_text(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    worktree = repo
    ctx = tmp_path / "ctx.json"
    ctx.write_text("{}", encoding="utf-8")

    agent = _StubOpenAICompatAgent()
    gp = agent.propose_fix(task_id="T-0001", repo_root=repo, worktree=worktree, context_pack_path=ctx, attempt=1)
    assert "\r" not in gp.patch_text
    assert gp.patch_text.endswith("\n")


