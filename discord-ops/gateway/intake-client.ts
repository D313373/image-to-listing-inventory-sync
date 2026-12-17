/**
 * HTTP client for the intake worker (mail-intake/discord_intake_server.py).
 * Loopback + Bearer. `fetch` is injectable so the gateway selftests never touch the network.
 */
import { unitKey, type IntakeRow } from "./intake-ui";

export type FetchLike = (
  url: string,
  init?: { method?: string; headers?: Record<string, string>; body?: string; signal?: AbortSignal }
) => Promise<{ ok: boolean; status: number; json(): Promise<unknown>; text(): Promise<string> }>;

export type SpooledFile = {
  filename: string;
  content_type: string;
  size: number;
  path: string;
  id?: string;
};

export type UploadRequest = {
  message_id: string;
  channel_id: string;
  guild_id?: string;
  author: { id: string; username?: string };
  content: string;
  attachments: SpooledFile[];
};

export type UploadUnit = {
  unit_id: string;
  minted_id?: string | null;
  id?: number | string | null;
  label: string;
  state: string;
  is_lot?: boolean;
  photos?: number;
  error?: string;
};

export type UploadResponse = {
  ok: boolean;
  message_id?: string;
  units: UploadUnit[];
  understood: string;
  warnings?: Array<{ code: string; message: string }>;
  error?: string;
};

export type EditResponse = {
  ok: boolean;
  reply?: string;
  needs?: string;
  files?: number;
  error?: string;
  result?: unknown;
};

export type BoardResponse = {
  ok: boolean;
  units: IntakeRow[];
  counts: Record<string, number>;
  total: number;
};

export type WorkerAction = {
  unit_id: string;
  action: "rerun_read" | "remove_photos" | "split" | "merge" | "skip" | "restore" | "ack" | "override";
  by?: string;
  positions?: string;
  other?: string;
  text?: string;
};

export interface WorkerApi {
  upload(req: UploadRequest): Promise<UploadResponse>;
  threadMessage(req: {
    unit_id: string;
    content: string;
    attachments: SpooledFile[];
    by: string;
    mode?: string;
    mentions?: string[];
    mention_roles?: string[];
    bot_id?: string;
  }): Promise<EditResponse>;
  action(req: WorkerAction): Promise<EditResponse>;
  bind(unitId: string, update: Record<string, unknown>): Promise<{ ok: boolean; error?: string }>;
  board(): Promise<BoardResponse>;
}

export class WorkerError extends Error {
  constructor(
    message: string,
    readonly status: number
  ) {
    super(message);
  }
}

export class WorkerClient implements WorkerApi {
  constructor(
    private readonly baseUrl: string,
    private readonly bearer: string,
    private readonly fetchFn: FetchLike = fetch as unknown as FetchLike,
    private readonly timeoutMs = 170_000
  ) {}

  private async call<T>(method: "GET" | "POST", path: string, body?: unknown): Promise<T> {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), this.timeoutMs);
    try {
      const res = await this.fetchFn(`${this.baseUrl.replace(/\/$/, "")}${path}`, {
        method,
        headers: {
          Authorization: `Bearer ${this.bearer}`,
          "Content-Type": "application/json",
        },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: ctl.signal,
      });
      if (!res.ok) {
        const text = await res.text().catch(() => "");
        throw new WorkerError(`intake worker ${method} ${path} -> ${res.status} ${text.slice(0, 160)}`, res.status);
      }
      return (await res.json()) as T;
    } catch (e) {
      if (e instanceof WorkerError) throw e;
      const msg = e instanceof Error ? e.message : String(e);
      throw new WorkerError(`intake worker unreachable: ${msg.slice(0, 120)}`, 0);
    } finally {
      clearTimeout(t);
    }
  }

  async upload(req: UploadRequest): Promise<UploadResponse> {
    const res = await this.call<UploadResponse>("POST", "/v1/intake/upload", req);
    return { ...res, units: (res.units ?? []).map((u) => ({ ...u, unit_id: unitKey(u) || u.unit_id })) };
  }
  threadMessage(req: {
    unit_id: string;
    content: string;
    attachments: SpooledFile[];
    by: string;
    mode?: string;
    mentions?: string[];
    mention_roles?: string[];
    bot_id?: string;
  }): Promise<EditResponse> {
    return this.call("POST", "/v1/intake/thread-message", req);
  }
  action(req: WorkerAction): Promise<EditResponse> {
    return this.call("POST", "/v1/intake/action", req);
  }
  bind(unitId: string, update: Record<string, unknown>): Promise<{ ok: boolean; error?: string }> {
    return this.call("POST", "/v1/intake/bind", { unit_id: unitId, ...update });
  }
  async board(): Promise<BoardResponse> {
    const res = await this.call<BoardResponse>("GET", "/v1/intake/board");
    return { ...res, units: (res.units ?? []).map((r) => ({ ...r, unit_id: unitKey(r) || r.unit_id })) };
  }
}
