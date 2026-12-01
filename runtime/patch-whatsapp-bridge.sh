#!/bin/sh
# WhatsApp closes outdated clients with 405, and the version published in the
# Baileys repository lags behind. Use the version WhatsApp Web serves instead.
set -eu

bridge="${1:-/usr/local/lib/hermes-agent/scripts/whatsapp-bridge}/bridge.js"

# Fail the build when a Hermes update changes either line.
grep -q '^import {.* fetchLatestBaileysVersion,.*@whiskeysockets/baileys' "$bridge"
grep -qxF 'const getWAVersion = createVersionResolver(fetchLatestBaileysVersion);' "$bridge"

# A failed lookup returns the bundled version without throwing; throw so the
# resolver keeps the last version that worked.
sed -i \
  -e '/^import {.*@whiskeysockets\/baileys/s/fetchLatestBaileysVersion/fetchLatestWaWebVersion/' \
  -e 's/^const getWAVersion = .*/const getWAVersion = createVersionResolver(async () => {\n  const result = await fetchLatestWaWebVersion();\n  if (!result.isLatest) throw new Error("WhatsApp Web version is unavailable");\n  return result;\n});/' \
  "$bridge"
! grep -q fetchLatestBaileysVersion "$bridge"
