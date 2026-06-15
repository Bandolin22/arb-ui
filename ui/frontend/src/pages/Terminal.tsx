import { Pause, Play } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { api } from "../lib/api";
import { usePoll } from "../lib/useLive";
import { Button } from "../components/ui";

const SOURCE_LABEL: Record<string, string> = {
  events: "App events",
  monitor: "monitor.log",
  trades: "arb_trades.txt",
  rejects: "arb_rejects.txt",
  errors: "arb_errors.log",
};

const lineClass = (l: string) => {
  const s = l.toLowerCase();
  if (s.includes("[error") || s.includes("naked") || s.includes("flatten manually") || /loss|✗/.test(l))
    return "text-[var(--color-down)]";
  if (s.includes("[warn") || s.includes("disagree") || s.includes("[skip")) return "text-[var(--color-warn)]";
  if (s.includes("[entry") || s.includes("[hedge") || s.includes("placed") || /✓|win|profit/.test(l))
    return "text-[var(--color-up)]";
  return "text-[var(--color-text)]";
};

export function Terminal() {
  const [source, setSource] = useState("events");
  const [paused, setPaused] = useState(false);
  const { data } = usePoll(() => api.logs(source, 500), 2000, [source]);
  const boxRef = useRef<HTMLDivElement>(null);
  const stick = useRef(true);

  useEffect(() => {
    if (paused || !stick.current) return;
    const el = boxRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [data, paused]);

  const onScroll = () => {
    const el = boxRef.current;
    if (!el) return;
    stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
  };

  const sources = data?.available ?? ["events", "monitor", "trades", "rejects", "errors"];
  const lines = data?.lines ?? [];

  return (
    <div className="flex h-full flex-col space-y-3">
      <div className="flex items-center justify-between">
        <h1 className="text-lg font-semibold">Terminal</h1>
        <Button tone="ghost" onClick={() => setPaused((p) => !p)}>
          {paused ? <Play size={15} /> : <Pause size={15} />} {paused ? "Resume" : "Pause"} autoscroll
        </Button>
      </div>

      <div className="flex flex-wrap gap-1 rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] p-1">
        {sources.map((s) => (
          <button
            key={s}
            onClick={() => setSource(s)}
            className={`rounded-md px-3 py-1 text-sm transition ${
              source === s
                ? "bg-[var(--color-accent)] text-white"
                : "text-[var(--color-muted)] hover:text-[var(--color-text)]"
            }`}
          >
            {SOURCE_LABEL[s] ?? s}
          </button>
        ))}
      </div>

      <div
        ref={boxRef}
        onScroll={onScroll}
        className="flex-1 overflow-auto rounded-xl border border-[var(--color-border)] bg-black/40 p-3 font-mono text-xs leading-relaxed"
      >
        {lines.length === 0 ? (
          <div className="text-[var(--color-muted)]">No output.</div>
        ) : (
          lines.map((l, i) => (
            <div key={i} className={`whitespace-pre-wrap break-all ${lineClass(l)}`}>
              {l || " "}
            </div>
          ))
        )}
      </div>

      <p className="text-xs text-[var(--color-muted)]">
        Tailing <span className="font-mono">{SOURCE_LABEL[source] ?? source}</span> · refreshes every 2s.
        Bot stdout will appear in <span className="font-mono">monitor.log</span> once the supervisor runs
        the live bot; <span className="font-mono">App events</span> shows UI/supervisor actions now.
      </p>
    </div>
  );
}
