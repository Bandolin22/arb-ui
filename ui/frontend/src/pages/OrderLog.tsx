import { useState } from "react";
import { api } from "../lib/api";
import { fmtCents, fmtDateTime, fmtPnl, fmtPrice, fmtUsd, pnlClass } from "../lib/format";
import { usePoll } from "../lib/useLive";
import { Badge, Card, Spinner } from "../components/ui";

const KINDS = ["all", "entry", "hedge", "unwind", "panic_sell", "exit_sell"];

function legCell(side: string, quote: number, fill: number | null, status: string) {
  const ok = status === "PLACED" || status === "DRY-RUN";
  return (
    <div className="flex flex-col">
      <span className="tabular">
        {side} {fmtPrice(quote)} → {fill == null ? "n/a" : fmtPrice(fill)}
      </span>
      <span className={ok ? "text-[var(--color-up)]" : "text-[var(--color-down)]"}>
        {ok ? "✓" : "✗"} {status}
      </span>
    </div>
  );
}

export function OrderLog() {
  const [tab, setTab] = useState<"trades" | "rejects">("trades");
  const [kind, setKind] = useState("all");
  const [coin, setCoin] = useState("");

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <h1 className="text-lg font-semibold">Order Log</h1>
        <div className="flex gap-1 rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] p-1">
          {(["trades", "rejects"] as const).map((t) => (
            <button
              key={t}
              onClick={() => setTab(t)}
              className={`rounded-md px-3 py-1 text-sm capitalize transition ${
                tab === t ? "bg-[var(--color-accent)] text-white" : "text-[var(--color-muted)]"
              }`}
            >
              {t}
            </button>
          ))}
        </div>
      </div>

      {tab === "trades" ? (
        <>
          <div className="flex flex-wrap gap-2">
            <select
              value={kind}
              onChange={(e) => setKind(e.target.value)}
              className="rounded-lg border border-[var(--color-border)] bg-[var(--color-surface-2)] px-2 py-1.5 text-sm"
            >
              {KINDS.map((k) => (
                <option key={k} value={k}>
                  {k}
                </option>
              ))}
            </select>
            <input
              value={coin}
              onChange={(e) => setCoin(e.target.value)}
              placeholder="coin filter"
              className="rounded-lg border border-[var(--color-border)] bg-[var(--color-surface-2)] px-3 py-1.5 text-sm placeholder:text-[var(--color-muted)]"
            />
          </div>
          <TradesTable kind={kind} coin={coin} />
        </>
      ) : (
        <RejectsTable />
      )}
    </div>
  );
}

function TradesTable({ kind, coin }: { kind: string; coin: string }) {
  const q = new URLSearchParams();
  if (kind !== "all") q.set("kind", kind);
  if (coin) q.set("coin", coin.toLowerCase());
  q.set("limit", "200");
  const { data, loading } = usePoll(() => api.trades(`?${q.toString()}`), 3000, [kind, coin]);

  if (loading && !data) return <Spinner />;
  const rows = data ?? [];

  return (
    <Card bodyClass="p-0">
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead className="border-b border-[var(--color-border)] text-left text-xs uppercase text-[var(--color-muted)]">
            <tr>
              {["Time", "Coin", "Kind", "Dir", "Qty", "Edge", "Poly leg", "Kalshi leg", "Cost", "Result"].map(
                (h) => (
                  <th key={h} className="px-3 py-2 font-medium">
                    {h}
                  </th>
                ),
              )}
            </tr>
          </thead>
          <tbody className="divide-y divide-[var(--color-border-soft)]">
            {rows.length === 0 && (
              <tr>
                <td colSpan={10} className="px-3 py-6 text-center text-[var(--color-muted)]">
                  No trades match.
                </td>
              </tr>
            )}
            {rows.map((t) => (
              <tr key={t.id} className="hover:bg-[var(--color-surface-2)]/50">
                <td className="whitespace-nowrap px-3 py-2 text-[var(--color-muted)]">{fmtDateTime(t.ts)}</td>
                <td className="px-3 py-2 uppercase">{t.coin}</td>
                <td className="px-3 py-2">
                  <Badge tone={t.kind === "entry" ? "accent" : t.kind === "hedge" ? "up" : "warn"}>
                    {t.kind}
                  </Badge>
                </td>
                <td className="px-3 py-2 tabular">{t.direction}</td>
                <td className="px-3 py-2 tabular">{t.qty}</td>
                <td className="px-3 py-2 tabular">{fmtCents(t.edge)}</td>
                <td className="px-3 py-2 text-xs">{legCell(t.poly_side, t.poly_quote, t.poly_fill, t.poly_status)}</td>
                <td className="px-3 py-2 text-xs">
                  {legCell(t.kalshi_side, t.kalshi_quote, t.kalshi_fill, t.kalshi_status)}
                </td>
                <td className="px-3 py-2 tabular">{fmtUsd(t.cost)}</td>
                <td className="px-3 py-2">
                  {t.outcome ? (
                    <div className="flex flex-col">
                      <span className={`tabular ${pnlClass(t.outcome.pnl)}`}>{fmtPnl(t.outcome.pnl)}</span>
                      <span className={t.outcome.agree ? "text-[var(--color-muted)]" : "text-[var(--color-warn)]"}>
                        {t.outcome.poly}/{t.outcome.kalshi} {t.outcome.agree ? "" : "⚠"}
                      </span>
                    </div>
                  ) : (
                    <span className="text-[var(--color-muted)]">pending</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Card>
  );
}

function RejectsTable() {
  const { data, loading } = usePoll(() => api.rejects("?limit=200"), 3000);
  if (loading && !data) return <Spinner />;
  const rows = data ?? [];
  return (
    <Card bodyClass="p-0">
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead className="border-b border-[var(--color-border)] text-left text-xs uppercase text-[var(--color-muted)]">
            <tr>
              {["Time", "Coin", "Reason", "Detail"].map((h) => (
                <th key={h} className="px-3 py-2 font-medium">
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-[var(--color-border-soft)]">
            {rows.map((r, i) => (
              <tr key={i} className="hover:bg-[var(--color-surface-2)]/50">
                <td className="whitespace-nowrap px-3 py-2 text-[var(--color-muted)]">{fmtDateTime(r.ts)}</td>
                <td className="px-3 py-2 uppercase">{r.coin}</td>
                <td className="px-3 py-2">
                  <Badge tone="muted">{r.reason}</Badge>
                </td>
                <td className="px-3 py-2 text-[var(--color-muted)]">{r.detail}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Card>
  );
}
