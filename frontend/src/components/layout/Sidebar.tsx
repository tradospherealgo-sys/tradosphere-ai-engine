import { NavLink } from "react-router-dom";
import { ShieldCheck, X } from "lucide-react";
import { cn } from "@/lib/utils";
import { NAV_ITEMS, type NavItem } from "./navigation";
import { Button } from "../ui/button";

const SECTION_LABELS: Record<NavItem["section"], string> = {
  workspace: "Market & Analysis",
  analytics: "Evaluation & Records",
  system: "Operations",
};

function SidebarNavGroup({
  section,
  items,
  onNavigate,
}: {
  section: NavItem["section"];
  items: NavItem[];
  onNavigate?: () => void;
}) {
  return (
    <div className="flex flex-col gap-1">
      <div className="px-3 pb-1 pt-2 text-[11px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
        {SECTION_LABELS[section]}
      </div>
      {items.map((item) => {
        const Icon = item.icon;
        return (
          <NavLink
            key={item.id}
            to={item.path}
            end={item.path === "/"}
            onClick={onNavigate}
            className={({ isActive }) =>
              cn(
                "flex items-center gap-2.5 rounded-[var(--radius-md)] px-3 py-2 text-[13px] font-medium transition-colors",
                isActive
                  ? "bg-[var(--bg-surface-subtle)] text-[var(--text-primary)] border border-[var(--border-default)]"
                  : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] border border-transparent",
              )
            }
          >
            <Icon className="h-4 w-4 shrink-0" />
            <span className="truncate">{item.label}</span>
          </NavLink>
        );
      })}
    </div>
  );
}

export function Sidebar({
  mobileOpen,
  onCloseMobile,
}: {
  mobileOpen: boolean;
  onCloseMobile: () => void;
}) {
  const sections: NavItem["section"][] = ["workspace", "analytics", "system"];

  const renderNav = (onNavigate?: () => void) => (
    <div className="flex h-full flex-col justify-between bg-[var(--bg-surface)]">
      <div>
        <div className="flex h-14 items-center justify-between border-b border-[var(--border-default)] px-4">
          <div className="flex items-center gap-2.5">
            <div className="flex h-7 w-7 items-center justify-center rounded-[var(--radius-md)] bg-[var(--accent-primary)] text-xs font-bold text-[var(--accent-primary-foreground)]">
              TS
            </div>
            <div className="leading-tight">
              <div className="text-sm font-semibold tracking-tight text-[var(--text-primary)]">
                Tradosphere AI
              </div>
              <div className="text-[11px] text-[var(--text-muted)]">
                Delta Exchange India
              </div>
            </div>
          </div>
          {onNavigate ? (
            <Button
              variant="ghost"
              size="icon"
              className="lg:hidden"
              aria-label="Close navigation menu"
              onClick={onNavigate}
            >
              <X className="h-4 w-4" />
            </Button>
          ) : null}
        </div>

        <nav
          aria-label="Primary Navigation"
          className="flex flex-col gap-3 px-2.5 py-3"
        >
          {sections.map((section) => (
            <SidebarNavGroup
              key={section}
              section={section}
              items={NAV_ITEMS.filter((n) => n.section === section)}
              onNavigate={onNavigate}
            />
          ))}
        </nav>
      </div>

      <div className="border-t border-[var(--border-default)] p-3">
        <div className="flex items-start gap-2 rounded-[var(--radius-md)] bg-[var(--bg-surface-subtle)] p-2.5 text-[11px] text-[var(--text-secondary)]">
          <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--accent-primary)]" />
          <span>Paper simulation only. Live exchange orders disabled.</span>
        </div>
      </div>
    </div>
  );

  return (
    <>
      <aside className="hidden w-60 shrink-0 border-r border-[var(--border-default)] lg:block">
        {renderNav()}
      </aside>

      {mobileOpen ? (
        <div
          className="fixed inset-0 z-40 flex lg:hidden"
          role="dialog"
          aria-modal="true"
          aria-label="Mobile Navigation"
        >
          <div
            className="fixed inset-0 bg-black/50"
            onClick={onCloseMobile}
          />
          <div className="relative z-50 w-64 border-r border-[var(--border-default)] bg-[var(--bg-surface)] shadow-xl">
            {renderNav(onCloseMobile)}
          </div>
        </div>
      ) : null}
    </>
  );
}
