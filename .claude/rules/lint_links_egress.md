---
description: How make lint_links behaves in the Claude Code cloud sandbox, and what not to do when a link 403s there
globs:
  - "scripts/lint_links.py"
---

# lint_links in the cloud sandbox

`make lint_links` does live `GET`s on every external URL in the repo's markdown.
In the Claude Code web sandbox, egress goes through an **allowlist proxy that
`403`s any non-allowlisted host**, and some allowlisted hosts (github.com) still
`403` sandbox traffic. A sandbox result says nothing about whether a link is
dead.

So inside the sandbox (`CLAUDE_CODE_REMOTE=true`, see `_in_claude_code_cloud()`)
the script ignores every `http(s)://` link and checks local links only. Local
runs and GitHub Actions CI have open egress and still check every external link
except those in `BOT_BLOCKED_DOMAINS`.

- Don't add hosts to the environment's network allowlist to make a link pass.
  Allowlisting opens the host to *every* sandbox process (prompt-injected
  agents, malicious deps), not just the linter.
- Don't add per-host sandbox ignores; the blanket rule already covers them.
- Hosts that block automated checks everywhere (CI too) go in
  `BOT_BLOCKED_DOMAINS`. Confirm from CI output, not from the sandbox.
- Never let the sandbox skip leak into local or CI runs.
