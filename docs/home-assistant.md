# Neptune REST bridge for Home Assistant

Start **read-only**. Normal bridge requests use the saved Neptune session and do not launch Chromium. A person still needs to reauthenticate if Neptune expires or rejects the session. `cookie_expires_at` reports the saved `auth-session` cookie deadline when known; it does not reveal a JWT, guarantee the session will last that long, or establish Neptune's server-side timeout.

## Deploy on Linux with Docker Compose

1. On the host, copy `.env.bridge.example` to `.env.bridge`. Set the holiday service ID (the path segment in the Plan URL, not the AVC). If you set a service label, use the exact label from CLI status. Set `NEPTUNE_UID` and `NEPTUNE_GID` to the Linux owner of the state directory (`id -u` / `id -g`). Leave `NEPTUNE_ENABLE_PLAN_CHANGES=false`.

   To set the target for switching Away Mode off, add `NEPTUNE_HOME_PLAN_ID=NBN-500-50` (or your intended home plan ID). You can put it in `.env.bridge`, or keep it in `.env.local` and pass `--env-file .env.local --env-file .env.bridge` to the Compose commands. Recreate the bridge to apply configuration changes. Do not put the bridge token or Neptune cookies in either file.

2. In the checkout on the host, create the private bind mount and a separate bridge bearer token. Generate it once; rotating it also requires updating the Home Assistant secret.

   ```sh
   mkdir -p bridge-data
   chmod 700 bridge-data
   (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > bridge-data/api-token)
   chmod 600 bridge-data/api-token
   ```

3. On your trusted desktop, sign in with the existing `python cli.py --live login` for the same holiday service. Transfer `~/.neptune/storage-state.json` securely to the host, without pasting its contents. Installing as a private temporary file then renaming avoids partial reads during reauthentication. For example, **if the login file and bridge checkout are on the same host**:

   ```sh
   install -m 600 "$HOME/.neptune/storage-state.json" bridge-data/storage-state.new
   mv -f bridge-data/storage-state.new bridge-data/storage-state.json
   ```

   For a different host, use SSH/SCP into the private directory and finish with `chmod 600` and the same rename on the Linux host. Do not overwrite `plan-state.json` during reauthentication. The runtime user must own the auth and plan-state files. Replacing the session file invalidates the cached result without a restart. Neptune may reject a session on a different network or device; if so, report the failure or ask Neptune for supported automation access rather than trying to evade it.
4. Start the bridge and verify liveness:

   ```sh
   docker compose --env-file .env.bridge up -d --build
   docker compose --env-file .env.bridge exec neptune-bridge python -m neptune.healthcheck
   ```

   Health checks test only the local, bearer-protected API. They do not contact Neptune and remain healthy when the Neptune session needs sign-in. For a read-only end-to-end check from the Docker host (Bash/Zsh):

   ```sh
   printf 'header = "Authorization: Bearer %s"\n' "$(< bridge-data/api-token)" |
     curl --fail-with-body --config - http://127.0.0.1:8080/status
   ```

The default port binding is loopback only. If Home Assistant is elsewhere, use a private host IP or an HTTPS reverse proxy reachable by Home Assistant. Use TLS on untrusted networks: plain HTTP does not protect the bearer token. Firewall the bridge to Home Assistant/trusted hosts and do not expose it to the internet. The image contains application code and Playwright's HTTP driver, not Chromium, `.env.local`, cookies, the API token, or change state. Keep `bridge-data/` owner-only and back up the durable plan state securely. Run one bridge worker/replica against the state directory.

For local development outside Docker, install `python -m pip install '.[api,playwright,test]'`, export the holiday settings plus `NEPTUNE_API_TOKEN_FILE` (or `NEPTUNE_API_TOKEN`), then run `python -m uvicorn neptune.api:create_app --factory --host 127.0.0.1 --port 8080 --workers 1 --no-access-log`. The local bridge reads service settings and `NEPTUNE_HOME_PLAN_ID` from `.env.local` in its working directory; process environment variables take precedence. Its default session and plan-state locations are under `~/.neptune`; override them with `NEPTUNE_SESSION_DIR` and `NEPTUNE_STATE_FILE` when needed. Run the mocked tests with `python -m unittest discover -v`.

## API behavior

Every endpoint requires `Authorization: Bearer <bridge-token>`, including `/health`. The token is independent of Neptune. Responses never include session cookies, JWTs or raw portal response bodies. Times are UNIX seconds (UTC), or `null` if unknown.

| Request | Result |
|---|---|
| `GET /health` | Local liveness, no upstream request |
| `GET /status` | Current and pending plans, cost and subscribed speeds, state, action eligibility, next 24-hour window if known, monitoring state and the last bridge attempt |
| `GET /auth/status` | `authenticated`, `reauthentication_required`, or `unknown` if access could not be verified; advertised cookie expiry and time of last verified access |
| `POST /away/on` | Try to enter Away Mode for the configured holiday service only |
| `POST /away/off` | Try to restore the configured `NEPTUNE_HOME_PLAN_ID` for that service only |

`/status` and `/auth/status` share a cache (`NEPTUNE_CACHE_SECONDS`, default 1800; 0 disables normal caching). While Neptune reports a pending plan, on-demand refreshes use at most `NEPTUNE_POLL_INTERVAL` seconds of cache; failures are cached for at most 30 seconds. During a bridge-initiated change, the client reads immediately after the single POST attempt and polls in the background (`NEPTUNE_POLL_INTERVAL=30`, `NEPTUNE_POLL_TIMEOUT=300` by default). The bridge publishes those observations to the cache. `/auth/status` returns 200 even when sign-in is required so Home Assistant can notify you; `/status` does not report stale values as current when a refresh fails.

Writes return 403 while disabled, 409 for a conflict or safety block, and 202 after submission was attempted and the first status check ran. A 202 is **not** proof that the plan changed. Check `/status` for completion or an unconfirmed result; never send a second POST just because the first was slow. There are no automatic retries of a plan-changing POST. A restart stops in-memory polling but preserves the attempt and its safety window; later status reads can still observe the provider change.

## Home Assistant setup

Copy `homeassistant/neptune.yaml` into your Home Assistant configuration, for example `packages/neptune.yaml`. Enable packages via `homeassistant: {packages: !include_dir_named packages}` in `configuration.yaml` (merge with an existing `homeassistant:` block). Add these entries to Home Assistant's `secrets.yaml` and use the bridge's reachable private/TLS address:

```yaml
neptune_status_url: "http://BRIDGE_HOST:8080/status"
neptune_auth_status_url: "http://BRIDGE_HOST:8080/auth/status"
neptune_away_on_url: "http://BRIDGE_HOST:8080/away/on"
neptune_away_off_url: "http://BRIDGE_HOST:8080/away/off"
neptune_authorization: "Bearer YOUR_BRIDGE_TOKEN"
```

Check the Home Assistant configuration and reload/restart it. Add `sensor.neptune_current_plan`, `sensor.neptune_pending_plan`, `binary_sensor.neptune_plan_change_pending`, and `switch.neptune_away_mode` to a dashboard. If Home Assistant changed any generated entity IDs, adjust the references in the package. The template switch follows the observed current plan rather than assuming a request succeeded. The example persistent notification fires when Neptune rejects the session or its known cookie deadline is within 24 hours. It does not diagnose a network outage as an expired session.

### Opting into writes later

Do not enable writes just to test deployment. Only for a separately approved live test, set `NEPTUNE_ENABLE_PLAN_CHANGES=true` and the exact `NEPTUNE_HOLIDAY_SERVICE_LABEL`, then recreate the container. A bearer-authorized POST is treated as the operator's confirmation; anyone with this bearer token can command the switch when writes are enabled. The CLI stays read-only.

The client rechecks the actual subscription and pending plan before writing and reserves a conservative rolling 24-hour window even on ambiguous submissions. Changes made elsewhere may not be visible or reflected in the local guard. It does not snapshot the active plan when switching Away Mode on. `away/off` requires Away Mode and an explicitly configured `NEPTUNE_HOME_PLAN_ID`; it works even if the bridge did not enable Away Mode. Older plan-state files retain their safety timestamps, but any previously saved plan is ignored. Real writes through the bridge have not been tested.
