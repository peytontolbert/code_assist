## CLI quick reference

Initialize:

```bash
code-assist init --repo /path/to/git/repo
```

Create + run:

```bash
code-assist task-create --repo /path/to/git/repo --objective "Fix failing tests"
code-assist task-run --repo /path/to/git/repo --task-id T-0001
```

Docs/chore tasks (act even if baseline gates pass):

```bash
code-assist task-run --repo /path/to/git/repo --task-id T-0001 --act-on-pass --agent hf_local
```

Chat / human-in-loop:

```bash
code-assist task-message  --repo /path/to/git/repo --task-id T-0001 --role user --content "Please focus on docs/CLI.md"
code-assist task-messages --repo /path/to/git/repo --task-id T-0001 --limit 50
```

Run a long-lived process inside the task worktree (and stop it):

```bash
code-assist task-process-start --repo /path/to/git/repo --task-id T-0001 --name app -- python -m http.server 8000
code-assist task-process-logs  --repo /path/to/git/repo --task-id T-0001 --name app
code-assist task-process-stop  --repo /path/to/git/repo --task-id T-0001 --name app
```

Streaming:

```bash
code-assist task-events --repo /path/to/git/repo --task-id T-0001 --follow
code-assist task-logs --repo /path/to/git/repo --task-id T-0001 --gate pytest --follow
```

Worker queue:

```bash
code-assist worker-enqueue --repo /path/to/git/repo --task-id T-0001 --type task-run --act-on-pass --agent hf_local
code-assist worker-run-next --repo /path/to/git/repo
```

Config:

```bash
code-assist config-show --repo /path/to/git/repo
```

Budget:

```bash
code-assist budget --repo /path/to/git/repo
```


