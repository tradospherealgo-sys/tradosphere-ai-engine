import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import type { SupportedResolution } from "@/api/types";

const DEFAULT_INSTRUMENTS = ["BTCUSD", "ETHUSD", "XRPUSD"] as const;

interface WorkspaceContextValue {
  symbol: string;
  setSymbol: (symbol: string) => void;
  resolution: SupportedResolution;
  setResolution: (resolution: SupportedResolution) => void;
  defaultInstruments: readonly string[];
}

const WorkspaceContext = createContext<WorkspaceContextValue | null>(null);

export function WorkspaceProvider({ children }: { children: ReactNode }) {
  const [symbol, setSymbolState] = useState<string>("BTCUSD");
  const [resolution, setResolutionState] = useState<SupportedResolution>("15m");

  const setSymbol = useCallback((next: string) => {
    const clean = next.trim().toUpperCase();
    if (clean) {
      setSymbolState(clean);
    }
  }, []);

  const setResolution = useCallback((next: SupportedResolution) => {
    setResolutionState(next);
  }, []);

  const value = useMemo(
    () => ({
      symbol,
      setSymbol,
      resolution,
      setResolution,
      defaultInstruments: DEFAULT_INSTRUMENTS,
    }),
    [symbol, setSymbol, resolution, setResolution],
  );

  return (
    <WorkspaceContext.Provider value={value}>
      {children}
    </WorkspaceContext.Provider>
  );
}

export function useWorkspace(): WorkspaceContextValue {
  const ctx = useContext(WorkspaceContext);
  if (!ctx) {
    throw new Error("useWorkspace must be used inside WorkspaceProvider");
  }
  return ctx;
}
