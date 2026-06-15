import clsx from "clsx";
import type { ReactNode } from "react";

export function Card({
  title,
  right,
  children,
  className,
  bodyClass,
}: {
  title?: ReactNode;
  right?: ReactNode;
  children: ReactNode;
  className?: string;
  bodyClass?: string;
}) {
  return (
    <div
      className={clsx(
        "rounded-xl border border-[var(--color-border)] bg-[var(--color-surface)]",
        className,
      )}
    >
      {title && (
        <div className="flex items-center justify-between border-b border-[var(--color-border-soft)] px-4 py-2.5">
          <h3 className="text-sm font-medium text-[var(--color-text)]">{title}</h3>
          {right}
        </div>
      )}
      <div className={clsx("p-4", bodyClass)}>{children}</div>
    </div>
  );
}

export function Stat({
  label,
  value,
  sub,
  className,
}: {
  label: string;
  value: ReactNode;
  sub?: ReactNode;
  className?: string;
}) {
  return (
    <div className={className}>
      <div className="text-xs uppercase tracking-wide text-[var(--color-muted)]">{label}</div>
      <div className="mt-1 text-2xl font-semibold tabular">{value}</div>
      {sub && <div className="mt-0.5 text-xs text-[var(--color-muted)]">{sub}</div>}
    </div>
  );
}

type Tone = "up" | "down" | "warn" | "accent" | "muted" | "live";
const toneClasses: Record<Tone, string> = {
  up: "bg-[var(--color-up)]/15 text-[var(--color-up)] border-[var(--color-up)]/30",
  down: "bg-[var(--color-down)]/15 text-[var(--color-down)] border-[var(--color-down)]/30",
  warn: "bg-[var(--color-warn)]/15 text-[var(--color-warn)] border-[var(--color-warn)]/30",
  accent: "bg-[var(--color-accent)]/15 text-[var(--color-accent)] border-[var(--color-accent)]/30",
  muted: "bg-[var(--color-surface-2)] text-[var(--color-muted)] border-[var(--color-border)]",
  live: "bg-[var(--color-up)]/15 text-[var(--color-up)] border-[var(--color-up)]/30",
};

export function Badge({
  tone = "muted",
  children,
  dot,
}: {
  tone?: Tone;
  children: ReactNode;
  dot?: boolean;
}) {
  return (
    <span
      className={clsx(
        "inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 text-xs font-medium",
        toneClasses[tone],
      )}
    >
      {dot && (
        <span
          className={clsx("h-1.5 w-1.5 rounded-full bg-current", tone === "live" && "live-dot")}
        />
      )}
      {children}
    </span>
  );
}

export function Button({
  children,
  onClick,
  tone = "default",
  disabled,
  className,
  type = "button",
}: {
  children: ReactNode;
  onClick?: () => void;
  tone?: "default" | "primary" | "danger" | "ghost";
  disabled?: boolean;
  className?: string;
  type?: "button" | "submit";
}) {
  const tones = {
    default:
      "bg-[var(--color-surface-2)] hover:bg-[#1d2533] border border-[var(--color-border)] text-[var(--color-text)]",
    primary: "bg-[var(--color-accent)] hover:brightness-110 text-white border border-transparent",
    danger: "bg-[var(--color-down)] hover:brightness-110 text-white border border-transparent",
    ghost: "hover:bg-[var(--color-surface-2)] text-[var(--color-muted)] border border-transparent",
  };
  return (
    <button
      type={type}
      onClick={onClick}
      disabled={disabled}
      className={clsx(
        "inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-sm font-medium transition disabled:cursor-not-allowed disabled:opacity-40",
        tones[tone],
        className,
      )}
    >
      {children}
    </button>
  );
}

export function Spinner() {
  return (
    <div className="flex items-center justify-center py-10 text-[var(--color-muted)]">
      <div className="h-5 w-5 animate-spin rounded-full border-2 border-[var(--color-border)] border-t-[var(--color-accent)]" />
    </div>
  );
}
