import {
  Bell,
  BookOpenCheck,
  BrainCircuit,
  CandlestickChart,
  History,
  Layers,
  LayoutDashboard,
  LineChart,
  Settings,
  type LucideIcon,
} from "lucide-react";

export interface NavItem {
  id: string;
  label: string;
  path: string;
  icon: LucideIcon;
  section: "workspace" | "analytics" | "system";
}

export const NAV_ITEMS: readonly NavItem[] = [
  {
    id: "ai-intelligence",
    label: "AI Intelligence",
    path: "/",
    icon: BrainCircuit,
    section: "workspace",
  },
  {
    id: "overview",
    label: "Overview",
    path: "/overview",
    icon: LayoutDashboard,
    section: "workspace",
  },
  {
    id: "terminal",
    label: "Trading Terminal",
    path: "/terminal",
    icon: CandlestickChart,
    section: "workspace",
  },
  {
    id: "options",
    label: "Options Analytics",
    path: "/options",
    icon: Layers,
    section: "workspace",
  },
  {
    id: "backtesting",
    label: "Backtesting",
    path: "/backtesting",
    icon: History,
    section: "analytics",
  },
  {
    id: "journal",
    label: "Trade Journal",
    path: "/journal",
    icon: BookOpenCheck,
    section: "analytics",
  },
  {
    id: "performance",
    label: "Performance",
    path: "/performance",
    icon: LineChart,
    section: "analytics",
  },
  {
    id: "alerts",
    label: "Alerts",
    path: "/alerts",
    icon: Bell,
    section: "system",
  },
  {
    id: "settings",
    label: "Settings",
    path: "/settings",
    icon: Settings,
    section: "system",
  },
] as const;
