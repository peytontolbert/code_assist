# Invariant library (template pack)

This is a **template pack** for writing `INVARIANT:` blocks in `docs/architecture/spec/*.md` that can be compiled by the `properties` gate into executable tests.

## Common invariants (examples)

### Idempotency

INVARIANT: idempotent_apply

```python
def test_idempotent_apply(apply_change, sample_input):
    once = apply_change(sample_input)
    twice = apply_change(once)
    assert twice == once
```

### Monotonic IDs

INVARIANT: monotonic_ids

```python
def test_monotonic_ids(issue_ids):
    assert all(b > a for a, b in zip(issue_ids, issue_ids[1:]))
```

### No negative balances

INVARIANT: no_negative_balance

```python
def test_no_negative_balance(account):
    assert account.balance >= 0
```

### No data loss (round-trip)

INVARIANT: roundtrip_no_loss

```python
def test_roundtrip_no_loss(encode, decode, payload):
    assert decode(encode(payload)) == payload
```

## Property-based testing (Hypothesis)

If your repo uses Hypothesis, you can write invariants like:

```python
from hypothesis import given, strategies as st


@given(st.integers(), st.integers())
def test_add_commutative(a: int, b: int):
    assert a + b == b + a
```

When failures occur, Hypothesis may create a `.hypothesis/` directory with minimized counterexamples. The `properties` oracle captures this directory into task artifacts (best-effort) to support regression promotion.


