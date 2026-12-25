# Neptune production release runbook

The MacBook connects by SSH to the Proxmox node, then uses `pct` to reach Debian LXC **105** (`neptune-api`). No SSH server is required inside the LXC. Use the ignored `.neptune-deploy.json` for the local SSH target and the expected private IP, unit, user and paths. Start with `.neptune-deploy.example.json`; the example address is a placeholder. Do not scan for substitute hosts or weaken host-key checks.

The bridge runs as `neptune` through `/etc/systemd/system/neptune-api.service`, with `/opt/neptune/app` as its working directory and `/opt/neptune/venv/bin/uvicorn neptune.api:create_app --factory --host 0.0.0.0 --port 8000`. Keep port 8000 private. This procedure does not modify the systemd unit, firewall, packages, or saved session. In particular, never delete/replace:

- `/opt/neptune/config/.env`
- `/opt/neptune/data/storage-state.json`
- `/opt/neptune/data/plan-state.json`

The application uses the Playwright HTTP driver. Chromium and the Python test extra are not needed on the server.

## Access from the MacBook

Use a local SSH alias with `StrictHostKeyChecking yes`, `UpdateHostKeys no`, no agent forwarding, and a private control socket directory. The current local configuration is in `~/.ssh/neptune-deploy.conf`; the alias is `proxmox-neptune`. To verify a new or changed host key, obtain its Ed25519 fingerprint **from the Proxmox console over an independent trusted path**:

```sh
ssh-keygen -E sha256 -lf /etc/ssh/ssh_host_ed25519_key.pub
```

Compare it with the existing known-hosts key and the offered fingerprint. A keyscan is not proof of identity on its own. Stop on any mismatch or unexpected key change; don't auto-accept a new fingerprint.

The assistant's command runner does not have an interactive password prompt. In **Mac Terminal** (not chat), open a short-lived authenticated SSH master when requested:

```sh
mkdir -p -m 700 ~/.ssh/neptune-control
ssh -F ~/.ssh/neptune-deploy.conf -o ControlMaster=yes -NfT proxmox-neptune
ssh -F ~/.ssh/neptune-deploy.conf -O check proxmox-neptune
ssh -F ~/.ssh/neptune-deploy.conf -o BatchMode=yes proxmox-neptune 'pct status 105'
```

Enter the password only into OpenSSH. Do not add `-M` to `-o ControlMaster=yes`; specifying master mode twice selects `ControlMaster ask`, and a detached master cannot prompt for a new session. `-O check` only proves the socket is open; the `pct` probe proves it can run a command. The deployment script uses strictly verified, noninteractive SSH and can reuse that local socket. Close it after the approved checks/deployment:

```sh
ssh -F ~/.ssh/neptune-deploy.conf -O exit proxmox-neptune
```

This interim session grants root capabilities for its lifetime; keep it open only while needed. **Do not install an unrestricted persistent root key.** A preferred future setup is a dedicated passphrase-protected key (use the macOS SSH agent), attached to an unprivileged Proxmox deploy account and a reviewed forced-command gateway. The gateway should fix CT 105 and allow only named read/deploy/rollback operations with bounded checked artifacts; it must not accept arbitrary `pct exec`, arbitrary shell scripts, or commands for other guests. Restrict forwarding/PTY and source network where practical. Design and obtain explicit approval for the remote account, gateway and public-key installation before creating persistent privileged access. The current root-session transport is not that gateway. If approved later, generate the key locally in Terminal with `ssh-keygen -t ed25519 -C neptune-deploy -f ~/.ssh/id_ed25519_neptune`, choosing a passphrase; never copy the private key to the server or this project.

## Release workflow

1. Update the checkout using normal Git review; never force-push. Test with `.venv/bin/python -B -m unittest discover -v`; install `.[api,playwright,test]` locally if needed. Review changes and fixtures for secrets or identifiers. The runtime allowlist is `README.md`, `pyproject.toml`, `cli.py`, and tracked regular `neptune/*.py`. Home Assistant files, tests, environment files, credentials and local caches are not transferred.
2. Present the proposed commits before committing/pushing. A preview may use uncommitted changes, but an actual deploy requires a tested, identifiable Git commit. Use a commit SHA when requesting deployment so it cannot silently change with the branch.
3. Obtain the interactive SSH master when no authorized key is installed, then run:

   ```sh
   ./deploy.sh --status
   ./deploy.sh --dry-run --ref APPROVED_CANDIDATE_SHA
   ```

   Without `--ref`, `--dry-run` can inspect the current working-tree candidate but gives no approval code for uncommitted source. The dry run uses Git and the Mac virtualenv for tests. It verifies the CT name/address, current app, service user and unit, disk capacity, authenticated GETs on port 8000, runtime imports, and production dependency compatibility. It does not stage or write to production, install dependencies, or restart anything. The verification uses the existing token from the running service inside the LXC, with no token or raw payload in output. Unrecognized provider messages are withheld; the known date-only restriction is returned verbatim.
4. Present the candidate SHA, current deployed version (or unversioned content digest), list of files, dependency and disk checks, backup location, estimated downtime (one systemd restart), verification procedure, and rollback plan. **Stop for explicit production approval.** A separate approval is needed for any dependency change; if the existing venv is incompatible, this workflow stops rather than installing anything.
5. After approval only, run `./deploy.sh --ref APPROVED_SHA --approve CODE` using the code that matches the reviewed dry run. The script repeats the test and production checks and rejects drift in the current runtime source. It takes a deployment lock, stages and imports the approved application using the existing venv as the service user, renames the prior application into a private timestamped backup, and swaps the staged app into place before restarting. The staging directory is on the same filesystem as the application. No `.env` or session data is copied. Neither the CLI nor any deployment check executes a live plan-changing POST.
6. Check authenticated `/health`, `/status` and `/auth/status`, service status, the port and journal error count. These results are printed in sanitized form; they are recorded locally in `/opt/neptune/.neptune-deploy/last-deployment.json` with commit and time. Report the actual eligibility at deployment time, not a hardcoded expected date. Let HA sensors refresh. Verify the card retains its actual switch position while blocked, shows the reason, and displays plan/speed/cost. Don't restart HA or operate the switch. See [the independent HA procedure](home-assistant.md) for future HA-only releases.

## Rollback

Deployments and manual rollbacks both back up the replaced **application only** under `/opt/neptune/.neptune-deploy/backups/<UTC-ID>/app`. Older installs without a release marker are identified by a source digest. Metadata includes the original version, time and dependency inventory. The tool retains the five newest tool-managed backups by default (configurable); it does not remove unrelated backups.

An error after switching triggers an immediate attempt to restore and restart the previous app, followed by the same read-only API verification. The result reports the original failure, sanitized journal error count and whether rollback was verified. If a transfer or shutdown interrupts the operation, check `--status` and the last-deployment record before any retry. Never assume failure means the process stopped before switching; do not run a plan-changing request to test it.

For a manually approved rollback use a known backup ID (or `latest`):

```sh
./deploy.sh --rollback-plan BACKUP_ID
./deploy.sh --rollback BACKUP_ID --approve CODE
```

Rollback uses the unchanged venv and validates the restored app. If dependencies changed outside this tool or the application/backup directory is missing or inconsistent, stop and inspect inside the console before doing manual recovery. Do not restore the configuration, session or plan-state files from any application backup. Do not delete the 24-hour safety-state file. No production deployment or HA reload is triggered automatically by a commit or push.
