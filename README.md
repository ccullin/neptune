# Neptune Internet plan PoC

The CLI reads the configured holiday subscription using a saved Playwright session. Fixture reads remain offline, service discovery is not implemented, and CLI `--execute` remains disabled.

## Home Assistant REST bridge

The optional FastAPI bridge reuses the CLI's saved browser session without opening Chromium for normal requests. It has bearer-protected health, subscription, authentication and Away Mode endpoints, with a 30-minute status cache by default. **Bridge writes are disabled by default, and the write path has been tested only with mocks.** See the [Proxmox/LXC production runbook](docs/production.md), the [Home Assistant deployment guide](docs/home-assistant.md), and the tracked [HA package](homeassistant/neptune.yaml) and [dashboard card](config/www/neptune-away-card.js).

## Read the current plan

Use Python 3.11+ on macOS or Linux. Create `.env.local` beside `cli.py`. Use the holiday service ID from its Plan page URL (`/portal/internet/{service_id}/plan`):

```dotenv
NEPTUNE_HOLIDAY_SERVICE_ID='replace-with-the-holiday-service-id'
# Optional; use the exact portal label if set:
NEPTUNE_HOLIDAY_SERVICE_LABEL='Holiday House'
# Required to restore from Away Mode; use your intended home plan ID:
NEPTUNE_HOME_PLAN_ID=NBN-500-50
```

The CLI automatically reads these settings and the optional `NEPTUNE_SERVICE_ID` from `.env.local`. Only the holiday ID is required for `status`. Environment variables override the file, and `--service-id` overrides `NEPTUNE_SERVICE_ID` without bypassing the holiday-only check. Use `NAME=value` assignments, not shell commands; quote labels with spaces. `.env.local` is gitignored and should not contain credentials, cookies, or tokens.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install '.[playwright]'
.venv/bin/python -m playwright install chromium
.venv/bin/python cli.py --live login
.venv/bin/python cli.py --live status
.venv/bin/python cli.py --live status --json
```

Complete sign-in and any browser prompts in Chromium. Once the portal opens, the CLI checks the configured holiday plan endpoint directly and saves the session only if the response identifies the intended subscription. You do not need to open the service or Plan tab. If sign-in does not take you to the portal, open `https://www.neptune.net.au/portal` in that tab. The service ID is the path segment between `/internet/` and `/plan`, not the AVC number. You can optionally set `NEPTUNE_HOLIDAY_SERVICE_LABEL` to the exact service name for an additional read check. `NEPTUNE_SERVICE_ID`, if set, must match the holiday ID for live reads.

A later `status` uses Playwright’s HTTP request context with the saved portal cookies. It issues only a GET to the exact holiday plan endpoint, with normal TLS verification and no redirects or retries. If access is denied, redirected, or challenged, rerun `--live login`; if the request context still gets blocked, report that result. The PoC does not attempt to get around a challenge. No automatic renewal is assumed. JSON auth failures include `interactive_required: true`.

If login reports a **service** or **plan** loader error in a terminal, it leaves Chromium open for inspection and does not save new session state. Check that the configured ID matches the holiday service URL. If necessary, open the Plan tab to see whether the portal itself shows the plan or an error, then close the tab. The CLI does not print the provider’s response body or error text.

`--live logout` removes the local session file and does not require Playwright, a service ID, or a network connection. It does **not** invalidate the server session. To revoke that session, use Neptune’s session controls if available or ask Neptune support; signing out in another browser may only end that browser’s session. Only portal cookies are saved to `~/.neptune/storage-state.json` (`0600` in an owner-only directory). Use `--session-dir` or `NEPTUNE_SESSION_DIR` for a different private directory. Treat the file as a credential: do not share it, sync it, copy it into the repo or enable Playwright debug logging. Passwords and identity-site storage are never saved by the tool. No macOS Keychain integration is required for the browser flow.

## Run offline

Fixture tests have no runtime dependencies and never contact Neptune.

```bash
set -a; source .env.example; set +a
python3 cli.py status
python3 cli.py --fixture tests/fixtures/pending-away.data status --json
python3 cli.py away --dry-run
python3 -m unittest discover -v
```

`--fixture`, `--live`, and `--service-id` go before the command; `--json` works before or after. `--live` ignores `NEPTUNE_FIXTURE`. The example config uses fictional identifiers and is not loaded automatically.

`status` reports **Away Mode: On/Off** and **Plan change available: Yes/No** for the relevant action only. When blocked, it shows Neptune's original hold message or the local safeguard reason. If the subscription is readable but Neptune returns an invalid hold value, it reports eligibility as **Unknown** with a technical error. A known local safety window end is shown separately and is not a provider cutoff. The CLI shares the REST bridge's client rules, but does not report the running bridge's write-enable flag or in-flight monitoring state. It remains read-only.

`status --json` adds `eligibility` with `away_on`, `away_off`, and `next_change_at`, matching the REST field names. The existing top-level fields, including `subscription`, `state`, `last_local_attempt_at`, `away_on`, `away_off`, and `next_change_at`, are unchanged. `next_change_at` is an epoch timestamp only when the local safety window is known and the provider hold is clear; a date-only Neptune message leaves it `null`. A failed read exits nonzero with `state: "unknown"` and a safe error message. Explicit status output can include the service ID and label; treat it as private for real accounts.

`away` and `restore` are dry-run only in the CLI. Restore requires current Away Mode and an explicitly configured `NEPTUNE_HOME_PLAN_ID`; it will not guess. The exact holiday label must be configured for planning changes. `services` remains unavailable because discovery is unverified.

## Evidence and assumptions

| Item | Status |
|---|---|
| `GET /portal/internet/{service_id}/plan.data`, `text/x-script`, `x-remix-response: yes`, the three route keys and the example plan fields | Browser observations supplied by the user; raw capture not yet supplied |
| POST to the same URL with `subId=SUBSCRIPTION#{service_id}`, `planID=SLC-NBN-10-10`, `action=update`, same-origin `Origin` and plan page `Referer` | Away Mode request observed in the browser; no CSRF field in the observed form, which does not rule out other CSRF checks |
| Restore POST and its response; POST acceptance, errors and async completion | Not verified with Neptune. The PoC reuses the observed form and uses `NEPTUNE_HOME_PLAN_ID`, not a hardcoded `NBN-500-50` |
| GET schema | The public [route manifest](https://www.neptune.net.au/assets/manifest-151c0148.js) and its service/plan components show `data.sub` in both loaders, service `sub.id` and `sub.label`, and plan `sub.plan`. The published [pending-change helper](https://www.neptune.net.au/assets/relocation-CT9Dvtku.js) checks `sub.pending_plan_id` even when plan details are absent. The raw authenticated envelope, idle field representations, and timestamp semantics still need a capture. |
| Rate limit | Live GETs and the portal confirmed a non-empty `plan_change_held_reason` when held and omission from both subscription objects when clear. A hold from either blocks writes, including changes made directly in the portal. A date in the message does not establish a cutoff time or timezone. |
| Direct HTTP authentication | No supported customer API was found on the public [site](https://www.neptune.net.au/) or [help centre](https://help.neptune.net.au). Neptune’s public Sign In link `/auth/ory/login` returned a 302 to `identity.neptune.net.au/login`. That confirms the browser entry point only, not an API auth contract. A password-only exchange, CSRF checks, renewal and server invalidation remain unverified. |
| Service discovery | No discovery endpoint or response contract verified; no discovery requests are made. |

The supplied indexing example matches the **Turbo Stream 2.x** wire format. The decoder was checked against the public [`turbo-stream` 2.4.1](https://www.npmjs.com/package/turbo-stream/v/2.4.1) package and [`@remix-run/server-runtime` 2.17.2](https://www.npmjs.com/package/@remix-run/server-runtime/v/2.17.2) Single Fetch code. It handles indexed keys/values, arrays, shared and cyclic references, numeric/null/undefined/hole sentinels, standard tags, known Remix tags, and deferred value/error frames. JS-specific types like `Map`, `Date` and `RegExp` are inert values; no JavaScript is executed. Unknown tags, malformed/truncated streams and over-limit responses are rejected. Compatibility with Neptune’s exact version and payload is unverified. The checked-in `.data` files use fictional data, not account captures. The synthetic unrestricted fixtures omit `plan_change_held_reason`, matching the verified provider format.

## Change safeguards

- Execution in the client requires a write-enabled transport, `execute=True`, and an affirmative confirmation callback that receives the exact service ID, label, current plan and target. The client re-reads status after confirmation and checks the response ID and configured **holiday** ID and exact label. Do not configure the primary residence as the holiday service.
- Pending changes and duplicate targets are blocked. A fresh, uncached GET after confirmation rechecks the matched subscriptions and provider hold before submitting. A non-empty reason on either route blocks the request. Each route must omit the hold field or report an explicit empty string for the provider check to clear. Null, undefined, or malformed values are technical eligibility failures and keep writes blocked.
- The rolling 24-hour guard is unchanged. It uses the local last attempt and any reported start timestamp, conservatively including ambiguous or rejected attempts, and can be stricter than Neptune’s calendar-day rule. Keep one authoritative state file; do not delete or move it to reset the guard.
- Before the POST, the client atomically persists the attempted change in `~/.neptune/plan-state.json` by default. It does not snapshot the current plan when entering Away Mode. The parent must be owner-only; state and lock files are `0600`. The file is bound to one service. This is operational state, **not** credential storage. Local locking prevents overlapping reservations that share the same file; it is not a distributed lock.
- A POST is sent at most once per execution. Even after timeout, the client checks status instead of replaying it. A read-side match on **both** active target and no pending change confirms completion. The defaults poll every 30 seconds for up to about five minutes after submission. A readable pending transition can be reported while completion is unconfirmed; unreadable or contradictory outcomes stay unknown. A definite HTTP submission rejection plus a read showing the target did not become active is reported as failed, not interpreted as a provider event-history entry. Never assume success based on HTTP 200.
- If the house is already on Away Mode when this tool first runs, restore can target the configured `NEPTUNE_HOME_PLAN_ID` without a prior bridge-managed Away activation. Verify the intended plan before setting it; the 24-hour guard and other checks still apply.

## Remaining account validation

1. Interactive login and a live Away Mode read were confirmed on the user's Mac. Session lifetime and reuse from a separate Linux host still need observation. If access is denied, check reauthentication in the normal browser; a cookie expiry date does not prove the server session will last that long.
2. If the schema does not match, supply a **sanitized response body** from DevTools → Network → holiday `plan.data`, ideally one idle and one pending. Replace personal details, account/service/network identifiers and addresses consistently without changing slot indices, key references, tags, types or line breaks. Do not send a HAR, `Copy as cURL`, headers, tokens, query secrets or even copies of the private session file. Keep raw captures outside the repository.
3. Ask Neptune whether there is a documented customer API or supported automation method. If one exists, the `AuthProvider` and `Transport` interfaces can be replaced without changing the plan logic. No session renewal or CSRF contract is assumed.
4. Verify the bridge and Home Assistant sensors read-only first. **No live POST without separate Phase 3 approval**, confirmation of the provider change window, and a verified `NEPTUNE_HOME_PLAN_ID`.
