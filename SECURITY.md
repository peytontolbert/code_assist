## Security

### Threat model (high level)

`code_assist` operates on git repositories and can execute verification commands. Treat it as a tool that may interact with **untrusted code**.

Key risks:

- Running arbitrary commands from verification profiles
- Applying untrusted patches/proposals
- Secrets exposure (logs, diffs, environment variables)

Mitigations in this repo:

- Policy deny-lists for sensitive paths and binary patches
- Optional docker sandboxing for verification gates
- Append-only audit trail (events + artifacts) for traceability

### Hardening recommendations

- Use docker sandbox profiles for untrusted repos (`network=none` where possible).
- Run in a locked-down environment (non-root user, restricted filesystem permissions).
- Avoid placing secrets in the target repo; use secret managers in CI.
- Consider setting `openai.enabled: false` unless explicitly needed.

### Reporting

If you believe you’ve found a security vulnerability, please report it privately.

- Include: reproduction steps, impact assessment, affected versions/commits.
- Do not open a public issue for active exploit details.

