#!/bin/sh
set -eux
app=$1
image=$2
case "$app" in
  otbr)
    podman run --rm --network none --entrypoint /bin/sh "$image" -ec 'test -x /opt/otbr-stable/sbin/otbr-agent; test -x /opt/otbr-beta/sbin/otbr-agent; printf "{{ .value }}" >/tmp/template; printf "{\"value\":\"working\"}" | tempio -template /tmp/template | grep -x working'
    ;;
  papra)
    podman run --rm --network none --entrypoint /bin/sh "$image" -ec 'find /app/node_modules -type f -name esbuild -exec sh -c '\''for binary do if head -c4 "$binary" | grep -q ELF; then "$binary" --version; fi; done'\'' sh {} +; test "$(id -u)" = 999; cd /app; test -z "$(ls -d node_modules/.pnpm/vite@* node_modules/.pnpm/vitest@* 2>/dev/null)"; node -e '\''const p = require("./package.json"); if (!p.scripts["start:with-migrations"]) process.exit(1); const [major, minor, patch] = JSON.parse(require("fs").readFileSync("node_modules/better-auth/package.json")).version.split(".").map(Number); if (major * 1e6 + minor * 1e3 + patch < 1007007) process.exit(1)'\''; grep -q twoFactorAccountLockoutMigration src/migrations/migrations.registry.ts'
    ;;
  trek)
    podman run --rm --network none --entrypoint /bin/sh "$image" -ec 'test ! -e /usr/local/bin/kitinerary-extractor; ! dpkg -s libxml2 >/dev/null 2>&1; test -x /usr/local/bin/trek-entrypoint'
    ;;
  matter)
    podman run --rm --network none --entrypoint /bin/sh "$image" -ec 'test "$(id -u)" = 1000; test -f /app/node_modules/matter-server/dist/esm/MatterServer.js; cd /app; node -e '\''if (require("cross-spawn/package.json").version !== "7.1.2") process.exit(1); require("cross-spawn")'\'''
    ;;
  homeassistant)
    podman run --rm --network none --entrypoint /bin/sh "$image" -ec 'python3 -c "import homeassistant.const, authlib"'
    ;;
esac
