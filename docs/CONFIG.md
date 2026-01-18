## Config (`config.yml`)

`code_assist` loads configuration from (first match wins):

- `$CODE_ASSIST_CONFIG_PATH`
- `<repo>/.code_assist/config.yml`
- `<repo>/.code_assist/config.yaml`
- `<repo>/.code_assist/config.json`
- `~/.config/code_assist/config.yml|config.yaml|config.json`

On `code-assist init`, a default repo config is written to `.code_assist/config.yml`.

### Universal (global) config

If you create a global config at `~/.config/code_assist/config.yml` (or `.yaml`/`.json`), `code-assist init` will seed new repos from it (first init only).

Precedence (first match wins):

- `$CODE_ASSIST_CONFIG_PATH`
- `<repo>/.code_assist/config.yml|config.yaml|config.json`
- `~/.config/code_assist/config.yml|config.yaml|config.json`

### Default template origin

If there is no repo config and no global config, `code_assist` writes the repo config from a **default template shipped inside the installed package** (wheel/sdist). This keeps the “first init” experience consistent across installs.

### Example

```yaml
daily_budget_usd: 10.0

openai:
  enabled: false            # master toggle: local-only when false
  base_url: https://api.openai.com
  api_key: ""              # prefer leaving empty and using env vars / secrets manager
  model: gpt-4o-mini
  temperature: 0.0
  max_tokens: 1400
  timeout_seconds: 120
  price_table:
    gpt-4o-mini:
      input_per_1m: 0.15
      output_per_1m: 0.60

hf_local:
  model_id: meta-llama/Llama-3.2-3B-Instruct
  cache_dir: /data/checkpoints
  local_files_only: true
  device: null
  max_new_tokens: 512
  temperature: 0.2

routing:
  preferred_agents: ["openai_compat", "hf_local", "mock"]
```


