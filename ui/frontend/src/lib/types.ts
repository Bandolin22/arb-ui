export type BotMode = "monitor" | "dry_run" | "live";

export interface BotStatus {
  running: boolean;
  mode: BotMode;
  uptime_s: number;
  run_id: number | null;
  poly_up: boolean;
  kalshi_up: boolean;
  poly_age_s: number | null;
  kalshi_age_s: number | null;
  clock_offset_ms: number;
  paused: boolean;
  day_halted: boolean;
  last_error: string | null;
  active_coins: string[];
}

export interface Balance {
  platform: "poly" | "kalshi";
  usdc: number | null;
  age_s: number;
  history: { ts: number; usdc: number }[];
  source: "live" | "error";
  error: string | null;
}

export interface LogPayload {
  source: string;
  lines: string[];
  available: string[];
}

export interface CoinTile {
  coin: string;
  poly_yes: number;
  kalshi_yes: number;
  edge: number;
  secs_to_close: number;
  box_open: number;
  box_cap: number;
  entries_this_window: number;
}

export interface PnlSummary {
  day_pnl: number;
  week_pnl: number;
  win_rate: number;
  settled: number;
  pending: number;
  disagreements: number;
}

export interface DashboardPayload {
  status: BotStatus;
  balances: Balance[];
  pnl: PnlSummary;
  coins: CoinTile[];
}

export interface Trade {
  id: number;
  trade_id: string;
  ts: number;
  coin: string;
  kind: "entry" | "hedge" | "unwind" | "panic_sell" | "exit_sell";
  direction: string;
  qty: number;
  edge: number;
  cost: number;
  poly_side: string;
  poly_quote: number;
  poly_fill: number | null;
  poly_status: string;
  kalshi_side: string;
  kalshi_quote: number;
  kalshi_fill: number | null;
  kalshi_status: string;
  note: string;
  outcome?: { poly: string; kalshi: string; agree: boolean; pnl: number } | null;
}

export interface Reject {
  ts: number;
  coin: string;
  reason: string;
  detail: string;
}

export interface PricePoint {
  ts: number;
  secs_to_close: number;
  poly_yes: number;
  kalshi_yes: number;
}

export interface GapPoint {
  ts: number;
  secs_to_close: number;
  poly_start: number;
  kalshi_strike: number;
  live_btc: number;
}

export interface WindowMeta {
  coin: string;
  window_id: string;
  open_ts: number;
  close_ts: number;
  secs_to_close: number;
  poly_start: number;
  poly_start_src: string;
  kalshi_strike: number;
  start_gap: number;
  box: { py: number; pn: number; ky: number; kn: number };
}

export interface ConfigField {
  key: string;
  value: string;
  group: string;
  type: "number" | "enum" | "bool" | "text" | "secret" | "textarea";
  unit?: string;
  min?: number;
  max?: number;
  options?: string[];
  help: string;
  requires_restart: boolean;
  is_secret: boolean;
}
