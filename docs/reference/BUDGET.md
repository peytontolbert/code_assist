## Budget

### Daily budget limit

Set the daily budget (USD):

- **Config**: `daily_budget_usd` in `.code_assist/config.yml`
- **Env**: `CODE_ASSIST_DAILY_BUDGET_USD` (overrides defaults)

### Spend tracking

Spend is recorded (best-effort) into `.code_assist/db.sqlite3` from OpenAI-compatible responses when they include `usage.prompt_tokens` and `usage.completion_tokens`.

To see today’s spend:

```bash
code-assist budget --repo /path/to/git/repo
```

### Price table

For accurate cost estimates, set a price table:

- **Config**: `openai.price_table` in `.code_assist/config.yml`
- Or env var: `CODE_ASSIST_OPENAI_PRICE_TABLE_JSON`


