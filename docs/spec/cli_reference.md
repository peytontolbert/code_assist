# CLI reference is executable

This spec makes `docs/reference/CLI.md` **checkable** against the actual Typer CLI entrypoint.

| Area | Why it matters | How we verify |
|---|---|---|
| Subcommands | Docs drift is common | `python -m code_assist.cli <cmd> --help` succeeds |
| Flags | Subtle and easy to break | Help output includes documented flags |

ACCEPTANCE: cli_docs_only_reference_real_commands

```python
import re
import subprocess
from pathlib import Path


def _repo_root() -> Path:
    # Generated tests run inside the repo worktree.
    return Path(".").resolve()


def _read_cli_md() -> str:
    p = _repo_root() / "docs" / "reference" / "CLI.md"
    return p.read_text(encoding="utf-8")


def _iter_documented_subcommands(cli_md: str) -> list[str]:
    # Heuristic: look for `code-assist <subcommand>` in code fences / examples.
    # Keep deterministic ordering.
    found = []
    for m in re.finditer(r"(?m)^\s*code-assist\s+([a-z0-9-]+)\b", cli_md):
        found.append(m.group(1))
    # Dedupe while preserving order
    out = []
    seen = set()
    for x in found:
        if x not in seen:
            out.append(x)
            seen.add(x)
    return out


def test_cli_md_only_references_real_subcommands() -> None:
    cli_md = _read_cli_md()
    cmds = _iter_documented_subcommands(cli_md)
    assert cmds, "CLI.md should contain at least one `code-assist <subcommand>` example"

    for cmd in cmds:
        proc = subprocess.run(
            ["python", "-m", "code_assist.cli", cmd, "--help"],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"CLI.md references unknown/broken subcommand: {cmd}\nSTDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}"
```

ACCEPTANCE: cli_md_documents_act_on_pass_flag

```python
import subprocess
from pathlib import Path


def test_task_run_help_contains_act_on_pass_and_docs_mentions_it() -> None:
    proc = subprocess.run(
        ["python", "-m", "code_assist.cli", "task-run", "--help"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    assert "--act-on-pass" in proc.stdout

    cli_md = (Path(".") / "docs" / "reference" / "CLI.md").read_text(encoding="utf-8")
    assert "--act-on-pass" in cli_md
```

ACCEPTANCE: cli_md_documents_legacy_single_step_flag

```python
import subprocess
from pathlib import Path


def test_task_run_help_contains_legacy_flag_and_docs_mentions_it() -> None:
    proc = subprocess.run(
        ["python", "-m", "code_assist.cli", "task-run", "--help"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    # Typer help may truncate long option names with an ellipsis (…),
    # so match on a stable substring rather than the full flag spelling.
    assert "legacy-single" in proc.stdout

    cli_md = (Path(".") / "docs" / "reference" / "CLI.md").read_text(encoding="utf-8")
    assert "--legacy-single-step" in cli_md
```


