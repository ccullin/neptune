# Neptune REST bridge for Home Assistant

Start **read-only**. Normal bridge requests use the saved Neptune session and do not launch Chromium. A person still needs to reauthenticate if Neptune expires or rejects the session. `cookie_expires_at` reports the saved `auth-session` cookie deadline when known; it does not reveal a JWT, guarantee the session will last that long, or establish Neptune's server-side timeout.

## Start the API and verify the integration

Production is a Debian LXC with Uvicorn on port 8000, an existing Python virtual environment and a systemd unit. Use the [separate production runbook](production.md) to deploy and verify it. Keep the service private; use TLS on untrusted networks because plain HTTP does not protect the bearer token. No Chromium is needed on the API server.

For local development, install `python -m pip install '.[api,playwright,test]'`, configure `NEPTUNE_API_TOKEN_FILE` (or `NEPTUNE_API_TOKEN`), then run `python -m uvicorn neptune.api:create_app --factory --host 127.0.0.1 --port 8000 --workers 1 --no-access-log`. The local bridge reads service settings and `NEPTUNE_HOME_PLAN_ID` from `.env.local` in its working directory; the process environment takes precedence. Run mocked tests with `python -m unittest discover -v`.

## API behavior

Every endpoint requires `Authorization: Bearer <bridge-token>`, including `/health`. The token is independent of Neptune. Responses never include session cookies, JWTs or raw portal response bodies. Times are UNIX seconds (UTC), or `null` if unknown.

| Request | Result |
|---|---|
| `GET /health` | Local liveness, no upstream request |
| `GET /status` | Current and pending plans, cost and subscribed speeds, state, action eligibility and reason, local 24-hour window if applicable, monitoring state and the last bridge attempt |
| `GET /auth/status` | `authenticated`, `reauthentication_required`, or `unknown` if access could not be verified; advertised cookie expiry and time of last verified access |
| `POST /away/on` | Try to enter Away Mode for the configured holiday service only |
| `POST /away/off` | Try to restore the configured `NEPTUNE_HOME_PLAN_ID` for that service only |

`/status` and `/auth/status` share a cache (`NEPTUNE_CACHE_SECONDS`, default 1800; 0 disables normal caching). While Neptune reports a pending plan, on-demand refreshes use at most `NEPTUNE_POLL_INTERVAL` seconds of cache; failures are cached for at most 30 seconds. During a bridge-initiated change, the client reads immediately after the single POST attempt and polls in the background (`NEPTUNE_POLL_INTERVAL=30`, `NEPTUNE_POLL_TIMEOUT=300` by default). The bridge publishes those observations to the cache. `/auth/status` returns 200 even when sign-in is required so Home Assistant can notify you; `/status` does not report stale values as current when a refresh fails.

Neptune’s `plan_change_held_reason` is checked in the plan and parent service routes. A non-empty message from either route blocks writes and appears unchanged in the relevant `eligibility.away_on.reason` or `eligibility.away_off.reason`, even for a change initiated directly in Neptune’s portal. If both routes report different holds, the plan route’s message is shown. The dashboard JSON shape is unchanged. The bridge never converts a date-only hold message into `eligibility.next_change_at`; that remains `null` while provider eligibility is held or unknown.

The unlocked wire format is not yet verified. The bridge accepts two explicit empty strings as the narrow no-hold signal; a missing field, null, undefined, malformed value, or only one empty string does not clear the check. If status reports unknown eligibility despite the portal allowing changes, capture both fields and their types from a sanitized GET; do not test by submitting a POST.

Writes return 403 while disabled, 409 for a conflict or safety block, and 202 after submission was attempted and the first status check ran. A 202 is **not** proof that the plan changed. Check `/status` for completion or an unconfirmed result; never send a second POST just because the first was slow. There are no automatic retries of a plan-changing POST. A restart stops in-memory polling but preserves the attempt and its safety window; later status reads can still observe the provider change.

## Home Assistant setup

Copy `homeassistant/neptune.yaml` into your Home Assistant configuration, for example `packages/neptune.yaml`. Enable packages via `homeassistant: {packages: !include_dir_named packages}` in `configuration.yaml` (merge with an existing `homeassistant:` block). Add these entries to Home Assistant's `secrets.yaml` and use the bridge's reachable private/TLS address:

```yaml
neptune_status_url: "http://BRIDGE_HOST:8000/status"
neptune_auth_status_url: "http://BRIDGE_HOST:8000/auth/status"
neptune_away_on_url: "http://BRIDGE_HOST:8000/away/on"
neptune_away_off_url: "http://BRIDGE_HOST:8000/away/off"
neptune_authorization: "Bearer YOUR_BRIDGE_TOKEN"
```

Check the Home Assistant configuration and reload/restart it. Add `sensor.neptune_current_plan`, `sensor.neptune_pending_plan`, `binary_sensor.neptune_plan_change_pending`, and `switch.neptune_away_mode` to a dashboard. If Home Assistant changed any generated entity IDs, adjust the references in the package. The template switch follows the observed current plan rather than assuming a request succeeded. The example persistent notification fires when Neptune rejects the session or its known cookie deadline is within 24 hours. It does not diagnose a network outage as an expired session.

### Releasing HA changes independently

The source files are `homeassistant/neptune.yaml` (package), `config/www/neptune-away-card.js` (module), and `homeassistant/dashboard.example.yaml` (resource and card snippets). Create an HA-only artifact from an approved commit, independent of the API release:

```sh
git archive --format=tar --output neptune-ha.tar APPROVED_COMMIT -- \
  homeassistant/neptune.yaml config/www/neptune-away-card.js homeassistant/dashboard.example.yaml
```

1. Confirm the HA installation type and authorized access path. It may be a different host or storage from the API. No HA deployment is implicit in an API release.
2. Back up only the affected HA package, dashboard module/resource, or automation definitions. Never export or replace `secrets.yaml` or the entire live configuration.
3. Stage only those files, check YAML/config using HA's installation-appropriate validator (for example `ha core check` on HA OS), and check the module with `node --check`. Inspect the Lovelace resource settings separately; do not include live tokens in the archive or logs.
4. For a JS module change, update the `/local/neptune-away-card.js?v=...` resource version and reload the client/browser. For backend YAML changes, determine the required reload or restart. Obtain separate approval before restarting HA.
5. Verify the observed Away Mode position, eligibility, reason, current plan, speeds, and cost without operating the switch. If there is a regression, restore only the affected HA files/resource version and repeat the applicable check/reload. Record the commit and result. For API-only releases let sensors refresh normally; no HA config change or restart is needed.

### Opting into writes later

Do not enable writes just to test deployment. Only for a separately approved live test, set `NEPTUNE_ENABLE_PLAN_CHANGES=true` and the exact `NEPTUNE_HOLIDAY_SERVICE_LABEL`, then restart the systemd service with approval. A bearer-authorized POST is treated as the operator's confirmation; anyone with this bearer token can command the switch when writes are enabled. The CLI stays read-only.

The client rechecks the actual subscription, pending plan, and provider hold via a fresh GET immediately before writing; cached dashboard eligibility is not used for submission. It also keeps the rolling 24-hour local guard, including for ambiguous submissions. This may hold longer than Neptune’s calendar-day rule; keep it until the unlocked response, provider boundary, and retry behavior are verified. It does not snapshot the active plan when switching Away Mode on. `away/off` requires Away Mode and an explicitly configured `NEPTUNE_HOME_PLAN_ID`; it works even if the bridge did not enable Away Mode. Older plan-state files retain their safety timestamps, but any previously saved plan is ignored. Real writes through the bridge have not been tested.
