# Operations and recovery

Operator procedures for the Pi. Prefer systemd units over direct helper calls: they load credentials and run `homelab resume` after a failed or killed run.

## S3 backup repository

The Pi backs up to `s3:https://s3.hoogstraat.eu/backups/restic` on Garage (region `us-east-1`, path-style access, normal TLS verification). The bucket has a 1 TiB quota and no lifecycle expiration. Missing or unreachable backup configuration blocks host updates.

Use a dedicated private bucket/prefix and scoped credentials: ListBucket, GetObject, PutObject and DeleteObject. Keep TLS verification on; with a private CA, use restic's certificate configuration.

Recovery inputs live in `/var/lib/homelab/credentials` (root:root 0700, files 0600):

- `backup.env`: from `configs/backup.env.example`; endpoint, bucket/prefix and region only.
- `s3-credentials`: AWS shared-credentials INI from `configs/s3-credentials.example`.
- `restic-password`: high-entropy repository password.
- `age.key`: SOPS identity that decrypts `secrets/*.enc.env`.

systemd passes the password and S3 file via `LoadCredential=`; do not put keys or `RESTIC_PASSWORD_FILE` in `backup.env`. Independent copies of the restic password, S3 credentials and age key are kept privately on the operator Mac, outside Git. Without the restic password the backups cannot be read.

Manual restic session:

```sh
sudo -i
set -a; . /var/lib/homelab/credentials/backup.env; set +a
export RESTIC_PASSWORD_FILE=/var/lib/homelab/credentials/restic-password
export AWS_SHARED_CREDENTIALS_FILE=/var/lib/homelab/credentials/s3-credentials
restic snapshots --tag homelab
restic check
```

Run `restic init` only for a new, empty repository. A new device keeps its timers stopped until the first backup and restore drill pass.

## Maintenance

| Unit | Schedule | Operation |
| --- | --- | --- |
| `bootc-fetch-apply-updates.timer` | Daily 04:00 | `update-host`: clear stale restic locks, cold backup + retention (7 daily, 4 weekly, 12 monthly by host and tag), weekly `restic check --read-data-subset=5%` (nightly again after a failure), prune unused images older than 7 days; then if `bootc upgrade --check` finds a new host image (or a leftover staged one): `bootc upgrade` (stage), pull every pinned app image of the staged deployment, reboot. A failed run retries twice, 30 minutes apart |
| `homelab-watch.timer` | Every 5 minutes | `watch`: heal, then alert ([Alerts](#alerts)); pings the healthchecks.io dead-man's switch |

Updates run without manual steps. Renovate runs every four hours and again whenever a Renovate PR's checks finish, and opens PRs for image pins in the Quadlets and Containerfiles; digest, patch and minor updates merge as soon as CI (host build or patched image build, image scan) passes, major updates wait for review. Image updates have no minimum release age: registries rarely give Renovate a release timestamp, so it would hold them forever. GitHub Actions take digest and patch updates the same way after 3 days. A new Fedora release replaces the base image tag 30 days after general availability, without review. The image scan runs nightly at 06:23 UTC and opens one issue per fixable critical finding and closes it once a successful scan no longer finds it. Patched images in `images/` are rebuilt and re-pinned automatically after each change, and nightly when their OS packages have updates ([patched application images](patched-application-images.md)). The host image rebuilds on every push to `main` and nightly at 21:17 UTC to pick up Fedora package updates (`dnf upgrade`); the nightly run skips the build when `main` already has a published image and `dnf check-update` finds nothing for it. The Pi backs up every night at 04:00 and installs a new host image only when one is available; nights without one cause no upgrade or reboot. Renovate runs in GitHub Actions (`.github/workflows/renovate.yaml`) with the `RENOVATE_TOKEN` secret, a fine-grained PAT for this repository with read/write Contents, Commit statuses, Issues, Pull requests and Workflows; renew it before it expires. `podman-auto-update.timer` is disabled.

A backup stops stateful writers for the whole restic scan/upload, then resumes them (purely stateless `cloudflared` and `socket-proxy` stay up). Home Assistant gets 60 s to stop cleanly; an unclean stop or remaining writer aborts the capture. Recovery intent is written to `/var/lib/homelab/maintenance/paused-units.json` before stopping anything and is excluded from backups. `homelab-recover.service` replays it at boot. Recovery waits up to 300 s for units to be active, HA HTTP, a Matter `get_nodes` reply and an attached OTBR role; failure keeps the intent and blocks pruning and updates. Do not delete the manifest to bypass a failed restart; inspect the journal and run `sudo /usr/libexec/homelab resume`.

Backups cover `/var/lib/homelab/{apps,credentials,recovery,maintenance}`, Bluetooth pairings, NetworkManager profiles, machine ID, SSH host keys, `/etc/containers/systemd`, registry auth and fstab. Ciphertext and defaults come from the host image. Cloudflare and other SaaS state need their own account recovery.

Secret changes: update the ciphertext in Git and ship the host image; the next bootc update reboots into it and `homelab-prepare.service` stages the new files under `/run/homelab/secrets/current/<app>`.

## Alerts

The system heals first and reports only what stays broken and needs the owner. Each incident sends one Telegram message when it opens and one `✅ Resolved` when it clears; undelivered messages are retried. Nothing is sent for successful runs, merges or single restarts.

Self-healing that runs before any alert:

- Containers restart forever (`Restart=always`, 30 s apart). Apps with a `HealthCmd` are killed when the check fails (`HealthOnFailure=kill`), then restarted.
- Apps left stopped by an interrupted backup are resumed by `homelab watch` every 5 minutes.
- A failed nightly run retries twice. Stale restic locks are cleared before each backup.
- A filling disk gets every unused image pruned.
- CI: a failed run on `main` or on a Renovate branch is rerun once, 20 minutes later. The nightly scan closes finding issues that are gone.

| Message | Sent when | What to do |
| --- | --- | --- |
| healthchecks.io: `pi1` is down | No ping for about 2 hours: Pi off, hung, offline or `homelab watch` broken | Check power and network, then `ssh pi1 systemctl status homelab-watch.timer` |
| `<app> keeps failing` | Down or 3+ restarts within an hour, for 15 minutes | Read the log in the message, `journalctl -u <app>` |
| `apps stay stopped after the backup` | Automatic resume fails for 15 minutes | Fix the cause, `sudo /usr/libexec/homelab resume` ([Maintenance](#maintenance)) |
| `nightly backup and update failed` | No successful run by 07:00 though the Pi was up at 04:00 | [Pi skipped the update](#pipeline-failures), then `sudo systemctl start bootc-fetch-apply-updates.service` |
| `backup integrity check failed` | `restic check` failed on two nights in a row | Restic session above, `restic check`; repair before relying on the backups |
| `storage is N% full` | Over 90 % after pruning (clears below 85 %) | Find what grew under `/var/lib/homelab/apps` |
| `storage became read-only` | `/var` remounted read-only, usually a failing SD card | Replace the card, restore ([restore](#restore-and-restore-drill)) |
| `power supply too weak` | 3+ kernel under-voltage warnings in 24 hours | Use the official 5.1 V / 3 A supply |
| `CI: <workflow> keeps failing on main` | The newest run on `main` failed again after its rerun | [Pipeline failures](#pipeline-failures) |
| `Security fix stuck: <image> <CVE>` | A fixable critical finding is still open after two days | Patch in `images/<app>/`, or the owner adds a dated exception |
| `Update waiting: <PR>` | A Renovate PR is open for three days (failing checks or a major update) | Fix the checks, or review and merge |
| `RENOVATE_TOKEN expires <date>` / `expired` | 14 days before expiry, or rejected | Renew the token, update the secret |

Pi alerts come from `homelab watch` (state in `/var/lib/homelab/monitor/`). Pipeline alerts come from the Watch workflow (`scripts/watch-github`, hourly and after each pipeline run); each open pipeline incident is also a GitHub issue labelled `alert`, closed automatically when resolved.

Credentials: `secrets/alerts.enc.env` (SOPS, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `HEALTHCHECK_URL`) for the Pi, and the repository secrets `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` for the workflow. The healthchecks.io check uses a 1-hour period, a 1-hour grace time (short internet outages stay quiet) and its own Telegram integration.

## Pipeline failures

Follow these steps for a red workflow, a Renovate PR that won't merge, or an update that didn't reach the Pi.

1. List recent runs: `gh run list --limit 30`. Only the newest run of each workflow on `main` counts; an older red run followed by a green one is history.
2. Read the cause: `gh run view <id> --log-failed`. For a scan, also run `gh run download <id> -n image-security`; each entry in `image-security.json` lists its `fixable` findings.
3. Find the row below and act on it. Make fixes through a PR, and rerun the workflow afterwards.
4. Check the Pi if an update is involved: `ssh pi1 sudo bootc status`, `sudo bootc upgrade --check`, `systemctl --failed` and `sudo podman ps`. The booted digest should match `ghcr.io/jhoogstraat/homelab:latest`, with all apps up.

You are done when the newest run of every workflow on `main` passes, or when you can name, for each remaining failure, its cause and what it is waiting on.

| Symptom | Meaning | Action |
| --- | --- | --- |
| Image security red, nightly or manual | A running image has a fixable CRITICAL finding. Blocks nothing | Repin, or patch in `images/<app>/` ([patched application images](patched-application-images.md)). If the fix needs an upstream change, report that and leave the issue open. Only the owner may add a dated exception (`ACCEPTED` in `scripts/scan-images`); an expired one fails the run again |
| Image security red on a PR | The change adds a CRITICAL finding. Blocks that PR only | Patch the image, or hold the update |
| Build bootc Image red | No new host image; the Pi stays on the last good one | Rerun once if the log shows a registry or network error, otherwise fix the cause. A `manifest unknown` on a pinned digest means Quay deleted it, so use the tag |
| Build patched application images red | That app keeps its old pin | Fix `images/<app>/`, or what `images/verify.sh` asserts for it |
| A workflow shows `cancelled` | A newer run replaced it. Normal | Confirm the newest run passed |
| A nightly run hasn't started | GitHub starts scheduled runs up to hours late. Normal | Trigger it with `gh workflow run` only if the Pi's 04:00 update would miss it |
| Renovate red | Usually an expired `RENOVATE_TOKEN` or invalid `renovate.json` | Validate with `npx renovate@latest --platform=local --dry-run=lookup`. The user renews the token |
| Renovate PR not merging | Failed checks, no checks, a major update, an action inside its 3 days, or a Fedora release inside its 30 days | Fix the cause, then tick the rebase checkbox on the PR, since Renovate rebases only on conflict. PRs without checks need a workflow whose `paths` match the file |
| Pin job fails with `no Quadlet references` | A Quadlet pins neither the app's `<app>-sha-` image nor the final `FROM` of `images/<app>/Containerfile` | Set the Quadlet's `Image=` to that `FROM`, then rerun the workflow |
| Pi skipped the update | Host updates need a full backup and passing recovery checks | Read `journalctl -u bootc-fetch-apply-updates`. Keep the maintenance manifest in place and follow [Maintenance](#maintenance) |
| `bootc-fetch-apply-updates` ended with `signal` in the previous boot | The reboot stopped it. Normal when the new image booted | Confirm the booted digest |
| Pi broken after an update | Bad image or failed migration | Ask the user, then `sudo bootc rollback` and reboot. If a database migrated, restore that app's data too ([restore](#restore-and-restore-drill)) |

## Restore and restore drill

1. Load the restic session above, pick a snapshot and restore it to an isolated directory: `restic restore <id> --target /var/tmp/homelab-restore`. Run `restic check --read-data-subset=10%` periodically. An upload is not a restore drill.
2. Inspect `var/lib/homelab/recovery/{bootc.json,images.json,active-units.json}`. On a new device, boot the recorded host image and restore credentials and state **before** starting homelab services. Never put a second machine online with the same machine ID/SSH keys.
3. Stop the timers, `homelab.target` and any app units. Copy with `rsync -aHAX --numeric-ids --filter="-x security.selinux"`, keeping old state aside. Exclude `maintenance/paused-units.json` from older snapshots; it belongs to the source run. Restore `/etc` and Bluetooth state deliberately, then `restorecon -RF /var/lib/homelab /var/lib/bluetooth`.
4. If Depanator data was restored, run `sudo /usr/libexec/depanator restore-gate` before any start or resume; see [Depanator](depanator.md#backup-and-restore).
5. Snapshots from before 2026-10-11 may contain `${ADGUARD_USERNAME}`/`${ADGUARD_PASSWORD}` in the Glance YAML; replace them with `${secret:adguard-username}`/`${secret:adguard-password}`.
6. If restored state is older than the current pins, hold the matching digest from `images.json` with a drop-in such as `/etc/containers/systemd/vaultwarden.container.d/90-recovery.conf` (`[Container]` `Image=<repo>@sha256:<digest>`) and pre-pull it.
7. Start `homelab-prepare.service`, `systemctl daemon-reload`, then the recorded apps. Verify logins, Vaultwarden attachments, Papra downloads, AdGuard rules, Beszel reconnection and HA/Matter/Thread pairings. Never connect a second restored HA/Matter instance to the real devices.
8. Take a new backup, then remove holds and re-enable the timers.

Snapshots made before the retired apps (Immobot, OneDev, n8n, Grafana, wg-easy, CouchDB) were deleted still contain them under `apps/_retired` until retention expires them.

## Moving application storage to an SSD

Mount a local POSIX filesystem by UUID at `/var/lib/homelab`, stop all apps and maintenance, and copy the whole root with `rsync -aHAX --numeric-ids --filter="-x security.selinux"`. Add `homelab-prepare.service.d/storage.conf`:

```ini
[Unit]
RequiresMountsFor=/var/lib/homelab
```

Keep the mount mandatory, restore labels, test writes and run another restore drill. Container mount targets and images do not change.
