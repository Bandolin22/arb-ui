import { useState } from "react";
import {
  CartesianGrid,
  Line,
  LineChart,
  ReferenceArea,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { api } from "../lib/api";
import { fmtPrice, fmtSecs, fmtUsd } from "../lib/format";
import { usePoll } from "../lib/useLive";
import { Badge, Card, Spinner, Stat } from "../components/ui";

const COINS = ["btc", "eth", "sol", "xrp", "doge", "bnb", "hype"];

const axis = { stroke: "#7d8aa0", fontSize: 11 };
const grid = "#1b2230";

function tip(formatter: (v: number) => string) {
  return (
    <Tooltip
      contentStyle={{
        background: "#11161f",
        border: "1px solid #232b3a",
        borderRadius: 8,
        fontSize: 12,
      }}
      labelFormatter={(l) => `T-${fmtSecs(Number(l))}`}
      formatter={(v: number, name) => [formatter(v), name]}
    />
  );
}

export function BotDetail() {
  const [coin, setCoin] = useState("btc");
  const { data: meta } = usePoll(() => api.window(coin), 2000, [coin]);
  const { data: prices, loading: pl } = usePoll(() => api.prices(coin), 2000, [coin]);
  const { data: gap, loading: gl } = usePoll(() => api.gap(coin), 2000, [coin]);

  return (
    <div className="space-y-5">
      <div className="flex items-center justify-between">
        <h1 className="text-lg font-semibold">Bot Detail</h1>
        <div className="flex gap-1 rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] p-1">
          {COINS.map((c) => (
            <button
              key={c}
              onClick={() => setCoin(c)}
              className={`rounded-md px-3 py-1 text-sm uppercase transition ${
                coin === c ? "bg-[var(--color-accent)] text-white" : "text-[var(--color-muted)]"
              }`}
            >
              {c}
            </button>
          ))}
        </div>
      </div>

      {/* Window meta */}
      <Card>
        <div className="grid grid-cols-2 gap-4 md:grid-cols-5">
          <Stat label="Close in" value={fmtSecs(meta?.secs_to_close)} />
          <Stat label="Kalshi strike" value={fmtUsd(meta?.kalshi_strike, 0)} />
          <Stat
            label="Poly start"
            value={fmtUsd(meta?.poly_start, 0)}
            sub={meta?.poly_start_src}
          />
          <Stat
            label="Start gap"
            value={<span className={(meta?.start_gap ?? 0) > 30 ? "text-[var(--color-warn)]" : ""}>{fmtUsd(meta?.start_gap, 0)}</span>}
          />
          <div>
            <div className="text-xs uppercase tracking-wide text-[var(--color-muted)]">Box quarters</div>
            <div className="mt-1.5 flex flex-wrap gap-1">
              <Badge tone={meta?.box.py ? "up" : "muted"}>PY {meta?.box.py ?? 0}</Badge>
              <Badge tone={meta?.box.kn ? "up" : "muted"}>KN {meta?.box.kn ?? 0}</Badge>
              <Badge tone={meta?.box.pn ? "up" : "muted"}>PN {meta?.box.pn ?? 0}</Badge>
              <Badge tone={meta?.box.ky ? "up" : "muted"}>KY {meta?.box.ky ?? 0}</Badge>
            </div>
          </div>
        </div>
      </Card>

      {/* Chart 1: YES forward */}
      <Card title="YES forward — Poly vs Kalshi" right={<span className="text-xs text-[var(--color-muted)]">executable YES ask</span>}>
        {pl && !prices ? (
          <Spinner />
        ) : (
          <div className="h-72">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={prices ?? []} margin={{ top: 5, right: 10, bottom: 5, left: -10 }}>
                <CartesianGrid stroke={grid} vertical={false} />
                <XAxis dataKey="secs_to_close" reversed tick={axis} tickFormatter={(v) => fmtSecs(v)} />
                <YAxis domain={[0, 1]} tick={axis} tickFormatter={(v) => v.toFixed(2)} />
                {tip(fmtPrice)}
                <ReferenceArea y1={0.49} y2={0.51} fill="#f59e0b" fillOpacity={0.08} />
                <ReferenceLine y={0.5} stroke="#3a4456" strokeDasharray="3 3" />
                <Line type="monotone" dataKey="poly_yes" name="Poly YES" stroke="#8b5cf6" strokeWidth={1.8} dot={false} isAnimationActive={false} />
                <Line type="monotone" dataKey="kalshi_yes" name="Kalshi YES" stroke="#06b6d4" strokeWidth={1.8} dot={false} isAnimationActive={false} />
              </LineChart>
            </ResponsiveContainer>
          </div>
        )}
      </Card>

      {/* Chart 2: start-price gap */}
      <Card
        title="Start-price gap — Pyth vs Kalshi"
        right={<span className="text-xs text-[var(--color-muted)]">split-risk band shaded</span>}
      >
        {gl && !gap ? (
          <Spinner />
        ) : (
          <div className="h-72">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={gap ?? []} margin={{ top: 5, right: 10, bottom: 5, left: 10 }}>
                <CartesianGrid stroke={grid} vertical={false} />
                <XAxis dataKey="secs_to_close" reversed tick={axis} tickFormatter={(v) => fmtSecs(v)} />
                <YAxis domain={["auto", "auto"]} tick={axis} tickFormatter={(v) => `$${(v / 1000).toFixed(1)}k`} width={56} />
                {tip((v) => fmtUsd(v, 0))}
                {meta && (
                  <ReferenceArea
                    y1={Math.min(meta.poly_start, meta.kalshi_strike)}
                    y2={Math.max(meta.poly_start, meta.kalshi_strike)}
                    fill="#ef4444"
                    fillOpacity={0.08}
                  />
                )}
                <Line type="monotone" dataKey="kalshi_strike" name="Kalshi strike" stroke="#06b6d4" strokeWidth={1.4} strokeDasharray="4 3" dot={false} isAnimationActive={false} />
                <Line type="monotone" dataKey="poly_start" name="Poly start (Pyth)" stroke="#8b5cf6" strokeWidth={1.4} strokeDasharray="4 3" dot={false} isAnimationActive={false} />
                <Line type="monotone" dataKey="live_btc" name="Live BTC (Pyth)" stroke="#22c55e" strokeWidth={2} dot={false} isAnimationActive={false} />
              </LineChart>
            </ResponsiveContainer>
          </div>
        )}
        <p className="mt-3 text-xs leading-relaxed text-[var(--color-muted)]">
          A split (platforms resolve oppositely) is only possible if the close lands inside the
          shaded band between the two start references. When live BTC moves decisively outside it,
          split risk drops toward zero.
        </p>
      </Card>
    </div>
  );
}
