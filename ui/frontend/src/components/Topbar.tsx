import { Pause, Play, RotateCw } from "lucide-react";
import { useState } from "react";
import { api } from "../lib/api";
import { fmtAge } from "../lib/format";
import type { BotMode } from "../lib/types";
import { usePoll } from "../lib/useLive";
import { Badge, Button } from "./ui";

const modeLabel: Record<BotMode, string> = {
  monitor: "MONITOR",
  dry_run: "DRY-RUN",
  live: "LIVE",
};

export function Topbar() {
  const { data: status, refresh } = usePoll(api.status, 2000);
  const [mode, setMode] = useState<BotMode>("dry_run");
  const [busy, setBusy] = useState(false);

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await fn();
      await refresh();
    } finally {
      setBusy(false);
    }
  };

  const running = status?.running ?? false;
  const curMode = status?.mode ?? mode;

  return (
    <header className="flex h-14 shrink-0 items-center justify-between border-b border-[var(--color-border)] bg-[var(--color-surface)] px-5">
      <div className="flex items-center gap-3">
        {running ? (
          <Badge tone="live" dot>
            RUNNING
          </Badge>
        ) : (
          <Badge tone="muted" dot>
            STOPPED
          </Badge>
        )}
        <Badge tone={curMode === "live" ? "down" : curMode === "dry_run" ? "warn" : "accent"}>
          {modeLabel[curMode]}
        </Badge>
        {status?.paused && <Badge tone="warn">PAUSED · balance</Badge>}
        {status?.day_halted && <Badge tone="down">DAY HALTED</Badge>}
        <div className="hidden items-center gap-3 text-xs text-[var(--color-muted)] md:flex">
          <span>
            poly{" "}
            <span className={status?.poly_up ? "text-[var(--color-up)]" : "text-[var(--color-down)]"}>
              {status?.poly_up ? "●" : "○"}
            </span>{" "}
            {fmtAge(status?.poly_age_s ?? null)}
          </span>
          <span>
            kalshi{" "}
            <span className={status?.kalshi_up ? "text-[var(--color-up)]" : "text-[var(--color-down)]"}>
              {status?.kalshi_up ? "●" : "○"}
            </span>{" "}
            {fmtAge(status?.kalshi_age_s ?? null)}
          </span>
          {running && <span>up {fmtAge(status?.uptime_s ?? null)}</span>}
        </div>
      </div>

      <div className="flex items-center gap-2">
        <select
          value={mode}
          onChange={(e) => setMode(e.target.value as BotMode)}
          disabled={running}
          className="rounded-lg border border-[var(--color-border)] bg-[var(--color-surface-2)] px-2 py-1.5 text-sm text-[var(--color-text)] disabled:opacity-50"
        >
          <option value="monitor">Monitor only</option>
          <option value="dry_run">Dry-run</option>
          <option value="live">LIVE</option>
        </select>
        {running ? (
          <>
            <Button tone="default" disabled={busy} onClick={() => run(() => api.restart(curMode))}>
              <RotateCw size={15} /> Restart
            </Button>
            <Button tone="danger" disabled={busy} onClick={() => run(api.stop)}>
              <Pause size={15} /> Stop
            </Button>
          </>
        ) : (
          <Button tone="primary" disabled={busy} onClick={() => run(() => api.start(mode))}>
            <Play size={15} /> Start
          </Button>
        )}
      </div>
    </header>
  );
}
