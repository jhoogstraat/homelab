# Patched application images

The ARM64 derivatives in `images/` keep the pinned upstream application versions, startup commands, ports, data mounts and runtime users. They replace vulnerable OS packages or runtime dependencies so they pass the same security gate as every other image (`scripts/scan-images`).

| Image | Changes (pinned versions live in `images/*/Containerfile`) |
| --- | --- |
| Home Assistant | Alpine package upgrades only |
| OTBR | Debian package upgrades only; upstream tempio and OTBR binaries; `FLOW_CONTROL=0` in `configs/environment/otbr` |
| Papra | Built from the release tag with `images/papra/better-auth-1.7.patch` (better-auth 1.7); test toolchain pruned from the deployed `node_modules`; Debian package upgrades; affected npm packages replaced with published fixes (`images/patch-node.py`); native esbuild copies rebuilt with current Go (`images/patch-esbuild.py`); `python3` purged after patching; `nonroot` user (uid 999) |
| TREK | KItinerary and `libxml2` removed, so booking-file import is unavailable |
| Matter | Debian package upgrades; affected npm packages replaced with published fixes (`images/patch-node.py`); upstream `1000:1000` user |

`Build patched application images` runs on every change under `images/` and nightly at 20:47 UTC. The nightly run only rebuilds apps whose deployed image has OS package updates pending (`apk`/`apt`), so quiet nights change nothing. Pull requests changing `images/` build and verify the affected apps without publishing them, which is the check Renovate waits for. Each other run builds the selected apps, runs the smoke checks in `images/verify.sh`, publishes `ghcr.io/jhoogstraat/homelab:<app>-sha-<commit>`, then opens a PR pinning those apps' Quadlets to the new digests (`scripts/pin-patched-image`; for a new derivative it replaces the upstream pin equal to the Containerfile's final `FROM`) and merges it once the host build and image scan pass. A failed check leaves the PR open. Renovate's base image updates in `images/*/Containerfile` therefore reach the Pi without manual steps.

`images/patch-node.py` installs fixed npm versions in place, keeping pnpm/npm paths intact, and only replaces older copies; `images/patch-esbuild.py` replaces every vulnerable native esbuild copy, including pnpm hardlinks, without changing API versions.

Image rollback does not undo database migrations; keep data backups and previous pins.

## Matter

Matter runs the derivative of `ghcr.io/matter-js/matterjs-server` (base pinned in `images/matter/Containerfile`). It uses BlueZ over a read-only `/run/dbus` mount (`NOBLE_BINDINGS=dbus`, `spc_t`). Direct BLE commissioning from the Pi has not worked (HCI `0x3e`); commission through the Home Assistant iPhone app over Thread.

## Papra

Papra 26.7.1 pins better-auth 1.6.11, which has CVE-2026-114607; the fix exists only in better-auth 1.7.7 and later, and Papra has not released its upgrade (papra-hq/papra#1617). `images/papra/Containerfile` therefore builds the release from source, following upstream's `packages/app/Dockerfile.rootless`, after applying `better-auth-1.7.patch`:

- better-auth and `@better-auth/expo` 1.7.30, with the lockfile.
- Client: no `genericOAuthClient`; custom OAuth providers sign in through `signIn.social`, and two-factor enrolment asks for `method: "totp"`.
- Server: migration `two-factor-account-lockout` adds the `failed_verification_count` and `locked_until` columns that 1.7's two-factor lockout writes. It skips columns that already exist.

better-auth declares `vitest` as an optional peer, used only by its test helpers. pnpm links it from Papra's devDependencies, and `pnpm deploy --prod` keeps that link, so vitest, vite and the rest of the test toolchain shipped in the runtime image (CVE-2026-140097 in vite). `images/papra/prune-optional-peers.mjs` removes that link after the deploy, failing if the package is anything but an optional peer, and deletes the store entries the server no longer reaches. The build and `images/verify.sh` fail if vite or vitest is still in the image.

Custom OAuth providers (`AUTH_PROVIDERS_CUSTOMS`, unused here) now call back to `/api/auth/callback/<providerId>` instead of `/api/auth/oauth2/callback/<providerId>`.

Renovate updates `PAPRA_VERSION` and `PAPRA_COMMIT` together. A Papra release the patch no longer applies to fails the build, so its PR stays open. Once a release ships better-auth 1.7.7 or later, drop the patch and the source build.
