/**
 * Provider/model settings for the three S-Mart AI roles.
 *
 * One JSON file is the source of truth:
 *   /opt/s-mart-discord-ops/state/role-models.json
 *
 * The admin Discord UI (role-model-ui.ts) writes it. The intake worker and the
 * Discord agent read the same file at startup, so a save followed by the
 * gateway's service restart applies the change without editing `.env`.
 *
 * Secrets are never stored here - only provider ids and model/mode names.
 */
import { execFile } from "node:child_process";
import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

export type RoleId = "vl" | "cs" | "chat";

export type RoleSetting = {
  provider: string;
  model: string;
};

export type RoleSettings = {
  version: 1;
  updatedAt: string;
  updatedBy: string;
  roles: Record<RoleId, RoleSetting>;
};

export type ProviderDef = {
  label: string;
  models: string[];
  description?: string;
};

export type RoleDef = {
  id: RoleId;
  label: string;
  shortLabel: string;
  description: string;
  /** systemd unit restarted after a save; absent = applies on the next scheduled run. */
  unit?: string;
  providers: Record<string, ProviderDef>;
};

export const ROLE_IDS: RoleId[] = ["vl", "cs", "chat"];

const DEVIN_MODES = ["normal", "fast", "lite", "ultra", "fusion"];
const CLAUDE_MODELS = ["claude-sonnet-4-20250514", "claude-opus-4-20250514", "claude-3-5-haiku-20241022"];
const GEMINI_MODELS = ["gemini-2.5-flash", "gemini-2.5-pro"];
const CLINE_MODELS = [
  "anthropic/claude-sonnet-4-6",
  "openai/gpt-4o",
  "google/gemini-2.5-pro",
  "deepseek/deepseek-chat",
  "minimax/minimax-m2.5",
];
const AI_GATEWAY_VISION_MODELS = ["meituan/longcat-2.5"];
const AI_GATEWAY_TEXT_MODELS = [
  "nvidia/nemotron-3.5-lightning-free",
  "meituan/longcat-2.5",
  "reflection/beam-contributor",
  "recursive/flint-v1.1",
  "inception/mercury-3",
];
const AI_GATEWAY_LABEL = "Vercel AI Gateway";

export const ROLE_DEFS: Record<RoleId, RoleDef> = {
  vl: {
    id: "vl",
    label: "VL intake processor",
    shortLabel: "VL intake",
    description: "Reads #intake photos, detects components and fills listing fields.",
    unit: "s-mart-intake-worker",
    providers: {
      devin_agent: {
        label: "Devin",
        models: DEVIN_MODES,
        description: "Devin session with image attachments",
      },
      cursor_agent: {
        label: "Cursor Cloud Agent",
        models: ["default", "composer-1", "gpt-5.2", "claude-4.5-sonnet"],
        description: "Cursor Cloud Agent",
      },
      codex_cli: {
        label: "Codex CLI",
        models: ["default", "gpt-5.2-codex"],
        description: "Local Codex CLI vision runner",
      },
      openai: {
        label: "OpenAI vision",
        models: ["gpt-4o-mini", "gpt-4o"],
        description: "Direct OpenAI vision API",
      },
      anthropic: {
        label: "Claude (Anthropic vision)",
        models: CLAUDE_MODELS,
        description: "Anthropic Messages API",
      },
      gemini: {
        label: "Gemini",
        models: GEMINI_MODELS,
        description: "Google Gemini generateContent",
      },
      cline: {
        label: "Cline Cloud",
        models: CLINE_MODELS,
        description: "Cline API chat completions (multi-provider)",
      },
      ai_gateway: {
        label: AI_GATEWAY_LABEL,
        models: AI_GATEWAY_VISION_MODELS,
        description: "Vercel AI Gateway chat completions (vision)",
      },
      cline_cli: {
        label: "Cline CLI",
        models: ["cline-pass/glm-5.3-flash"],
        description: "Local Cline CLI vision (GLM-5.3-Flash)",
      },
      stub: {
        label: "Stub (no AI)",
        models: ["stub"],
        description: "Wiring check only; one whole image, no fields",
      },
    },
  },
  cs: {
    id: "cs",
    label: "CS agent",
    shortLabel: "CS agent",
    description: "Drafts and sends eBay buyer-message replies; escalates exceptions.",
    providers: {
      devin: {
        label: "Devin",
        models: DEVIN_MODES,
        description: "Devin buyer-service sessions",
      },
      anthropic: {
        label: "Claude",
        models: CLAUDE_MODELS,
        description: "Anthropic Messages API",
      },
      gemini: {
        label: "Gemini",
        models: GEMINI_MODELS,
        description: "Google Gemini generateContent",
      },
      cline: {
        label: "Cline Cloud",
        models: CLINE_MODELS,
        description: "Cline API chat completions",
      },
      ai_gateway: {
        label: AI_GATEWAY_LABEL,
        models: AI_GATEWAY_TEXT_MODELS,
        description: "Vercel AI Gateway chat completions",
      },
      cline_cli: {
        label: "Cline CLI",
        models: ["cline-pass/deepseek-v4-pro"],
        description: "Local Cline CLI (DeepSeek V4 Pro)",
      },
    },
  },
  chat: {
    id: "chat",
    label: "Discord helper",
    shortLabel: "Discord helper",
    description: "Answers staff in Discord and can use the inventory/CS tools.",
    unit: "s-mart-discord-agent",
    providers: {
      devin: {
        label: "Devin",
        models: DEVIN_MODES,
        description: "Devin Discord sessions",
      },
      anthropic: {
        label: "Claude",
        models: CLAUDE_MODELS,
        description: "Anthropic Messages API (text answers + live stock context)",
      },
      gemini: {
        label: "Gemini",
        models: GEMINI_MODELS,
        description: "Google Gemini generateContent (text answers + live stock context)",
      },
      cline: {
        label: "Cline Cloud",
        models: CLINE_MODELS,
        description: "Cline API chat completions (text answers + live stock context)",
      },
      ai_gateway: {
        label: AI_GATEWAY_LABEL,
        models: AI_GATEWAY_TEXT_MODELS,
        description: "Vercel AI Gateway chat completions",
      },
      cline_cli: {
        label: "Cline CLI",
        models: ["cline-pass/deepseek-v4-pro"],
        description: "Local Cline CLI (DeepSeek V4 Pro)",
      },
    },
  },
};

function envString(env: Record<string, string | undefined>, key: string): string {
  return String(env[key] ?? "").trim();
}

export function roleSettingsPath(env: Record<string, string | undefined> = process.env): string {
  return envString(env, "ROLE_SETTINGS_FILE") || "/opt/s-mart-discord-ops/state/role-models.json";
}

export function panelStatePath(env: Record<string, string | undefined> = process.env): string {
  return envString(env, "ROLE_SETTINGS_PANEL_FILE") || `${roleSettingsPath(env)}.panel.json`;
}

export function apiKeysPath(env: Record<string, string | undefined> = process.env): string {
  return envString(env, "ROLE_API_KEYS_FILE") || "/opt/s-mart-discord-ops/state/role-api-keys.json";
}

export type ApiKeys = { version: 1; providers: Record<string, string> };

export function loadApiKeys(path: string = apiKeysPath()): ApiKeys {
  try {
    const parsed = JSON.parse(readFileSync(path, "utf8")) as Partial<ApiKeys>;
    if (parsed && typeof parsed.providers === "object" && !Array.isArray(parsed.providers)) {
      const providers = parsed.providers as Record<string, unknown>;
      return {
        version: 1,
        providers: Object.fromEntries(
          Object.entries(providers).filter(([, v]) => typeof v === "string" && v),
        ) as Record<string, string>,
      };
    }
  } catch {
    /* no keys saved yet */
  }
  return { version: 1, providers: {} };
}

export function storedApiKey(
  provider: string,
  env: Record<string, string | undefined> = process.env,
): string {
  return loadApiKeys(apiKeysPath(env)).providers[provider]?.trim() ?? "";
}

export function saveApiKey(
  provider: string,
  value: string,
  path: string = apiKeysPath(),
): void {
  const keys = loadApiKeys(path);
  const trimmed = value.trim();
  if (trimmed) keys.providers[provider] = trimmed;
  else delete keys.providers[provider];
  mkdirSync(dirname(path), { recursive: true });
  const tmp = `${path}.tmp`;
  writeFileSync(tmp, `${JSON.stringify(keys, null, 2)}\n`, { encoding: "utf8", mode: 0o600 });
  renameSync(tmp, path);
}

export function hasStoredApiKey(
  provider: string,
  env: Record<string, string | undefined> = process.env,
): boolean {
  return Boolean(storedApiKey(provider, env));
}

export function defaultModel(provider: string, role: RoleId): string {
  const def = ROLE_DEFS[role].providers[provider];
  return def?.models[0] ?? "normal";
}

function validProvider(role: RoleId, provider: string): boolean {
  return Boolean(ROLE_DEFS[role].providers[provider]);
}

function pickProvider(role: RoleId, raw: string, fallback: string): string {
  const p = raw.trim().toLowerCase();
  return validProvider(role, p) ? p : fallback;
}

function modelFromEnv(role: RoleId, provider: string, env: Record<string, string | undefined>): string {
  if (role === "vl") {
    if (provider === "devin_agent") return envString(env, "DEVIN_AGENT_MODE") || "normal";
    if (provider === "cursor_agent") return envString(env, "CURSOR_AGENT_MODEL") || "default";
    if (provider === "codex_cli") return envString(env, "CODEX_VISION_MODEL") || "default";
    if (provider === "gemini") return envString(env, "GEMINI_MODEL") || defaultModel(provider, role);
    if (provider === "cline") return envString(env, "CLINE_MODEL") || defaultModel(provider, role);
    if (provider === "ai_gateway") return envString(env, "AI_GATEWAY_VISION_MODEL") || defaultModel(provider, role);
    if (provider === "cline_cli") return envString(env, "CLINE_VISION_MODEL") || envString(env, "CLINE_CLI_MODEL") || defaultModel(provider, role);
    return envString(env, "MAIL_INTAKE_VL_MODEL") || defaultModel(provider, role);
  }
  if (role === "cs") {
    if (provider === "anthropic") {
      return envString(env, "ANTHROPIC_CS_MODEL") || envString(env, "ANTHROPIC_MODEL") || defaultModel(provider, role);
    }
    if (provider === "gemini") {
      return envString(env, "GEMINI_CS_MODEL") || envString(env, "GEMINI_MODEL") || defaultModel(provider, role);
    }
    if (provider === "cline") {
      return envString(env, "CLINE_CS_MODEL") || envString(env, "CLINE_MODEL") || defaultModel(provider, role);
    }
    if (provider === "ai_gateway") {
      return envString(env, "AI_GATEWAY_CS_MODEL") || envString(env, "AI_GATEWAY_MODEL") || defaultModel(provider, role);
    }
    if (provider === "cline_cli") {
      return envString(env, "CLINE_CLI_CS_MODEL") || envString(env, "CLINE_CLI_MODEL") || defaultModel(provider, role);
    }
    return envString(env, "DEVIN_CS_MODE") || "normal";
  }
  if (provider === "anthropic") {
    return envString(env, "ANTHROPIC_CHAT_MODEL") || envString(env, "ANTHROPIC_MODEL") || defaultModel(provider, role);
  }
  if (provider === "gemini") {
    return envString(env, "GEMINI_CHAT_MODEL") || envString(env, "GEMINI_MODEL") || defaultModel(provider, role);
  }
  if (provider === "cline") {
    return envString(env, "CLINE_CHAT_MODEL") || envString(env, "CLINE_MODEL") || defaultModel(provider, role);
  }
  if (provider === "ai_gateway") {
    return envString(env, "AI_GATEWAY_CHAT_MODEL") || envString(env, "AI_GATEWAY_MODEL") || defaultModel(provider, role);
  }
  if (provider === "cline_cli") {
    return envString(env, "CLINE_CLI_CHAT_MODEL") || envString(env, "CLINE_CLI_MODEL") || defaultModel(provider, role);
  }
  return envString(env, "DEVIN_CHAT_MODE") || "normal";
}


export function defaultsFromEnv(
  env: Record<string, string | undefined> = process.env,
): Record<RoleId, RoleSetting> {
  const vlProvider = pickProvider("vl", envString(env, "MAIL_INTAKE_VL_PROVIDER"), "devin_agent");
  const csProvider = pickProvider("cs", envString(env, "BUYER_CS_PROVIDER"), "devin");
  const chatProvider = pickProvider("chat", envString(env, "CHAT_AGENT_PROVIDER"), "devin");
  return {
    vl: { provider: vlProvider, model: modelFromEnv("vl", vlProvider, env) },
    cs: { provider: csProvider, model: modelFromEnv("cs", csProvider, env) },
    chat: { provider: chatProvider, model: modelFromEnv("chat", chatProvider, env) },
  };
}

function normalizeSetting(role: RoleId, value: unknown, fallback: RoleSetting): RoleSetting {
  if (!value || typeof value !== "object" || Array.isArray(value)) return fallback;
  const v = value as { provider?: unknown; model?: unknown };
  const provider = pickProvider(role, String(v.provider ?? ""), fallback.provider);
  let model = String(v.model ?? "").trim();
  const validModels = ROLE_DEFS[role].providers[provider]?.models ?? [];
  if (!model || !validModels.includes(model)) model = defaultModel(provider, role);
  return { provider, model: model.slice(0, 80) };
}

/** Missing/corrupt file = env-derived defaults, never an exception. */
export function loadRoleSettings(
  path: string = roleSettingsPath(),
  env: Record<string, string | undefined> = process.env,
): RoleSettings {
  const defaults = defaultsFromEnv(env);
  let raw: Partial<RoleSettings> = {};
  try {
    const parsed = JSON.parse(readFileSync(path, "utf8")) as unknown;
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) raw = parsed as Partial<RoleSettings>;
  } catch {
    /* no file yet */
  }
  const roles = {} as Record<RoleId, RoleSetting>;
  const rawRoles = (raw.roles ?? {}) as Partial<Record<RoleId, unknown>>;
  for (const role of ROLE_IDS) roles[role] = normalizeSetting(role, rawRoles[role], defaults[role]);
  return {
    version: 1,
    updatedAt: typeof raw.updatedAt === "string" ? raw.updatedAt : "",
    updatedBy: typeof raw.updatedBy === "string" ? raw.updatedBy : "",
    roles,
  };
}

export function saveRoleSettings(
  settings: Pick<RoleSettings, "roles">,
  path: string = roleSettingsPath(),
  updatedBy = "",
  now: Date = new Date(),
): RoleSettings {
  const out: RoleSettings = {
    version: 1,
    updatedAt: now.toISOString(),
    updatedBy: updatedBy.slice(0, 80),
    roles: settings.roles,
  };
  mkdirSync(dirname(path), { recursive: true });
  const tmp = `${path}.tmp`;
  writeFileSync(tmp, `${JSON.stringify(out, null, 2)}\n`, "utf8");
  renameSync(tmp, path);
  return out;
}

export type ApplyResult = {
  ok: boolean;
  unit?: string;
  detail: string;
};

export type ApplyOptions = {
  env?: Record<string, string | undefined>;
  restart?: (unit: string) => Promise<void>;
  fetch?: typeof fetch;
};

/**
 * Save is already done; apply restarts the role's process so it re-reads the
 * JSON at startup. CS has no daemon (the inventory timer invokes it), so its
 * setting naturally applies on the next run.
 */
export async function applyRoleSettings(
  role: RoleId,
  opts: ApplyOptions = {},
): Promise<ApplyResult> {
  const env = opts.env ?? process.env;
  if (envString(env, "ROLE_SETTINGS_APPLY") === "0") {
    return { ok: true, detail: "saved; automatic restart is disabled" };
  }
  if (role === "chat") {
    const port = envString(env, "DEVIN_AGENT_PORT") || "3000";
    const url = envString(env, "CHAT_AGENT_RELOAD_URL") || `http://127.0.0.1:${port}/v1/settings/reload`;
    const bearer = envString(env, "DISCORD_CHANNEL_BEARER");
    try {
      const f = opts.fetch ?? fetch;
      const res = await f(url, {
        method: "POST",
        headers: { Authorization: `Bearer ${bearer}`, "Content-Type": "application/json" },
        body: "{}",
        signal: AbortSignal.timeout(15_000),
      });
      if (!res.ok) return { ok: false, detail: `saved; chat agent reload failed: HTTP ${res.status}` };
      return { ok: true, detail: "saved; chat agent reloaded" };
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      return { ok: false, detail: `saved; chat agent reload failed: ${msg.slice(0, 140)}` };
    }
  }
  const unit = ROLE_DEFS[role].unit;
  if (!unit) {
    return { ok: true, detail: "saved; applies on the next scheduled CS run" };
  }
  try {
    if (opts.restart) await opts.restart(unit);
    else await execFileAsync("systemctl", ["try-restart", unit], { timeout: 20_000 });
    return { ok: true, unit, detail: `saved; ${unit} restarted` };
  } catch (e) {
    const msg = e instanceof Error ? e.message : String(e);
    return { ok: false, unit, detail: `saved; restart failed: ${msg.slice(0, 140)}` };
  }
}

export function roleSummary(settings: RoleSettings): string[] {
  return ROLE_IDS.map((role) => {
    const r = settings.roles[role];
    return `• **${ROLE_DEFS[role].label}** — \`${r.provider}\` · \`${r.model}\``;
  });
}
