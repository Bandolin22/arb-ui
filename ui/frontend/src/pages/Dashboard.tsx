import { RefreshCw, Wallet } from "lucide-react";
import { Area, AreaChart, ResponsiveContainer } from "recharts";
import { api } from "../lib/api";
import { fmtCents, fmtPnl, fmtPrice, fmtSecs, fmtUsd, pnlClass } from "../lib/format";
import type { Balance } from "../lib/types";
import { usePoll } from "../lib/useLive";
import { Badge, Button, Card, Spinner, Stat } from "../components/ui";

function BalanceCard({ b }: { b: Balance }) {
  const name = b.platform === "poly" ? "Polymarket" : "Kalshi";
  const color = b.platform === "poly" ? "#8b5cf6" : "#06b6d4";
  const ok = b.usdc != null;
  return (
    <Card>
      <div className="flex items-start justify-between">
        <div className="min-w-0">
          <div className="flex items-center gap-2 text-sm text-[var(--color-muted)]">
            <Wallet size={15} /> {name} balance
          </div>
          <div className="mt-1 text-3xl font-semibold tabular">
            {ok ? fmtUsd(b.usdc) : <span className="text-[var(--color-muted)]">—</span>}
          </div>
          <div className="mt-1 text-xs">
            {ok ? (
              <span className="text-[var(--color-up)]">● live</span>
            ) : (
              <span className="text-[var(--color-down)]" title={b.error ?? ""}>
                ⚠ {b.error ?? "unavailable"}
              </span>
            )}
          </div>
        </div>
        {ok && (
          <div className="h-14 w-28 shrink-0">
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={b.history}>
                <defs>
                  <linearGradient id={`g-${b.platform}`} x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor={color} stopOpacity={0.5} />
                    <stop offset="100%" stopColor={color} stopOpacity={0} />
                  </linearGradient>
                </defs>
                <Area
                  type="monotone"
                  dataKey="usdc"
                  stroke={color}
                  strokeWidth={1.5}
                  fill={`url(#g-${b.platform})`}
                  isAnimationActive={false}
                />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        )}
      </div>
    </Card>
  );
}

export function Dashboard() {
  const { data, loading, refresh } = usePoll(api.dashboard, 2000);

  if (loading && !data) return <Spinner />;
  if (!data) return <div className="text-[var(--color-muted)]">No data.</div>;

  const { balances, pnl, coins } = data;

  return (
    <div className="space-y-5">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <img src="/zerobeta-icon.png" alt="ZeroBeta" className="h-9 w-9 rounded-lg" />
          <div>
            <h1 className="text-xl font-bold tracking-tight">ZeroBeta</h1>
            <p className="text-xs text-[var(--color-muted)]">Dashboard · Polymarket × Kalshi 15m arbitrage</p>
          </div>
        </div>
        <Button tone="ghost" onClick={refresh}>
          <RefreshCw size={15} /> Refresh
        </Button>
      </div>

      {/* Balances */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        {balances.map((b) => (
          <BalanceCard key={b.platform} b={b} />
        ))}
      </div>

      {/* P&L summary */}
      <Card title="Realized P&L">
        <div className="grid grid-cols-2 gap-4 md:grid-cols-6">
          <Stat label="Today" value={<span className={pnlClass(pnl.day_pnl)}>{fmtPnl(pnl.day_pnl)}</span>} />
          <Stat label="7-day" value={<span className={pnlClass(pnl.week_pnl)}>{fmtPnl(pnl.week_pnl)}</span>} />
          <Stat label="Win rate" value={`${(pnl.win_rate * 100).toFixed(0)}%`} />
          <Stat label="Settled" value={pnl.settled} />
          <Stat label="Pending" value={pnl.pending} />
          <Stat
            label="Disagreements"
            value={<span className={pnl.disagreements ? "text-[var(--color-warn)]" : ""}>{pnl.disagreements}</span>}
          />
        </div>
      </Card>

      {/* Per-coin tiles */}
      <div>
        <h2 className="mb-3 text-sm font-medium text-[var(--color-muted)]">Active markets</h2>
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {coins.map((c) => {
            const edgeOk = c.edge >= 0.05;
            return (
              <Card key={c.coin}>
                <div className="flex items-center justify-between">
                  <span className="text-base font-semibold uppercase">{c.coin}</span>
                  <Badge tone={edgeOk ? "up" : "muted"}>{fmtCents(c.edge)} edge</Badge>
                </div>
                <div className="mt-3 grid grid-cols-2 gap-3 text-sm">
                  <div>
                    <div className="text-xs text-[var(--color-muted)]">Poly YES</div>
                    <div className="tabular text-lg">{fmtPrice(c.poly_yes)}</div>
                  </div>
                  <div>
                    <div className="text-xs text-[var(--color-muted)]">Kalshi YES</div>
                    <div className="tabular text-lg">{fmtPrice(c.kalshi_yes)}</div>
                  </div>
                </div>
                <div className="mt-3 flex items-center justify-between border-t border-[var(--color-border-soft)] pt-2 text-xs text-[var(--color-muted)]">
                  <span>close in {fmtSecs(c.secs_to_close)}</span>
                  <span>
                    box {c.box_open}/{c.box_cap} · {c.entries_this_window} entries
                  </span>
                </div>
              </Card>
            );
          })}
        </div>
      </div>

      <RecentActivity />
    </div>
  );
}

function RecentActivity() {
  const { data: trades } = usePoll(() => api.trades("?limit=8"), 3000);
  return (
    <Card title="Recent activity">
      {!trades || trades.length === 0 ? (
        <div className="py-4 text-sm text-[var(--color-muted)]">No trades yet.</div>
      ) : (
        <div className="divide-y divide-[var(--color-border-soft)]">
          {trades.map((t) => (
            <div key={t.id} className="flex items-center justify-between py-2 text-sm">
              <div className="flex items-center gap-3">
                <Badge tone={t.kind === "entry" ? "accent" : t.kind === "hedge" ? "up" : "warn"}>
                  {t.kind}
                </Badge>
                <span className="uppercase">{t.coin}</span>
                <span className="text-[var(--color-muted)]">
                  #{t.trade_id} · {t.direction} · q{t.qty}
                </span>
              </div>
              <div className="flex items-center gap-4">
                <span className="tabular text-[var(--color-muted)]">{fmtUsd(t.cost)}</span>
                {t.outcome && (
                  <span className={`tabular ${pnlClass(t.outcome.pnl)}`}>{fmtPnl(t.outcome.pnl)}</span>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}
