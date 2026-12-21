# Token rotation + calendar ops runbook (operator packet)

> **Status: BLANK / UNSIGNED operator template.** Nothing filled in here is
> evidence or a signoff. `live_trading_authorized=false` and PAPER-ONLY
> remain in force. Copy this file, fill the copy, keep the blank original
> blank, never back-date, and never write a token value, secret, host
> address or account number into any copy that is committed — record env-var
> **names**, timestamps, the exact 40-char commit SHA, and SHA-256 hashes of
> retained artifacts only (see `README.md` rules in this directory).

Tooling: `scripts/token_rotation.py` (`generate` / `validate` /
`rotate-plan` / `check`). Key-ring rotation is separate:
`docs/SECRETS_AND_KEY_MANAGEMENT.md`. This packet covers bearer/session/
HMAC env-var tokens only.

## 0. Policy and base assumption (read first)

- Generated tokens: **≥32 chars, CSPRNG** (`secrets.token_urlsafe`, 43 chars
  by default = 256 bits). The generator refuses shorter requests.
- Accepted tokens: **≥16 chars** and not low-entropy/placeholder/shared.
  `validate` (stdin only, never argv) and `check` enforce this.
- **Base assumption:** in the base this packet was written against, the
  runtime does *not* yet enforce ≥16 for bearer tokens — the main
  `OSIRIS_API_TOKEN` middleware accepts any non-empty value and admin
  `OSIRIS_ADMIN_TOKENS` requires only ≥8 chars per role. A separate change
  (PR #573, bearer <16 fail-closed) may land that rule; this tooling does
  not duplicate it and is deliberately stricter than the current runtime.
  Never weaken the tool to match a weaker runtime.
- Plaintext is printed **once**, by `generate`, to stdout. Capture it
  directly into the operator secret store. Never commit it, paste it into
  chat/tickets/logs, or pass it as a command-line argument.
- `check` and `rotate-plan` print names/reasons only — safe to paste their
  output into the filled copy of this packet.

## 1. Pre-flight

| Field | Fill in |
| --- | --- |
| Operator / date (UTC) | |
| Commit SHA (40 chars) | |
| Reason (scheduled / suspected exposure / personnel change) | |
| Env-var names in scope | |
| Maintenance window | |

```bash
python3 scripts/token_rotation.py check --env /path/to/service.env
python3 scripts/token_rotation.py rotate-plan OSIRIS_API_TOKEN OSIRIS_ADMIN_TOKENS
```

`check` exit 1 = a short/low-entropy/shared value exists (names only in the
output). Fix those first; rotating onto another weak value is not rotation.
Snapshot the current values **inside the secret store** for rollback; do
not print or copy them into this packet.

## 2. Rotation procedure

There is no dual-token overlap for these variables: a process accepts the
value it started with. Expect a brief window where old clients get 401
between server restart and client update. Rotate in this order, one
variable at a time, verifying each before starting the next:

| Order | Env var | Restart / reload, in order |
| --- | --- | --- |
| 1 | `OSIRIS_ADMIN_TOKENS` | quant-api (admin RBAC) → dashboard/operator clients |
| 2 | `OSIRIS_API_TOKEN` | quant-api (main bearer middleware) → API clients/scripts |
| 3 | `OSIRIS_SESSION_SECRET` | quant-api control-plane (invalidates existing sessions — warn operators) |
| 4 | `OSIRIS_INTEGRATION_GATE_SECRET`, `OSIRIS_OBSERVATION_HMAC_KEY` | quant-api → every signer/producer using the same secret, together |
| 5 | `OSIRIS_PAPER_WRITER_TOKEN` | paper writer → its callers |

Per variable:

1. Generate and stage as the *pending* value in the secret store:
   `python3 scripts/token_rotation.py generate --name OSIRIS_API_TOKEN`
   (for one admin role:
   `generate --name OSIRIS_ADMIN_TOKENS --admin-role operator`, then merge
   into the JSON role map in the secret store — every role needs a
   **distinct** token; a shared token fails admin config closed).
2. Promote pending → active in the secret store; restart the processes in
   the table order above so they re-read the environment.
3. Update clients/callers from the secret store; never by copying from
   terminal scrollback into a ticket.
4. Verify (§3). Only then revoke the old value in the secret store.

## 3. Verification

| Check | Expected |
| --- | --- |
| `GET /health` | 200 (unauthenticated by design) |
| Authenticated request with **new** token | 200 |
| Same request with **old** token | 401 |
| Admin route with each new role token | 200/403 per role, never 503 |
| `token_rotation.py check --env <env files>` | exit 0 |
| Logs since restart | no token values, no `admin_not_configured` |

503 meanings (fail-closed, not an outage to bypass):

- Production (`OSIRIS_ENV=production|prod`) with `OSIRIS_API_TOKEN` unset →
  **503** "must be configured in production" on API routes. Fix the env;
  do not downgrade `OSIRIS_ENV` to make it go away.
- Admin tokens unset/malformed/unknown-role/shared/too-short →
  **503 `admin_not_configured`** on `/admin/*`. Unknown *supplied* token on
  a configured service is 401 instead — that distinction tells you whether
  config or client is wrong.
- Research-lab gated routes similarly 503 on missing configuration, 401 on
  unknown bearer.

## 4. Rollback

If verification fails for a variable: restore its snapshot value in the
secret store, restart the same processes in **reverse** order, re-verify
old token accepted / `/health` 200, and record the failure in the filled
packet (negative results are evidence; do not delete and silently retry).
Do not roll back variables that already verified unless they depend on the
failed one (HMAC/gate secret pairs roll back together). If rollback was
needed because the new value may have been exposed, treat the old value as
suspect too and schedule a fresh rotation — rollback restores service, not
trust.

## 5. Calendar ops notes (XNYS / NSE coverage ends 2026-12-31)

- Seeded holiday/early-close data lives in
  `services/quant-api/src/osiris_api/exchange_holiday_calendar.json`
  (schema `osiris.exchange-holiday-calendar.v1`), loaded by
  `exchange_holiday_calendar.py`. XNYS coverage is 2024-01-01 →
  **2026-12-31** (source: NYSE/ICE 2024–2026 holiday & early-closings
  notice); NSE coverage is 2026-01-01 → **2026-12-31** (NSE circulars
  CMTR/71775 + CMTR/72260). There is no live circular feed.
- **Fail-closed behavior:** a local date outside a venue's coverage (i.e.
  from 2027-01-01 until refreshed) returns
  `exchange_calendar_out_of_range`, and unknown venue / naive timestamp
  returns `exchange_calendar_unavailable`; the paper path refuses rather
  than guessing a session. Early closes (XNYS 13:00 America/New_York)
  shorten a session; they are not holidays. Expect paper orders for 2027
  dates to be refused — that is the guard working, not a bug to patch
  around by extending dates without a source.
- **Refresh pointer (do before 2026-12-31, ideally Q4 2026):** obtain the
  next official NYSE holiday/early-closing notice and the next NSE trading
  -holiday circular; add them as new `sources` entries (publisher, title,
  published date, URL — the published date matters: a holiday only counts
  for decisions at/after its publication), extend each venue's
  `coverage_end`, append holidays/early closes inside the new coverage,
  and run the calendar tests
  (`services/quant-api/tests/test_exchange_holidays_416.py`,
  `test_exchange_calendar.py`) plus instrument-master reconciliation.
  Never copy BSE dates from NSE circulars, and never invent a holiday to
  make a date pass.
- Token/calendar interaction: none direct, but schedule calendar refresh
  and token rotation in separate windows so a 503/401 (auth) is never
  confused with a calendar refusal (`exchange_calendar_*`) during
  verification.

## 6. Completion record (fill the copy)

| Field | Fill in |
| --- | --- |
| Names rotated (names only) | |
| Verification results (§3 table) | |
| Old values revoked in secret store (Y/N, when) | |
| Rollback needed? (§4 record) | |
| Calendar coverage checked (venue → coverage_end) | |
| Artifact hashes (SHA-256) | |
| Operator sign-off / date | |
