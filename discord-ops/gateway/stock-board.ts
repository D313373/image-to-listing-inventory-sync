/** Persistent, auto-refreshing #inventory stock board. */
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import {
  buildStockRowComponents,
  fetchStockSummary,
  formatStockDiscordMessage,
} from "./stock-slash";

export const STOCK_BOARD_MARKER = "s-mart-stock-board-v1";
export const STOCK_BOARD_PAGE_SIZE = 30;

export interface StockBoardDiscord {
  postMessage(channelId: string, body: Record<string, unknown>): Promise<{ id: string }>;
  editMessage(channelId: string, messageId: string, body: Record<string, unknown>): Promise<void>;
  pin(channelId: string, messageId: string): Promise<void>;
  listPins(channelId: string): Promise<Array<{ id: string; author?: { id?: string }; embeds?: Array<{ footer?: { text?: string } }> }>>;
}

type LogFn = (msg: string) => void;

function totalPages(count: number): number {
  return Math.max(1, Math.ceil(count / STOCK_BOARD_PAGE_SIZE));
}

export class StockBoard {
  private messageId: string | undefined;
  private sig = "";
  private refreshing = false;
  private timer: ReturnType<typeof setInterval> | undefined;
  page = 0;

  constructor(
    private readonly discord: StockBoardDiscord,
    private readonly channelId: string,
    private readonly log: LogFn = (m) => console.error(`[stock-board] ${m}`),
    private readonly stateFile?: string,
  ) {
    this.messageId = this.readState();
  }

  private readState(): string | undefined {
    if (!this.stateFile || !existsSync(this.stateFile)) return undefined;
    try {
      const parsed = JSON.parse(readFileSync(this.stateFile, "utf8")) as { messageId?: unknown };
      return typeof parsed.messageId === "string" && parsed.messageId ? parsed.messageId : undefined;
    } catch {
      return undefined;
    }
  }

  private writeState(messageId: string | undefined): void {
    if (!this.stateFile) return;
    try {
      mkdirSync(dirname(this.stateFile), { recursive: true });
      const tmp = `${this.stateFile}.tmp`;
      writeFileSync(tmp, JSON.stringify({ messageId }), "utf8");
      renameSync(tmp, this.stateFile);
    } catch (e) {
      this.log(`state write failed: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
    }
  }

  start(intervalMs = 60_000): void {
    void this.refresh();
    if (this.timer) clearInterval(this.timer);
    this.timer = setInterval(() => void this.refresh(), Math.max(10_000, intervalMs));
    this.timer.unref();
  }

  stop(): void {
    if (this.timer) clearInterval(this.timer);
    this.timer = undefined;
  }

  async setPage(page: number): Promise<void> {
    this.page = Math.max(0, page);
    await this.refresh();
  }

  async refresh(): Promise<void> {
    if (this.refreshing) return;
    this.refreshing = true;
    try {
      const summary = await fetchStockSummary("all");
      const pages = totalPages(summary.units.length);
      if (this.page >= pages) this.page = pages - 1;
      const content = formatStockDiscordMessage(summary, this.page, STOCK_BOARD_PAGE_SIZE, 3900);
      const components = summary.units.length
        ? buildStockRowComponents(summary.units, summary.categoryFilter, this.page, STOCK_BOARD_PAGE_SIZE, "stockboard")
        : [];
      const embed = {
        title: "S-Mart stock board",
        description: content,
        color: 0x2b6cb0,
        footer: {
          text: `${STOCK_BOARD_MARKER} · checked every minute · page ${this.page + 1}/${pages}`,
        },
      };
      // The footer is static apart from the page, so unchanged inventory does not rewrite Discord.
      const sig = JSON.stringify({ content, components, page: this.page });
      if (!this.messageId) {
        try {
          const pins = await this.discord.listPins(this.channelId);
          const mine = pins.find((p) =>
            (p.embeds ?? []).some((e) => String(e.footer?.text ?? "").includes(STOCK_BOARD_MARKER)),
          );
          if (mine) this.messageId = mine.id;
        } catch (e) {
          this.log(`pins lookup failed: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
        }
      }
      if (!this.messageId) {
        const posted = await this.discord.postMessage(this.channelId, {
          embeds: [embed],
          components,
          allowed_mentions: { parse: [] },
        });
        this.messageId = posted.id;
        this.sig = sig;
        await this.discord.pin(this.channelId, posted.id).catch((e) => {
          this.log(`pin failed (board still updates in-channel): ${e instanceof Error ? e.message.slice(0, 100) : e}`);
        });
        this.writeState(posted.id);
        this.log(`posted board ${posted.id}`);
        return;
      }
      if (sig !== this.sig) {
        await this.discord.editMessage(this.channelId, this.messageId, {
          embeds: [embed],
          components,
          allowed_mentions: { parse: [] },
        });
        this.sig = sig;
      }
    } catch (e) {
      this.messageId = undefined;
      this.writeState(undefined);
      this.log(`refresh failed: ${e instanceof Error ? e.message.slice(0, 140) : e}`);
    } finally {
      this.refreshing = false;
    }
  }
}
