# s-mart-discord-ops

Agent SDK admin ops bot for S-Mart Discord: inventory, listing/image review, CS escalations, and approvals.

Agent SDK has **no first-class Discord channel**. This project uses a custom webhook channel (`bot/channels/discord.ts`) plus a thin Discord gateway (`gateway/discord-gateway.ts`).

Plan: see Project doc `docs/discord-admin-ops-plan.md`.

## What it does

- Custom Discord inbound route starts/resumes one session per Discord channel or thread.
- `message.completed` posts the assistant reply back via Discord REST (`DISCORD_BOT_TOKEN`).
- Server tools: `stock_summary`, `escalate_cs`, `list_pending_approvals` (live API when token present; graceful mock otherwise — never invents inventory).
- Optional S-Mart MCP at `https://mcp-api.example.com/index.php` (`S_MART_MCP_TOKEN`).
- Smoke eval: `/stock`-style turn must call `stock_summary`.

## Create the Discord application

Do this in the [Discord Developer Portal](https://discord.com/developers/applications). **Do not paste tokens into chat.**

1. **New Application** → name e.g. `S-Mart Admin Ops`.
2. **Bot** → Add Bot → Reset Token → copy into a password manager as `DISCORD_BOT_TOKEN`.
3. Bot settings:
   - Enable **Message Content Intent** (Privileged Gateway Intent).
   - Disable public bot if this is admin-only.
4. **OAuth2 → General** → copy **Application ID** → `DISCORD_APPLICATION_ID`.
5. **General Information** → copy **Public Key** → `DISCORD_PUBLIC_KEY`.
6. **OAuth2 → URL Generator**:
   - Scopes: `bot`, `applications.commands`
   - Bot permissions: `Send Messages`, `Read Message History`, `View Channels`, `Use Slash Commands`, `Embed Links` (optional)
   - Open the generated URL, invite into the admin guild.
7. In Discord: enable Developer Mode → copy **Server ID** → `DISCORD_GUILD_ID`.
8. Create (or reuse) admin channels and copy their IDs into:
   - `DISCORD_CHANNEL_INVENTORY` → `#inventory`
   - `DISCORD_CHANNEL_LISTINGS` → `#listings`
   - `DISCORD_CHANNEL_ORDERS_CS` → `#orders-cs`
   - `DISCORD_CHANNEL_AGENT_ALERTS` → `#agent-alerts`
   - `DISCORD_CHANNEL_APPROVALS` → `#approvals`
9. Generate a long random string for `DISCORD_CHANNEL_BEARER` (gateway → agent shared secret).
10. Interactions endpoint (when the gateway is publicly reachable):  
    `https://<gateway-host>/interactions`  
    Set it under **General Information → Interactions Endpoint URL**. For local smoke, use a tunnel or test via Gateway messages only.

## Secrets to bind (never in chat)

| Name | Where |
| --- | --- |
| `DISCORD_BOT_TOKEN` | Bot token |
| `DISCORD_PUBLIC_KEY` | App public key (interactions verify) |
| `DISCORD_GUILD_ID` | Admin guild snowflake |
| `DISCORD_APPLICATION_ID` | Application ID (slash upsert) |
| `DISCORD_CHANNEL_BEARER` | Shared bearer gateway → `POST /v1/channels/discord/inbound` |
| `DISCORD_CHANNEL_*` | Five admin channel IDs (above) |
| `S_MART_MCP_TOKEN` | MCP Bearer |
| `S_MART_API_TOKEN` | Inventory API Bearer (optional; falls back to MCP token) |

On Cursor-hosted deploy, bind the same names as deployment secrets. Locally copy `.env.example` → `.env` (gitignored).

## Run locally

```bash
cd s-mart-discord-ops
cp .env.example .env   # fill secrets offline
npm install

# Static checks (no model credential required)
npx --yes "@grok/agent-sdk@0.7.6" validate --dir .
npx --yes "@grok/agent-sdk@0.7.6" info --dir . --json
npx tsc --noEmit -p .
npx --yes "@grok/agent-sdk@0.7.6" tool call stock_summary --dir . --input '{}'
npx --yes "@grok/agent-sdk@0.7.6" eval --dir . --list

# Playground + HTTP (needs CURSOR_API_KEY or `npx @grok/agent-sdk login`)
npx --yes "@grok/agent-sdk@0.7.6" serve --dir . --mode single --dev
# open http://127.0.0.1:3000/playground

# Smoke the Discord channel without Discord:
# --mode single mounts at host root (no /<slug> prefix)
curl -sS -X POST \
  http://127.0.0.1:3000/v1/channels/discord/inbound \
  -H 'content-type: application/json' \
  -H "Authorization: Bearer $DISCORD_CHANNEL_BEARER" \
  -d '{"channelId":"local-test","channelName":"inventory","content":"Run /stock","authorTag":"admin"}'
```

### Gateway

With the agent serving locally:

```bash
# separate terminal
export DISCORD_BOT_TOKEN=… DISCORD_PUBLIC_KEY=… DISCORD_GUILD_ID=…
export DISCORD_APPLICATION_ID=… DISCORD_CHANNEL_BEARER=…
export DISCORD_CHANNEL_INVENTORY=… # etc.
export AGENT_BASE_URL=http://127.0.0.1:3000
npx --yes tsx gateway/discord-gateway.ts
```

Gateway behavior:

- `POST /interactions` — Discord Interactions (PING + slash `/stock` `/escalate` `/approve`)
- Discord Gateway socket — forwards `MESSAGE_CREATE` from mapped admin channels
- Forwards to `POST $AGENT_BASE_URL/v1/channels/discord/inbound` with `Authorization: Bearer $DISCORD_CHANNEL_BEARER` and `X-BDK-Session-Key` for hosted session join

## Deploy

Do **not** deploy until asked. When ready:

1. Push this repo / branch.
2. Bind secrets listed above.
3. `npx --yes "@grok/agent-sdk@0.7.6" deploy --dir . --dry-run` then deploy from your own terminal (or Cursor `deploy_agent` after confirmation).
4. Run the gateway where it can reach Discord and the agent alias URL (set `AGENT_BASE_URL` to the hosted alias).

## Layout

```
bot/agent.ts
bot/instructions.md
bot/channels/discord.ts
bot/mcp-connections/s-mart.ts
bot/tools/{stock_summary,escalate_cs,list_pending_approvals}.ts
bot/skills/channel-routing.md
bot/lib/{discord-rest,s-mart}.ts
gateway/discord-gateway.ts
evals/smoke.eval.ts
```
