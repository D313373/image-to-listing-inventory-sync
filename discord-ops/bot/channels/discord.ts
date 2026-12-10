import {
  defineChannel,
  localDevStrict,
  POST,
  sharedSecretAuth,
} from "@grok/agent-sdk/channels";
import * as z from "zod/v4";
import { postDiscordMessage } from "../lib/discord-rest.js";

type DiscordState = {
  channelId: string;
  threadId?: string;
  guildId?: string;
  channelName?: string;
  messageId?: string;
  authorId?: string;
};

const inboundBody = z.object({
  channelId: z.string().min(1),
  threadId: z.string().optional(),
  guildId: z.string().optional(),
  channelName: z.string().optional(),
  authorId: z.string().optional(),
  authorTag: z.string().optional(),
  content: z.string().min(1),
  messageId: z.string().optional(),
  /** Slash command name when this came from an interaction. */
  command: z.string().optional(),
});

function continuationKey(body: z.infer<typeof inboundBody>): string {
  if (body.threadId) return `discord:thread:${body.threadId}`;
  return `discord:channel:${body.channelId}`;
}

function buildPrompt(body: z.infer<typeof inboundBody>): string {
  const where = body.channelName
    ? `#${body.channelName}`
    : body.threadId
      ? `thread ${body.threadId}`
      : `channel ${body.channelId}`;
  const who = body.authorTag || body.authorId || "admin";
  const cmd = body.command ? `Slash: /${body.command}\n` : "";
  return [
    `Discord admin message in ${where}.`,
    cmd,
    `From: ${who}`,
    "",
    body.content,
  ]
    .filter((line) => line !== undefined)
    .join("\n");
}

export default defineChannel<DiscordState>({
  state: { channelId: "" },
  // Hosted catch uses DISCORD_CHANNEL_BEARER; unset → loopback-only local smoke.
  auth: [
    sharedSecretAuth({
      header: "Authorization",
      secret: "DISCORD_CHANNEL_BEARER",
    }),
    localDevStrict(),
  ],
  routes: [
    POST("/inbound", {
      description:
        "Start or resume an admin Discord session from a channel or thread message.",
      bodySchema: inboundBody,
      handler: async (_request, { send, waitUntil, body }) => {
        const token = continuationKey(body);
        const replyChannel = body.threadId || body.channelId;
        console.log(
          `[discord-channel] inbound accepted sessionKey=${token} command=${body.command ?? "-"} channelName=${body.channelName ?? "-"}`
        );
        waitUntil(
          send(buildPrompt(body), {
            continuationToken: token,
            title: body.channelName
              ? `Discord #${body.channelName}`
              : `Discord ${token}`,
            state: {
              channelId: replyChannel,
              ...(body.threadId ? { threadId: body.threadId } : {}),
              ...(body.guildId ? { guildId: body.guildId } : {}),
              ...(body.channelName ? { channelName: body.channelName } : {}),
              ...(body.messageId ? { messageId: body.messageId } : {}),
              ...(body.authorId ? { authorId: body.authorId } : {}),
            },
            workspaceFiles: {
              "discord-context.json": JSON.stringify(
                {
                  channelId: body.channelId,
                  threadId: body.threadId ?? null,
                  guildId: body.guildId ?? null,
                  channelName: body.channelName ?? null,
                  authorId: body.authorId ?? null,
                  authorTag: body.authorTag ?? null,
                  command: body.command ?? null,
                  messageId: body.messageId ?? null,
                },
                null,
                2
              ),
            },
          }).catch((err: unknown) => {
            console.error(
              `[discord-channel] send failed sessionKey=${token}: ${
                err instanceof Error ? err.message : String(err)
              }`
            );
          })
        );
        return new Response(null, { status: 202 });
      },
    }),
  ],
  events: {
    async "message.completed"(event, channel) {
      if (event.data.finishReason === "tool_call" || event.data.text === "") {
        console.log(
          `[discord-channel] message.completed skip finishReason=${event.data.finishReason} emptyText=${event.data.text === ""}`
        );
        return;
      }
      const channelId = channel.state.channelId;
      if (!channelId) {
        console.error("[discord-channel] message.completed missing channelId state");
        return;
      }

      const result = await postDiscordMessage({
        channelId,
        content: event.data.text,
        replyToMessageId: channel.state.messageId,
      });
      if (!result.ok) {
        console.error(
          `[discord-channel] reply failed channelId=${channelId} via=${result.via ?? "?"} status=${result.status} err=${(result.error ?? "").slice(0, 160)}`
        );
      } else {
        console.log(
          `[discord-channel] reply ok channelId=${channelId} via=${result.via ?? "?"} messageId=${result.messageId ?? "?"}`
        );
      }
    },
  },
});
