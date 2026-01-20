## Contributing

### Development setup

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
python -m pip install -e '.[dev]'
```

### Run tests

```bash
pytest
```

Coverage:

```bash
pytest --cov=code_assist --cov-report=term-missing
```

### Optional extras

- Dashboard:

```bash
python -m pip install -e '.[ui]'
```

- Local HF agents (requires compatible `torch` for your platform):

```bash
python -m pip install -e '.[hf]'
```

### Design principles (repo norms)

- Prefer deterministic, hermetic tests.
- Public surface changes should come with:
  - tests
  - docs (and spec updates when applicable)
- Keep policy/verification guardrails conservative by default.

