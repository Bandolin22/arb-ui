import clsx from "clsx";
import {
  Activity,
  LayoutDashboard,
  LineChart,
  ScrollText,
  Settings,
  TerminalSquare,
} from "lucide-react";
import type { ReactNode } from "react";
import { NavLink } from "react-router-dom";
import { Topbar } from "./Topbar";

const nav = [
  { to: "/", label: "Dashboard", icon: LayoutDashboard, end: true },
  { to: "/orders", label: "Order Log", icon: ScrollText },
  { to: "/status", label: "Bot Status", icon: Activity },
  { to: "/detail", label: "Bot Detail", icon: LineChart },
  { to: "/terminal", label: "Terminal", icon: TerminalSquare },
  { to: "/settings", label: "Settings", icon: Settings },
];

export function Layout({ children }: { children: ReactNode }) {
  return (
    <div className="flex h-screen overflow-hidden">
      <aside className="flex w-56 shrink-0 flex-col border-r border-[var(--color-border)] bg-[var(--color-surface)]">
        <div className="flex h-14 items-center gap-2 border-b border-[var(--color-border-soft)] px-4">
          <img src="/zerobeta-wordmark.png" alt="ZeroBeta" className="h-8 w-auto" />
        </div>
        <nav className="flex-1 space-y-1 p-3">
          {nav.map((n) => (
            <NavLink
              key={n.to}
              to={n.to}
              end={n.end}
              className={({ isActive }) =>
                clsx(
                  "flex items-center gap-3 rounded-lg px-3 py-2 text-sm transition",
                  isActive
                    ? "bg-[var(--color-accent)]/15 text-[var(--color-text)]"
                    : "text-[var(--color-muted)] hover:bg-[var(--color-surface-2)] hover:text-[var(--color-text)]",
                )
              }
            >
              <n.icon size={17} />
              {n.label}
            </NavLink>
          ))}
        </nav>
        <div className="border-t border-[var(--color-border-soft)] p-3 text-[10px] text-[var(--color-muted)]">
          arb-poc · local desktop
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <Topbar />
        <main className="flex-1 overflow-y-auto p-5">{children}</main>
      </div>
    </div>
  );
}
