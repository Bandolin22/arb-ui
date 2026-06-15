import { CheckCircle2, Save, ShieldCheck } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { api } from "../lib/api";
import type { ConfigField } from "../lib/types";
import { Badge, Button, Card, Spinner } from "../components/ui";

const GROUP_ORDER = [
  "Credentials",
  "Coins & monitor",
  "Core edge & sizing",
  "Execution",
  "Kalshi maker",
  "Box mode",
  "Guards & circuit breaker",
];

function Field({
  f,
  value,
  onChange,
}: {
  f: ConfigField;
  value: string;
  onChange: (v: string) => void;
}) {
  const common =
    "w-full rounded-lg border border-[var(--color-border)] bg-[var(--color-surface-2)] px-3 py-1.5 text-sm text-[var(--color-text)] focus:border-[var(--color-accent)] focus:outline-none";
  return (
    <div className="grid grid-cols-1 gap-1 py-2.5 md:grid-cols-[260px_1fr] md:items-start md:gap-4">
      <div>
        <div className="flex items-center gap-2">
          <label className="font-mono text-xs text-[var(--color-text)]">{f.key}</label>
          {f.unit && <span className="text-[10px] text-[var(--color-muted)]">{f.unit}</span>}
          {f.requires_restart && <Badge tone="warn">restart</Badge>}
        </div>
        <p className="mt-0.5 text-[11px] leading-snug text-[var(--color-muted)]">{f.help}</p>
      </div>
      <div>
        {f.type === "textarea" ? (
          <textarea
            value={value}
            onChange={(e) => onChange(e.target.value)}
            rows={5}
            spellCheck={false}
            className={`${common} font-mono`}
            placeholder={f.is_secret ? "•••••• (unchanged — paste full PEM to replace)" : ""}
          />
        ) : f.type === "bool" ? (
          <select value={value} onChange={(e) => onChange(e.target.value)} className={common}>
            <option value="1">on (1)</option>
            <option value="0">off (0)</option>
          </select>
        ) : f.type === "enum" ? (
          <select value={value} onChange={(e) => onChange(e.target.value)} className={common}>
            {f.options?.map((o) => (
              <option key={o} value={o}>
                {o}
              </option>
            ))}
          </select>
        ) : (
          <input
            type={f.type === "secret" ? "password" : f.type === "number" ? "number" : "text"}
            value={value}
            min={f.min}
            max={f.max}
            step="any"
            onChange={(e) => onChange(e.target.value)}
            className={common}
            placeholder={f.is_secret ? "•••••• (unchanged)" : ""}
          />
        )}
      </div>
    </div>
  );
}

export function SettingsPage() {
  const [fields, setFields] = useState<ConfigField[] | null>(null);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [test, setTest] = useState<string | null>(null);

  useEffect(() => {
    api.config().then((f) => {
      setFields(f);
      setDraft(Object.fromEntries(f.map((x) => [x.key, x.value])));
    });
  }, []);

  const dirty = useMemo(() => {
    if (!fields) return false;
    return fields.some((f) => draft[f.key] !== f.value);
  }, [fields, draft]);

  const grouped = useMemo(() => {
    const m: Record<string, ConfigField[]> = {};
    (fields ?? []).forEach((f) => {
      (m[f.group] ??= []).push(f);
    });
    return m;
  }, [fields]);

  if (!fields) return <Spinner />;

  const changed = () =>
    Object.fromEntries(fields.filter((f) => draft[f.key] !== f.value).map((f) => [f.key, draft[f.key]]));

  const save = async (restart: boolean) => {
    setSaving(true);
    try {
      await api.saveConfig(changed());
      if (restart) await api.restart("dry_run");
      const fresh = await api.config();
      setFields(fresh);
      setDraft(Object.fromEntries(fresh.map((x) => [x.key, x.value])));
      setSaved(true);
      setTimeout(() => setSaved(false), 2500);
    } finally {
      setSaving(false);
    }
  };

  const runTest = async () => {
    setTest("testing…");
    try {
      const r = await api.testCredentials();
      setTest(`Kalshi ${r.kalshi ? "✓" : "✗"} · Poly ${r.poly ? "✓" : "✗"} — ${r.detail}`);
    } catch {
      setTest("test failed");
    }
  };

  return (
    <div className="space-y-5 pb-20">
      <div className="flex items-center justify-between">
        <h1 className="text-lg font-semibold">Settings</h1>
        <div className="flex items-center gap-2">
          {saved && (
            <span className="flex items-center gap-1 text-sm text-[var(--color-up)]">
              <CheckCircle2 size={15} /> saved
            </span>
          )}
          <Button onClick={runTest} tone="ghost">
            <ShieldCheck size={15} /> Test credentials
          </Button>
          <Button onClick={() => save(false)} disabled={!dirty || saving} tone="default">
            <Save size={15} /> Save
          </Button>
          <Button onClick={() => save(true)} disabled={!dirty || saving} tone="primary">
            Apply &amp; Restart
          </Button>
        </div>
      </div>

      {test && <Card><div className="text-sm">{test}</div></Card>}

      {GROUP_ORDER.filter((g) => grouped[g]).map((g) => (
        <Card key={g} title={g}>
          <div className="divide-y divide-[var(--color-border-soft)]">
            {grouped[g].map((f) => (
              <Field key={f.key} f={f} value={draft[f.key] ?? ""} onChange={(v) => setDraft((d) => ({ ...d, [f.key]: v }))} />
            ))}
          </div>
        </Card>
      ))}
    </div>
  );
}
