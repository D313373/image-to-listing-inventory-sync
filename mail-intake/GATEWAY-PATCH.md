# Gateway patch — local `/v1/notify` for mail intake

**As of:** Thu Dec 3, 2026 (America/Los_Angeles) · MEC-38  
**Why:** Hostinger egress gets Cloudflare **403 / error 1010** on `discord.com` bot REST and channel webhooks from Python. Slash replies already work because Node (`discord-gateway` / agent `discord-rest`) reaches Discord. Mail intake must post through that same process.

## What changes

Replace `/opt/s-mart-discord-ops/gateway/discord-gateway.ts` with the pack copy:

`mail-intake/gateway/discord-gateway.ts`

(also mirrored at `docs/discord-stock-category-patch/gateway/discord-gateway.ts`)

### New endpoint

| Item | Value |
| --- | --- |
| Methods / paths | `POST /v1/notify` and `POST /notify` |
| Bind | same `:GATEWAY_PORT` (default **8787**); **loopback clients only** |
| Auth | `Authorization: Bearer $DISCORD_CHANNEL_BEARER` |
| Body | `{ "channelId": "<snowflake>", "content": "…" }` (`channel_id` / `channel` aliases OK) |
| Effect | Bot REST `POST /channels/{id}/messages` (same as slash reply path) |
| Response | `{ ok, status, messageId? }` or `{ ok:false, error }` |

No agent model turn. No drop-dir watcher.

## VPS replace + restart

```bash
set -euo pipefail
DEST=/opt/s-mart-discord-ops
TS=$(date +%Y%m%d-%H%M%S)
mkdir -p /root/backups/discord-ops-$TS
cp -a "$DEST/gateway/discord-gateway.ts" /root/backups/discord-ops-$TS/

# from unpacked mail-intake pack:
cp -a /opt/s-mart-discord-ops/mail-intake/gateway/discord-gateway.ts \
      "$DEST/gateway/discord-gateway.ts"

# confirm bearer already in shared .env (do not echo the value)
grep -q '^DISCORD_CHANNEL_BEARER=.' "$DEST/.env" || {
  echo "set DISCORD_CHANNEL_BEARER in $DEST/.env before notify will work" >&2
  exit 1
}

systemctl restart s-mart-discord-gateway.service
systemctl --no-pager --full status s-mart-discord-gateway.service

# health + dry notify (uses bearer from env; content is a test ping)
set -a; source "$DEST/.env"; set +a
curl -sS http://127.0.0.1:8787/healthz; echo
curl -sS -X POST http://127.0.0.1:8787/v1/notify \
  -H "Authorization: Bearer ${DISCORD_CHANNEL_BEARER}" \
  -H "Content-Type: application/json" \
  -d "{\"channelId\":\"${DISCORD_CHANNEL_INVENTORY:-1000000000000000103}\",\"content\":\"mail-intake gateway notify dry-run OK\"}"
echo
```

Expect: `healthz` → `{"ok":true,"notify":true}`; notify → `{"ok":true,"status":200,"messageId":"…"}` and a message in `#inventory`.

## Rollback

```bash
cp -a /root/backups/discord-ops-TIMESTAMP/discord-gateway.ts \
      /opt/s-mart-discord-ops/gateway/discord-gateway.ts
systemctl restart s-mart-discord-gateway.service
```
