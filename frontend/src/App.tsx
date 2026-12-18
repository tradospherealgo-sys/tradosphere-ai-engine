import { Suspense, lazy, useState, type ReactNode } from "react";
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { BrowserRouter, Navigate, Route, Routes, useLocation } from "react-router-dom";

import { RouteErrorBoundary } from "@/components/layout/RouteErrorBoundary";
import { createAppQueryClient } from "@/api/queryClient";
import { AppShell } from "@/components/layout/AppShell";
import { LoadingState } from "@/components/ui/state-panel";
import { ThemeProvider } from "@/lib/theme";
import { WorkspaceProvider } from "@/lib/workspace";
import AiIntelligencePage from "@/pages/AiIntelligencePage";

const OverviewPage = lazy(() => import("@/pages/OverviewPage"));
const TradingTerminalPage = lazy(() => import("@/pages/TradingTerminalPage"));
const OptionsAnalyticsPage = lazy(() => import("@/pages/OptionsAnalyticsPage"));
const BacktestingPage = lazy(() => import("@/pages/BacktestingPage"));
const TradeJournalPage = lazy(() => import("@/pages/TradeJournalPage"));
const PerformancePage = lazy(() => import("@/pages/PerformancePage"));
const AlertsPage = lazy(() => import("@/pages/AlertsPage"));
const SettingsPage = lazy(() => import("@/pages/SettingsPage"));

function LazyPageFallback() {
  return (
    <div className="p-6">
      <LoadingState label="Loading workspace module..." />
    </div>
  );
}

function PageBoundary({ children }: { children: ReactNode }) {
  const { pathname } = useLocation();
  return (
    <RouteErrorBoundary key={pathname}>
      <Suspense fallback={<LazyPageFallback />}>{children}</Suspense>
    </RouteErrorBoundary>
  );
}

export function AppRoutes() {
  return (
    <Routes>
      <Route element={<AppShell />}>
        <Route
          path="/"
          element={
            <PageBoundary>
              <AiIntelligencePage />
            </PageBoundary>
          }
        />
        <Route
          path="/overview"
          element={
            <PageBoundary>
              <OverviewPage />
            </PageBoundary>
          }
        />
        <Route
          path="/terminal"
          element={
            <PageBoundary>
              <TradingTerminalPage />
            </PageBoundary>
          }
        />
        <Route path="/ai-intelligence" element={<Navigate to="/" replace />} />
        <Route
          path="/options"
          element={
            <PageBoundary>
              <OptionsAnalyticsPage />
            </PageBoundary>
          }
        />
        <Route
          path="/backtesting"
          element={
            <PageBoundary>
              <BacktestingPage />
            </PageBoundary>
          }
        />
        <Route
          path="/journal"
          element={
            <PageBoundary>
              <TradeJournalPage />
            </PageBoundary>
          }
        />
        <Route
          path="/performance"
          element={
            <PageBoundary>
              <PerformancePage />
            </PageBoundary>
          }
        />
        <Route
          path="/alerts"
          element={
            <PageBoundary>
              <AlertsPage />
            </PageBoundary>
          }
        />
        <Route
          path="/settings"
          element={
            <PageBoundary>
              <SettingsPage />
            </PageBoundary>
          }
        />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  );
}

export function AppProviders({
  queryClient,
  children,
}: {
  queryClient?: QueryClient;
  children: React.ReactNode;
}) {
  const [defaultClient] = useState(() => queryClient ?? createAppQueryClient());
  return (
    <ThemeProvider>
      <QueryClientProvider client={defaultClient}>
        <WorkspaceProvider>{children}</WorkspaceProvider>
      </QueryClientProvider>
    </ThemeProvider>
  );
}

export default function App() {
  return (
    <AppProviders>
      <BrowserRouter>
        <AppRoutes />
      </BrowserRouter>
    </AppProviders>
  );
}
