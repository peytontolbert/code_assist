## Testing

### Unit + integration tests

Install dev deps:

```bash
python -m pip install -e '.[dev]'
```

Run the full suite:

```bash
pytest
```

Notes:

- Tests are intentionally written to be portable:
  - Docker-based verification gates **skip** if docker is missing.
  - Dashboard API tests **skip** if `fastapi` isn't installed (install with `.[ui]`).

### Coverage

Run coverage locally:

```bash
pytest --cov=code_assist --cov-report=term-missing
```

Generate an HTML report:

```bash
pytest --cov=code_assist --cov-report=html
open htmlcov/index.html  # macOS
xdg-open htmlcov/index.html  # Linux
```

### Writing new tests (guidelines)

- Prefer deterministic tests: no network, no external services, no sleeps.
- For “public surface” behavior:
  - CLI: use `typer.testing.CliRunner`
  - API: use `fastapi.testclient.TestClient` (and `pytest.importorskip("fastapi")`)
- If a test needs an optional dependency, use `pytest.importorskip(...)` so the core suite stays green.

### Test organization (this repo)

We use **subfolders**:

- `tests/unit/`
- `tests/integration/`
- `tests/e2e/`

Run subsets by path:

```bash
pytest tests/unit
pytest tests/integration
pytest tests/e2e
```

We also support markers (`unit|integration|contract|e2e|slow`) for additional filtering:

```bash
pytest -m "not slow"
```

