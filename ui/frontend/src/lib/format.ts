export const fmtUsd = (v: number | null | undefined, d = 2) =>
  v == null ? "—" : `$${v.toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d })}`;

export const fmtPnl = (v: number | null | undefined) =>
  v == null ? "—" : `${v >= 0 ? "+" : "−"}$${Math.abs(v).toFixed(2)}`;

export const fmtCents = (v: number | null | undefined) =>
  v == null ? "—" : `${(v * 100).toFixed(1)}¢`;

export const fmtPrice = (v: number | null | undefined) =>
  v == null ? "—" : v.toFixed(3);

export const fmtPct = (v: number | null | undefined, d = 1) =>
  v == null ? "—" : `${(v * 100).toFixed(d)}%`;

export const fmtSecs = (s: number | null | undefined) => {
  if (s == null) return "—";
  if (s < 0) return "closed";
  const m = Math.floor(s / 60);
  const sec = Math.floor(s % 60);
  return `${m}:${sec.toString().padStart(2, "0")}`;
};

export const fmtAge = (s: number | null | undefined) => {
  if (s == null) return "—";
  if (s < 60) return `${Math.floor(s)}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  return `${Math.floor(s / 3600)}h`;
};

export const fmtTime = (ts: number) =>
  new Date(ts * 1000).toLocaleTimeString(undefined, { hour12: false });

export const fmtDateTime = (ts: number) =>
  new Date(ts * 1000).toLocaleString(undefined, { hour12: false });

export const pnlClass = (v: number) =>
  v > 0 ? "text-[var(--color-up)]" : v < 0 ? "text-[var(--color-down)]" : "text-[var(--color-muted)]";
