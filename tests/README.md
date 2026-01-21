## Tests

This repo uses **pytest** and keeps tests organized by **folder**:

- `tests/unit/`
- `tests/integration/`
- `tests/e2e/`

### Test catalog (single source of truth)

`tests/test_catalog.yml` documents the supported **test suites** and how to run them.
Add new suites (bulk runs) by adding entries to that YAML file.

### Common commands

List available suites:

```bash
python -m code_assist.testing.test_catalog list
```

Run a suite by id:

```bash
python -m code_assist.testing.test_catalog run unit
python -m code_assist.testing.test_catalog run not-e2e
```

Pass through extra pytest args:

```bash
python -m code_assist.testing.test_catalog run unit -- -x -vv
```


