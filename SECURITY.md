# Security Policy

Personal Agent is a **local-first** personal assistant platform designed around **default-deny boundaries, hard red lines, and explicit human confirmation** rather than prompt-only guardrails.

---

## Threat Model & Security Boundaries

### 1. Four-Layer Permission Convergence (`PermissionGate`)
- **Initial Default Mode (`default`)**: Auto-allows read-only workspace tools, safe read-only git inspection, and standard workspace edits; prompts for approval on arbitrary shell commands, web requests, MCP calls, and outbound actions.
- **Explicit Escalation (`turbo` / `strict` / `plan`)**: Users may explicitly opt into `turbo` for faster local iteration, tighten to `strict` (every write/shell/web call prompts), or lock to `plan` (read-only).
- **L3 Hard-Denied Paths (Never Overridable)**: Reads, writes, globs, and greps targeting `.env*`, `.ssh/`, `.aws/`, private keys/certificates, `credentials.json`, `mail_secrets.json`, or `~/.personal-agent/` internal state are unconditionally rejected in every mode.
- **Lexical Shell Interception (Fail-Closed)**: Shell commands and nested wrappers (`sh -c`, `cmd /c`, `powershell -Command`) are lexically tokenized; destructive root deletes, disk formatting, privilege escalation (`sudo`, `RunAs`, `HKLM`), fork bombs, and `git push --force` are hard-denied. Malformed quotes fail closed.
- **Mandatory Per-Action Confirmation**: External side effects and sensitive config mutations (`send_email`, `reply_email`, `manage_mail_account`, `manage_browser`) ALWAYS require explicit `[Y]/[N]` confirmation with full preview — even in `turbo` mode — and never support session-wide batch allow (`allow_session=False`).
- **Zero Privilege Escalation from Project Config**: Repository-local `.personal-agent/settings.local.json` may only append `ask` or `deny` rules and can never inject `allow` rules.

### 2. Process, Network & Sandbox Isolation
- **Secret Scrubbing**: Child shell and stdio MCP subprocesses strip inherited API keys, tokens, and credential environment variables before launch, and bind to Windows Job Objects / POSIX process groups to prevent orphaned background processes on timeout.
- **SSRF & DNS Rebinding Defense (`web_fetch`)**: Validates public IPs, pins resolved addresses during HTTP requests, blocks loopback/link-local/RFC1918/cloud metadata endpoints (`169.254.169.254`), and blocks HTTPS-to-HTTP downgrade redirects.
- **Optional Docker Sandbox (`--sandbox docker`)**: Runs shell commands inside an ephemeral non-root, `--network none`, `--cap-drop ALL`, `--security-opt no-new-privileges:true`, `--read-only` container with control-plane paths (`.git/hooks`, `.git/config`, `.github/workflows`, `skills/`, `prompts/`, `mcp.json`) mounted read-only.
- **Local Loopback API**: `--serve` binds exclusively to loopback (`127.0.0.1` / `localhost` / `::1`) with a random 32-byte Bearer token and strict CORS origin allowlisting.

### 3. Prompt Injection Containment
- Untrusted external payloads (web pages, inbound emails, webhook/cron events) are wrapped in randomized cryptographic delimiters (`<untrusted_web_data>`, `<untrusted_email_data_*>`, `<untrusted_event_data_*>`).
- Embedded background event triage (`StatelessTriageRouterHandler`) executes with **zero mounted tools** (`tools=[]`) and discards its ephemeral context after classification.
- Active file revocation (`/revoke` or Desktop session file revoke) atomically redacts ledger messages, FTS5 indexes, dense embeddings, associative graph edges, and derived semantic facts within a single SQLite transaction, and returns `410 Gone` from `/api/artifacts/{id}`.

### Out of Scope
- Compromised host OS / malicious local root user with direct filesystem access to `~/.personal-agent/`.
- Intentional user-approved commands executed in `--sandbox host` mode.

---

## Reporting a Vulnerability

If you discover a security vulnerability (such as a permission bypass, path traversal, SSRF escape, or credential leak):

1. **Do not open a public GitHub issue** with exploit details.
2. Report it privately via GitHub Security Advisories on this repository (`Security` -> `Report a vulnerability`), or contact the repository maintainer directly.
3. Include minimal reproduction steps, affected commit SHA, OS/Python version, and expected vs. actual behavior.
