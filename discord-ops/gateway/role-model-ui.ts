/**
 * Admin-only Discord UI for role provider/model settings.
 *
 * Command: /models (only in DISCORD_CHANNEL_ADMIN, default 1000000000000000107)
 * Panel: three role buttons -> provider select + model select -> Save.
 *
 * The panel is posted once and kept up to date by the gateway. Clicking Save
 * writes role-models.json and restarts the affected service (VL/chat); the CS
 * agent reads the file on its next scheduled run.
 */
import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { ephemeral, modalResponse, updateMessage } from "./listing-edit";
import {
  ROLE_DEFS,
  ROLE_IDS,
  apiKeysPath,
  applyRoleSettings,
  defaultModel,
  hasStoredApiKey,
  loadRoleSettings,
  panelStatePath,
  roleSettingsPath,
  roleSummary,
  saveApiKey,
  saveRoleSettings,
  type RoleId,
  type RoleSetting,
  type RoleSettings,
} from "./role-model-config";

export const DEFAULT_ADMIN_CHANNEL = "1000000000000000107";
const KEY_PROVIDERS = new Set(["anthropic", "gemini", "cline", "openai", "cursor_agent", "ai_gateway"]);

type Obj = Record<string, unknown>;
type FetchLike = typeof fetch;

export type RoleSettingsDeps = {
  botToken: string;
  env?: Record<string, string | undefined>;
  fetch?: FetchLike;
  restart?: (unit: string) => Promise<void>;
  settingsPath?: string;
  panelPath?: string;
  now?: () => Date;
};

export type InteractionOutcome = {
  status: number;
  json: Obj;
  after?: () => Promise<void>;
};

type ParsedCustomId =
  | { kind: "open" | "provider" | "model" | "save" | "cancel" | "key" | "keyvalue"; role: RoleId }
  | { kind: "refresh" };

export function adminChannelId(env: Record<string, string | undefined> = process.env): string {
  return String(env.DISCORD_CHANNEL_ADMIN ?? "").trim() || DEFAULT_ADMIN_CHANNEL;
}

export function isAdminChannel(
  channelId: string,
  env: Record<string, string | undefined> = process.env,
): boolean {
  return channelId.trim() === adminChannelId(env);
}

export function parseRoleCustomId(customId: string): ParsedCustomId | null {
  if (customId === "rolecfg:refresh") return { kind: "refresh" };
  const m = /^rolecfg:(open|provider|model|save|cancel|key|keyvalue):(vl|cs|chat)$/.exec(customId);
  if (!m) return null;
  return { kind: m[1] as "open" | "provider" | "model" | "save" | "cancel" | "key" | "keyvalue", role: m[2] as RoleId };
}


function componentButton(customId: string, label: string, style: number): Obj {
  return { type: 2, style, custom_id: customId, label };
}

function selectMenu(
  customId: string,
  placeholder: string,
  options: Array<{ label: string; value: string; description?: string; default?: boolean }>,
): Obj {
  return {
    type: 3,
    custom_id: customId,
    placeholder,
    min_values: 1,
    max_values: 1,
    options: options.map((o) => ({
      label: o.label.slice(0, 100),
      value: o.value.slice(0, 100),
      ...(o.description ? { description: o.description.slice(0, 100) } : {}),
      ...(o.default ? { default: true } : {}),
    })),
  };
}

export function panelContent(settings: RoleSettings, env: Record<string, string | undefined> = process.env): string {
  const lines = [
    "**S-Mart AI roles — provider & model**",
    `Admin channel: <#${adminChannelId(env)}>`,
    "",
    ...roleSummary(settings),
    "",
    "Use a button below to change one role. Saves are written to `state/role-models.json`.",
    "VL and Discord helper apply automatically; CS applies on its next scheduled run.",
  ];
  if (settings.updatedAt) {
    lines.push("", `Last changed: ${settings.updatedAt}${settings.updatedBy ? ` by ${settings.updatedBy}` : ""}`);
  }
  return lines.join("\n").slice(0, 2000);
}

export function panelComponents(): Obj[] {
  const roleButtons = ROLE_IDS.map((role) =>
    componentButton(`rolecfg:open:${role}`, ROLE_DEFS[role].shortLabel, role === "vl" ? 1 : 2),
  );
  return [
    { type: 1, components: roleButtons },
    { type: 1, components: [componentButton("rolecfg:refresh", "Refresh", 2)] },
  ];
}

export function roleEditorContent(role: RoleId, setting: RoleSetting, status = ""): string {
  const def = ROLE_DEFS[role];
  const lines = [
    `**${def.label}**`,
    def.description,
    "",
    `Provider: \`${setting.provider}\`  ·  Model: \`${setting.model}\``,
    "",
    "Choose a provider and model, then press Save.",
  ];
  if (status) lines.push("", status);
  return lines.join("\n").slice(0, 2000);
}


export function roleEditorComponents(role: RoleId, setting: RoleSetting): Obj[] {
  const def = ROLE_DEFS[role];
  const providerOptions = Object.entries(def.providers).map(([id, p]) => ({
    label: p.label,
    value: id,
    description: p.description,
    default: id === setting.provider,
  }));
  const modelled = def.providers[setting.provider]?.models ?? [];
  const modelOptions: Array<{ label: string; value: string; default?: boolean }> = modelled.map((m) => ({
    label: m,
    value: m,
    default: m === setting.model,
  }));
  const rows = [
    { type: 1, components: [selectMenu(`rolecfg:provider:${role}`, "Provider", providerOptions)] },
    { type: 1, components: [selectMenu(`rolecfg:model:${role}`, "Model / mode", modelOptions)] },
  ];
  if (KEY_PROVIDERS.has(setting.provider)) {
    rows.push({
      type: 1,
      components: [componentButton(`rolecfg:key:${role}`, `${def.providers[setting.provider].label} API key`, 2)],
    });
  }
  rows.push({
    type: 1,
    components: [
      componentButton(`rolecfg:save:${role}`, "Save & apply", 3),
      componentButton(`rolecfg:cancel:${role}`, "Cancel", 4),
    ],
  });
  return rows;
}

export function isRoleSettingsCustomId(customId: string): boolean {
  return parseRoleCustomId(customId) !== null;
}

function editorMessage(role: RoleId, setting: RoleSetting, status = ""): Obj {
  return {
    type: 4,
    data: {
      content: roleEditorContent(role, setting, status),
      flags: 64,
      components: roleEditorComponents(role, setting),
    },
  };
}

export function apiKeyModal(role: RoleId, providerLabel: string): Obj {
  return modalResponse({
    title: `${providerLabel} API key`.slice(0, 45),
    custom_id: `rolecfg:keyvalue:${role}`,
    components: [
      {
        type: 1,
        components: [
          {
            type: 4,
            custom_id: `rolecfg:apikey:${role}`,
            label: "API key",
            style: 1,
            required: false,
            placeholder: "Stored server-side; leave blank to clear",
          },
        ],
      },
    ],
  });
}

function discordBase(env: Record<string, string | undefined>): string {
  return String(env.DISCORD_API_BASE ?? "").replace(/\/$/, "") || "https://discord.com/api/v10";
}

async function postPanelMessage(
  deps: Required<Pick<RoleSettingsDeps, "botToken">> & RoleSettingsDeps,
  channelId: string,
  settings: RoleSettings,
): Promise<{ ok: boolean; messageId?: string; status: number; error?: string }> {
  const env = deps.env ?? process.env;
  const f = deps.fetch ?? fetch;
  const res = await f(`${discordBase(env)}/channels/${channelId}/messages`, {
    method: "POST",
    headers: { Authorization: `Bot ${deps.botToken}`, "Content-Type": "application/json" },
    body: JSON.stringify({
      content: panelContent(settings, env),
      components: panelComponents(),
      allowed_mentions: { parse: [] },
    }),
  });
  const text = await res.text().catch(() => "");
  if (!res.ok) return { ok: false, status: res.status, error: text.slice(0, 160) };
  let id = "";
  try {
    id = String((JSON.parse(text) as { id?: string }).id ?? "");
  } catch {
    id = "";
  }
  return { ok: true, status: res.status, messageId: id };
}

async function patchPanelMessage(
  deps: RoleSettingsDeps,
  channelId: string,
  messageId: string,
  settings: RoleSettings,
): Promise<{ ok: boolean; status: number; error?: string }> {
  const env = deps.env ?? process.env;
  const f = deps.fetch ?? fetch;
  const res = await f(`${discordBase(env)}/channels/${channelId}/messages/${messageId}`, {
    method: "PATCH",
    headers: { Authorization: `Bot ${deps.botToken}`, "Content-Type": "application/json" },
    body: JSON.stringify({
      content: panelContent(settings, env),
      components: panelComponents(),
      allowed_mentions: { parse: [] },
    }),
  });
  if (res.ok) return { ok: true, status: res.status };
  const text = await res.text().catch(() => "");
  return { ok: false, status: res.status, error: text.slice(0, 160) };
}

type PanelState = { channelId: string; messageId: string };

function loadPanelState(path: string): PanelState | null {
  try {
    const raw = JSON.parse(readFileSync(path, "utf8")) as Partial<PanelState>;
    if (raw && typeof raw.channelId === "string" && typeof raw.messageId === "string") {
      return { channelId: raw.channelId, messageId: raw.messageId };
    }
  } catch {
    /* none yet */
  }
  return null;
}


function savePanelState(path: string, state: PanelState): void {
  mkdirSync(dirname(path), { recursive: true });
  const tmp = `${path}.tmp`;
  writeFileSync(tmp, `${JSON.stringify(state, null, 2)}\n`, "utf8");
  renameSync(tmp, path);
}

export async function ensureRoleSettingsPanel(
  deps: RoleSettingsDeps,
): Promise<{ ok: boolean; status: number; messageId?: string; error?: string }> {
  if (!deps.botToken) return { ok: false, status: 0, error: "no bot token" };
  const env = deps.env ?? process.env;
  const channelId = adminChannelId(env);
  const statePath = deps.panelPath ?? panelStatePath(env);
  const settings = loadRoleSettings(deps.settingsPath ?? roleSettingsPath(env), env);
  const existing = loadPanelState(statePath);
  if (existing && existing.channelId === channelId) {
    const patched = await patchPanelMessage(deps, channelId, existing.messageId, settings);
    if (patched.ok) return { ok: true, status: patched.status, messageId: existing.messageId };
    if (patched.status !== 404) return { ok: false, status: patched.status, error: patched.error };
  }
  const posted = await postPanelMessage(deps, channelId, settings);
  if (posted.ok && posted.messageId) savePanelState(statePath, { channelId, messageId: posted.messageId });
  return posted;
}

export function handleRoleSettingsSlash(
  body: Record<string, unknown>,
  deps: RoleSettingsDeps,
): InteractionOutcome {
  const env = deps.env ?? process.env;
  const channelId = String(body.channel_id ?? "");
  if (!isAdminChannel(channelId, env)) {
    return {
      status: 200,
      json: ephemeral(`Use /models in <#${adminChannelId(env)}>; this command only works in the admin channel.`),
    };
  }
  const settings = loadRoleSettings(deps.settingsPath ?? roleSettingsPath(env), env);
  return {
    status: 200,
    json: {
      type: 4,
      data: {
        content: panelContent(settings, env),
        components: panelComponents(),
        allowed_mentions: { parse: [] },
      },
    },
  };
}

type Pending = Record<string, RoleSetting>;
const pending: Pending = {};

export function _resetRoleSettingsPendingForTests(): void {
  for (const key of Object.keys(pending)) delete pending[key];
}

function userId(body: Record<string, unknown>): { id: string; name: string } {
  const member = body.member as { user?: { id?: string; username?: string } } | undefined;
  const user = (body.user as { id?: string; username?: string } | undefined) ?? member?.user;
  return { id: String(user?.id ?? ""), name: String(user?.username ?? "") };
}

function selectValue(body: Record<string, unknown>): string {
  const data = body.data as { values?: unknown[] } | undefined;
  return String(data?.values?.[0] ?? "").trim();
}

function modalValue(body: Record<string, unknown>): string {
  const data = body.data as { components?: Array<{ components?: Array<{ value?: unknown }> }> } | undefined;
  for (const row of data?.components ?? []) {
    for (const c of row.components ?? []) {
      if (c.value != null) return String(c.value).trim().slice(0, 80);
    }
  }
  return "";
}


function statusLine(result: { ok: boolean; detail: string }): string {
  return result.ok ? `✅ ${result.detail}` : `⚠️ ${result.detail}`;
}

function editorUpdate(role: RoleId, setting: RoleSetting, status = ""): Obj {
  return updateMessage({
    content: roleEditorContent(role, setting, status),
    components: roleEditorComponents(role, setting),
  });
}

export async function handleRoleSettingsInteraction(
  body: Record<string, unknown>,
  deps: RoleSettingsDeps,
): Promise<InteractionOutcome> {
  const env = deps.env ?? process.env;
  const channelId = String(body.channel_id ?? "");
  if (!isAdminChannel(channelId, env)) {
    return {
      status: 200,
      json: ephemeral(`Role settings only work in <#${adminChannelId(env)}>.`),
    };
  }
  const data = body.data as { custom_id?: string } | undefined;
  const parsed = parseRoleCustomId(String(data?.custom_id ?? ""));
  if (!parsed) return { status: 200, json: ephemeral("Unknown role-settings action.") };
  const who = userId(body);
  if (!who.id) return { status: 200, json: ephemeral("Missing user on interaction.") };

  const settingsPath = deps.settingsPath ?? roleSettingsPath(env);
  const settings = loadRoleSettings(settingsPath, env);

  if (parsed.kind === "refresh") {
    return {
      status: 200,
      json: {
        type: 7,
        data: { content: panelContent(settings, env), components: panelComponents() },
      },
    };
  }

  const role = parsed.role;
  const key = `${who.id}:${role}`;
  const current = settings.roles[role];

  if (parsed.kind === "open") {
    pending[key] = { ...current };
    return { status: 200, json: editorMessage(role, current) };
  }

  if (parsed.kind === "provider") {
    const provider = selectValue(body).toLowerCase();
    if (!ROLE_DEFS[role].providers[provider]) {
      return { status: 200, json: ephemeral("That provider is not available for this role.") };
    }
    const before = pending[key] ?? current;
    const model = ROLE_DEFS[role].providers[provider].models.includes(before.model)
      ? before.model
      : defaultModel(provider, role);
    const next = { provider, model };
    pending[key] = next;
    return { status: 200, json: editorUpdate(role, next) };
  }

  if (parsed.kind === "model") {
    const model = selectValue(body);
    if (!model) return { status: 200, json: ephemeral("Choose a model first.") };
    const before = pending[key] ?? current;
    const allowed = ROLE_DEFS[role].providers[before.provider]?.models ?? [];
    if (!allowed.includes(model)) {
      return {
        status: 200,
        json: ephemeral(`${model} is not a valid model for ${ROLE_DEFS[role].providers[before.provider]?.label ?? before.provider}.`),
      };
    }
    const next = { provider: before.provider, model };
    pending[key] = next;
    return { status: 200, json: editorUpdate(role, next) };
  }

  if (parsed.kind === "key") {
    const before = pending[key] ?? current;
    if (!KEY_PROVIDERS.has(before.provider)) {
      return { status: 200, json: ephemeral("That provider's key is configured in .env, not here.") };
    }
    return {
      status: 200,
      json: apiKeyModal(role, ROLE_DEFS[role].providers[before.provider].label),
    };
  }

  if (parsed.kind === "keyvalue") {
    const value = modalValue(body).trim();
    const before = pending[key] ?? current;
    if (!KEY_PROVIDERS.has(before.provider)) {
      return { status: 200, json: ephemeral("That provider's key is configured in .env, not here.") };
    }
    saveApiKey(before.provider, value, apiKeysPath(env));
    const status = value
      ? `✅ API key saved for ${ROLE_DEFS[role].providers[before.provider].label}.`
      : `🗑️ API key cleared for ${ROLE_DEFS[role].providers[before.provider].label}.`;
    return { status: 200, json: editorUpdate(role, before, status) };
  }

  if (parsed.kind === "cancel") {
    delete pending[key];
    return { status: 200, json: { type: 7, data: { content: "Cancelled.", components: [] } } };
  }

  // Save
  const chosen = pending[key] ?? current;
  const fresh = loadRoleSettings(settingsPath, env);
  fresh.roles[role] = chosen;
  const saved = saveRoleSettings(fresh, settingsPath, who.name || who.id, deps.now?.() ?? new Date());
  const applied = await applyRoleSettings(role, { env, restart: deps.restart, fetch: deps.fetch });
  delete pending[key];
  return {
    status: 200,
    json: {
      type: 7,
      data: { content: statusLine(applied), components: [] },
    },
    after: () => ensureRoleSettingsPanel(deps).then(() => undefined),
  };
}

export function roleSettingsForTest(settingsPath: string, env: Record<string, string | undefined> = process.env): RoleSettings {
  return loadRoleSettings(settingsPath, env);
}
