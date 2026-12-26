# Neptune project briefing

Start with `git status --short --branch` and review the working tree before editing. Preserve unrelated changes. Read [README.md](README.md) for development, [docs/production.md](docs/production.md) for SSH, releases and rollback, and [docs/home-assistant.md](docs/home-assistant.md) for the API contract and separate HA release procedure.

## What this project does

- `cli.py` is read-only against the live Neptune portal. `python cli.py --live status` reads the configured holiday subscription and shows eligibility for the relevant Away Mode action. `status --json` also retains both action rules. Use the service ID from the Plan URL, not the AVC number.
- `neptune/parser.py` and `neptune/decoder.py` interpret Neptune Single Fetch data. `neptune/client.py` owns the shared plan-change rules; the CLI and `neptune/api.py` should not duplicate them. The REST API adds its own enablement and monitoring gates. Preserve JSON compatibility for existing CLI, API, and HA consumers.
- Interactive Playwright login saves a private session. Normal reads use Playwright's HTTP driver without opening Chromium. A cookie expiry is advisory; Neptune can end the session earlier. No supported unattended login or renewal has been established.
- HA sources are `homeassistant/neptune.yaml`, `config/www/neptune-away-card.js`, and `homeassistant/dashboard.example.yaml`. The HA release is independent of the API release. An API-only change should not update or restart HA.

## Safety and eligibility

- Never send a live plan-change POST during development, tests, deployment, smoke checks, or rollback. A real plan change needs separate explicit approval for the intended holiday service and plan. Never operate the HA toggle as a verification step.
- A non-empty `plan_change_held_reason` in either validated subscription object blocks a change; keep the original message. Omission or an explicit empty string in each object is clear. Null, undefined, malformed values, or mismatched subscription IDs do not authorize writes. Don't infer a precise timestamp from a date-only hold message.
- Preserve the rolling 24-hour local guard, production write-enable setting, authentication and service checks, pending-change and duplicate protection, and fresh uncached eligibility GET immediately before the one-shot POST. Never automatically retry that POST. Restore targets the configured `NEPTUNE_HOME_PLAN_ID`, not a guessed or previously saved plan.
- Do not expose or commit secrets, cookies, tokens, private keys, live HA configuration, or raw Neptune responses. Keep `.env.local`, `.neptune-deploy.json`, local sessions and live HA secrets private. Use sanitized, fictional fixtures and mocked transports in tests.

## Local development and release

```sh
.venv/bin/python -B -m unittest discover -v
.venv/bin/python -m pip check
git diff --check
```

Install `.[api,playwright,test]` in the local venv as needed. If touching the card, also run `node --check config/www/neptune-away-card.js`; validate any changed HA YAML with the appropriate HA tooling before a separately approved HA release.

Present the intended changes and obtain approval before committing/pushing. Don't force-push or automate production deployment from Git. Dry-run the **exact committed SHA** with `./deploy.sh --dry-run --ref SHA`, report the checks and rollback plan, then obtain separate production approval before using the dry-run approval code. `--status` is read-only. For manual rollback, preview with `--rollback-plan` and obtain approval before `--rollback`. Follow the production runbook rather than improvising remote commands.

## Production handoff

- MacBook → verified `proxmox-neptune` SSH target → `pct` → Debian CT **105** (`neptune-api`). The API runs on port **8000** via systemd, using `/opt/neptune/app` and `/opt/neptune/venv`. There is no image-based deployment. Use the protected local deploy config instead of hardcoding host settings.
- No persistent deployment key was installed. If no SSH session is available, ask the owner to open the temporary master in Mac Terminal as documented; never ask for a password in chat. Keep host-key verification enabled. Close the temporary session when done. Changes to remote access require separate approval.
- Never overwrite `/opt/neptune/config/.env`, `/opt/neptune/data/storage-state.json`, or `/opt/neptune/data/plan-state.json`. App backups are separate and must not restore those files. Keep the existing venv unchanged if compatibility checks pass. Verify with authenticated GETs only and do not log raw payloads or credentials.
- Last verified release: `32db950` (85 tests passed). After its deployment, production reported Away Mode **On**, no pending change, and `away_off.allowed: true`. Application rollback backup: `20261225T235702Z-55c4e343274f`. This is historical context, not current eligibility; check live status only when appropriate. No live plan-change POST or HA deployment was performed for that release.
