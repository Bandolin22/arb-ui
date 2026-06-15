import type {
  Balance,
  BotMode,
  BotStatus,
  ConfigField,
  DashboardPayload,
  GapPoint,
  LogPayload,
  PricePoint,
  Reject,
  Trade,
  WindowMeta,
} from "./types";

const BASE = "";

async function get<T>(path: string): Promise<T> {
  const r = await fetch(`${BASE}${path}`);
  if (!r.ok) throw new Error(`${r.status} ${path}`);
  return r.json();
}
async function post<T>(path: string, body?: unknown): Promise<T> {
  const r = await fetch(`${BASE}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!r.ok) throw new Error(`${r.status} ${path}`);
  return r.json();
}
async function put<T>(path: string, body: unknown): Promise<T> {
  const r = await fetch(`${BASE}${path}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!r.ok) throw new Error(`${r.status} ${path}`);
  return r.json();
}

export const api = {
  dashboard: () => get<DashboardPayload>("/api/dashboard"),
  balances: () => get<Balance[]>("/api/balances"),
  logs: (source: string, limit = 400) =>
    get<LogPayload>(`/api/logs?source=${encodeURIComponent(source)}&limit=${limit}`),
  status: () => get<BotStatus>("/api/bot/status"),
  start: (mode: BotMode) => post("/api/bot/start", { mode }),
  stop: () => post("/api/bot/stop"),
  restart: (mode: BotMode) => post("/api/bot/restart", { mode }),
  trades: (q = "") => get<Trade[]>(`/api/trades${q}`),
  rejects: (q = "") => get<Reject[]>(`/api/rejects${q}`),
  window: (coin: string) => get<WindowMeta>(`/api/coins/${coin}/window`),
  prices: (coin: string) => get<PricePoint[]>(`/api/coins/${coin}/prices`),
  gap: (coin: string) => get<GapPoint[]>(`/api/coins/${coin}/gap`),
  config: () => get<ConfigField[]>("/api/config"),
  saveConfig: (changes: Record<string, string>) =>
    put<{ ok: boolean }>("/api/config", changes),
  testCredentials: () =>
    post<{ kalshi: boolean; poly: boolean; detail: string }>(
      "/api/config/test-credentials",
    ),
};
