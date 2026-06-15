import { api } from "../lib/api";
import { fmtAge } from "../lib/format";
import { usePoll } from "../lib/useLive";
import { Badge, Card, Spinner } from "../components/ui";

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-center justify-between border-b border-[var(--color-border-soft)] py-2 text-sm last:border-0">
      <span className="text-[var(--color-muted)]">{label}</span>
      <span className="tabular">{children}</span>
    </div>
  );
}

export function BotStatusPage() {
  const { data: s, loading } = usePoll(api.status, 2000);
  if (loading && !s) return <Spinner />;
  if (!s) return <div className="text-[var(--color-muted)]">No status.</div>;

  return (
    <div className="space-y-5">
      <h1 className="text-lg font-semibold">Bot Status</h1>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <Card title="Process">
          <Row label="State">
            {s.running ? <Badge tone="live" dot>running</Badge> : <Badge tone="muted">stopped</Badge>}
          </Row>
          <Row label="Mode">
            <Badge tone={s.mode === "live" ? "down" : s.mode === "dry_run" ? "warn" : "accent"}>
              {s.mode}
            </Badge>
          </Row>
          <Row label="Run ID">{s.run_id ?? "—"}</Row>
          <Row label="Uptime">{fmtAge(s.uptime_s)}</Row>
          <Row label="Active coins">{s.active_coins.join(", ") || "—"}</Row>
          <Row label="Last error">
            {s.last_error ? <span className="text-[var(--color-down)]">{s.last_error}</span> : "none"}
          </Row>
        </Card>

        <Card title="Feeds & clock">
          <Row label="PolyMarket WS">
            <span className={s.poly_up ? "text-[var(--color-up)]" : "text-[var(--color-down)]"}>
              {s.poly_up ? "connected" : "down"}
            </span>
          </Row>
          <Row label="Poly last tick">{fmtAge(s.poly_age_s)}</Row>
          <Row label="Kalshi WS">
            <span className={s.kalshi_up ? "text-[var(--color-up)]" : "text-[var(--color-down)]"}>
              {s.kalshi_up ? "connected" : "down"}
            </span>
          </Row>
          <Row label="Kalshi last tick">{fmtAge(s.kalshi_age_s)}</Row>
          <Row label="Clock offset">{s.clock_offset_ms.toFixed(0)} ms</Row>
        </Card>

        <Card title="Guards & circuit breaker">
          <Row label="Balance pause">
            {s.paused ? <Badge tone="warn">paused</Badge> : <Badge tone="up">ok</Badge>}
          </Row>
          <Row label="Daily halt">
            {s.day_halted ? <Badge tone="down">halted</Badge> : <Badge tone="up">active</Badge>}
          </Row>
        </Card>

        <Card title="Notes">
          <p className="text-sm leading-relaxed text-[var(--color-muted)]">
            Most <code>ARB_*</code> settings are read once at startup. After editing them in
            Settings, use <strong>Apply &amp; Restart</strong> for changes to take effect. The
            effective config the running bot started with is captured per run for audit.
          </p>
        </Card>
      </div>
    </div>
  );
}
