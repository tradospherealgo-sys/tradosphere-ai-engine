import { useEffect, useState, type FormEvent } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  BookOpen,
  Bot,
  CheckCircle2,
  Database,
  FilePlus2,
  RefreshCw,
  Search,
  ShieldCheck,
} from "lucide-react";
import { apiClient } from "@/api/client";
import {
  queryKeys,
  useAiProvidersQuery,
  useAiReportsQuery,
  useAiStatusQuery,
  useRagDocumentsQuery,
} from "@/api/hooks";
import type {
  AiIntelligenceReport,
  CitedKnowledgeSource,
  RagDocType,
  SupportedResolution,
} from "@/api/types";
import { PageContainer } from "@/components/layout/PageContainer";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Select } from "@/components/ui/select";
import {
  EmptyState,
  ErrorState,
  SkeletonTable,
} from "@/components/ui/state-panel";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatDisplayTimestamp, formatPriceAdaptive } from "@/lib/utils";
import { useWorkspace } from "@/lib/workspace";

const RESOLUTIONS: SupportedResolution[] = ["5m", "15m", "1h", "4h"];
const DOC_TYPES: Array<{ value: RagDocType; label: string }> = [
  { value: "trading_note", label: "Trading Note" },
  { value: "strategy_doc", label: "Strategy Doc" },
  { value: "research", label: "Curated Research" },
];

function verdictVariant(
  verdict: AiIntelligenceReport["deterministic_verdict"],
): "bullish" | "bearish" | "warning" | "neutral" {
  if (verdict === "LONG") return "bullish";
  if (verdict === "SHORT") return "bearish";
  if (verdict === "NO_TRADE") return "neutral";
  return "warning";
}

export function AiIntelligencePage() {
  const queryClient = useQueryClient();
  const { symbol, resolution, defaultInstruments } = useWorkspace();

  const [analysisSymbol, setAnalysisSymbol] = useState(symbol);
  const [analysisTf, setAnalysisTf] = useState<SupportedResolution>(resolution);
  const [question, setQuestion] = useState("");
  const [includeAi, setIncludeAi] = useState(true);
  const [activeReport, setActiveReport] = useState<AiIntelligenceReport | null>(null);

  // RAG document ingestion form state
  const [docSourceKey, setDocSourceKey] = useState("");
  const [docTitle, setDocTitle] = useState("");
  const [docType, setDocType] = useState<RagDocType>("trading_note");
  const [docContent, setDocContent] = useState("");
  const [ingestFeedback, setIngestFeedback] = useState<string | null>(null);

  // RAG search state
  const [ragQuery, setRagQuery] = useState("");
  const [ragResults, setRagResults] = useState<CitedKnowledgeSource[] | null>(null);

  useEffect(() => {
    setAnalysisSymbol(symbol);
  }, [symbol]);

  useEffect(() => {
    setAnalysisTf(resolution);
  }, [resolution]);

  const statusQuery = useAiStatusQuery();
  const providersQuery = useAiProvidersQuery();
  const reportsQuery = useAiReportsQuery(analysisSymbol, 10, 0);
  const docsQuery = useRagDocumentsQuery(50, 0);
  const [modelInput, setModelInput] = useState("");

  const activeProviderMeta = providersQuery.data?.providers?.find(
    (p) => p.provider_id === providersQuery.data?.active_provider,
  );
  useEffect(() => {
    if (activeProviderMeta?.model) {
      setModelInput(activeProviderMeta.model);
    }
  }, [activeProviderMeta?.provider_id, activeProviderMeta?.model]);

  const selectProviderMutation = useMutation({
    mutationFn: (payload: { provider_id: string; model?: string }) =>
      apiClient.selectAiProvider(payload),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.aiStatus });
      void queryClient.invalidateQueries({ queryKey: queryKeys.aiProviders });
    },
  });

  const uploadFileMutation = useMutation({
    mutationFn: async (file: File) => {
      const text = await file.text();
      const baseKey = docSourceKey.trim() || `uploads/${file.name}`;
      const title = docTitle.trim() || file.name;
      return apiClient.uploadRagDocument({
        filename: file.name,
        source_key: baseKey,
        title,
        doc_type: docType,
        content: text,
      });
    },
    onSuccess: (res) => {
      setIngestFeedback(
        res.status === "duplicate_skipped"
          ? `File unchanged; already indexed at version v${res.version}.`
          : `Uploaded & indexed "${res.title}" as version v${res.version} (${res.chunk_count} chunk(s)).`,
      );
      void queryClient.invalidateQueries({ queryKey: ["rag", "documents"] });
    },
  });

  const displayedReport = activeReport ?? reportsQuery.data?.items[0] ?? null;

  const analyzeMutation = useMutation({
    mutationFn: () =>
      apiClient.analyzeWithAi({
        symbol: analysisSymbol.trim(),
        trigger_timeframe: analysisTf,
        question: question.trim() ? question.trim() : undefined,
        include_ai: includeAi,
      }),
    onSuccess: (report) => {
      setActiveReport(report);
      void queryClient.invalidateQueries({ queryKey: ["ai", "reports"] });
    },
  });

  const resetAnalyze = analyzeMutation.reset;
  useEffect(() => {
    setActiveReport(null);
    resetAnalyze();
  }, [analysisSymbol, analysisTf, resetAnalyze]);

  const ingestMutation = useMutation({
    mutationFn: () =>
      apiClient.ingestRagDocument({
        source_key: docSourceKey.trim(),
        title: docTitle.trim(),
        doc_type: docType,
        content: docContent.trim(),
      }),
    onSuccess: (res) => {
      setIngestFeedback(
        res.status === "duplicate_skipped"
          ? `Content unchanged; already indexed at version v${res.version}.`
          : `Indexed "${res.title}" as version v${res.version} (${res.chunk_count} chunk(s)).`,
      );
      setDocContent("");
      void queryClient.invalidateQueries({ queryKey: ["rag", "documents"] });
    },
  });

  const retrieveMutation = useMutation({
    mutationFn: () => apiClient.retrieveRagChunks({ query: ragQuery.trim(), top_k: 5 }),
    onSuccess: (res) => {
      setRagResults(res.sources);
    },
  });

  function handleAnalyzeSubmit(e: FormEvent) {
    e.preventDefault();
    if (!analysisSymbol.trim()) return;
    analyzeMutation.mutate();
  }

  function handleIngestSubmit(e: FormEvent) {
    e.preventDefault();
    setIngestFeedback(null);
    if (!docSourceKey.trim() || !docTitle.trim() || !docContent.trim()) return;
    ingestMutation.mutate();
  }

  function handleRetrieveSubmit(e: FormEvent) {
    e.preventDefault();
    if (!ragQuery.trim()) return;
    retrieveMutation.mutate();
  }

  const aiStatus = statusQuery.data;

  return (
    <PageContainer
      title="AI Intelligence & Personal Knowledge"
      description="Grounded market research separating verified market facts, immutable deterministic strategy math, personal notes, and optional LLM commentary."
      actions={
        <div className="flex flex-wrap items-center gap-2">
          {providersQuery.isError ? (
            <Badge variant="bearish">Providers Offline</Badge>
          ) : providersQuery.data?.providers && providersQuery.data.providers.length > 0 ? (
            <Select
              aria-label="Active AI Provider"
              disabled={selectProviderMutation.isPending}
              value={providersQuery.data.active_provider}
              onChange={(e) => selectProviderMutation.mutate({ provider_id: e.target.value })}
              className="h-8 w-auto min-w-[170px] text-xs"
            >
              <option value="disabled">Deterministic-Only (No LLM)</option>
              {providersQuery.data.providers.map((p) => (
                <option key={p.provider_id} value={p.provider_id}>
                  {p.display_name} ({p.configured ? p.model : "No Key"})
                </option>
              ))}
            </Select>
          ) : null}
          {activeProviderMeta && providersQuery.data?.active_provider !== "disabled" ? (
            <div className="flex items-center gap-1">
              <input
                type="text"
                aria-label="Active AI Model"
                value={modelInput}
                onChange={(e) => setModelInput(e.target.value)}
                className="h-8 w-40 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2 font-mono text-xs text-[var(--text-primary)]"
                placeholder="Model ID"
              />
              <Button
                size="sm"
                variant="outline"
                disabled={
                  selectProviderMutation.isPending ||
                  !modelInput.trim() ||
                  modelInput.trim() === activeProviderMeta.model
                }
                onClick={() =>
                  selectProviderMutation.mutate({
                    provider_id: activeProviderMeta.provider_id,
                    model: modelInput.trim(),
                  })
                }
              >
                Set Model
              </Button>
            </div>
          ) : null}
          {aiStatus ? (
            <Badge
              variant={
                aiStatus.ai_enabled && aiStatus.api_key_configured
                  ? "bullish"
                  : "warning"
              }
            >
              <Bot className="h-3.5 w-3.5" />
              {aiStatus.ai_enabled && aiStatus.api_key_configured
                ? `${aiStatus.ai_provider} (${aiStatus.ai_model})`
                : "Deterministic-Only Mode (LLM Disabled)"}
            </Badge>
          ) : null}
          <Badge variant="info">
            <ShieldCheck className="h-3.5 w-3.5" />
            Manual Support Only
          </Badge>
        </div>
      }
    >
      {/* Safety Rule Banner */}
      <Card>
        <CardContent className="flex flex-wrap items-center justify-between gap-3 py-3 text-xs">
          <div className="flex items-center gap-2 text-[var(--text-secondary)]">
            <ShieldCheck className="h-4 w-4 shrink-0 text-[var(--status-info)]" />
            <span>
              AI explanations strictly reference verified candles, deterministic strategy rules,
              and your indexed notes. Deterministic data-quality rejections and{" "}
              <strong className="text-[var(--text-primary)]">NO_TRADE</strong> verdicts cannot be
              overridden by any LLM.
            </span>
          </div>
          {aiStatus && !aiStatus.api_key_configured ? (
            <span className="text-[11px] text-[var(--text-muted)]">
              Set <code className="font-mono">AI_ENABLED=true</code> and{" "}
              <code className="font-mono">AI_API_KEY</code> in <code className="font-mono">.env</code> to
              enable LLM narration.
            </span>
          ) : null}
        </CardContent>
      </Card>

      {/* Run Grounded Research + Latest Output */}
      <div className="grid gap-4 lg:grid-cols-12">
        <Card className="lg:col-span-4">
          <CardHeader>
            <CardTitle>Run Grounded Analysis</CardTitle>
            <CardDescription>
              Evaluates verified buffered candles, daily pivots, deterministic rules, and matching notes.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form onSubmit={handleAnalyzeSubmit} className="space-y-3">
              <div>
                <label
                  htmlFor="ai-symbol"
                  className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                >
                  Instrument
                </label>
                <Select
                  id="ai-symbol"
                  value={analysisSymbol}
                  onChange={(e) => setAnalysisSymbol(e.target.value)}
                >
                  {defaultInstruments.map((sym) => (
                    <option key={sym} value={sym}>
                      {sym}
                    </option>
                  ))}
                  {!defaultInstruments.includes(analysisSymbol) ? (
                    <option value={analysisSymbol}>{analysisSymbol}</option>
                  ) : null}
                </Select>
              </div>

              <div>
                <label
                  htmlFor="ai-tf"
                  className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                >
                  Trigger Timeframe
                </label>
                <Select
                  id="ai-tf"
                  value={analysisTf}
                  onChange={(e) => setAnalysisTf(e.target.value as SupportedResolution)}
                >
                  {RESOLUTIONS.map((tf) => (
                    <option key={tf} value={tf}>
                      {tf}
                    </option>
                  ))}
                </Select>
              </div>

              <div>
                <label
                  htmlFor="ai-question"
                  className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                >
                  Research Focus (Optional)
                </label>
                <textarea
                  id="ai-question"
                  rows={3}
                  value={question}
                  onChange={(e) => setQuestion(e.target.value)}
                  placeholder="e.g., Explain why EMA 9 alignment or daily pivot confluence is rejecting or qualifying this setup."
                  className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-3 py-2 text-xs text-[var(--text-primary)] placeholder:text-[var(--text-muted)]"
                />
              </div>

              <label className="flex items-center gap-2 text-xs text-[var(--text-secondary)]">
                <input
                  type="checkbox"
                  checked={includeAi}
                  onChange={(e) => setIncludeAi(e.target.checked)}
                  className="rounded border-[var(--border-default)]"
                />
                Request LLM narration (if configured)
              </label>

              <Button
                type="submit"
                disabled={analyzeMutation.isPending}
                className="w-full"
              >
                <RefreshCw
                  className={`mr-1.5 h-3.5 w-3.5 ${
                    analyzeMutation.isPending ? "animate-spin" : ""
                  }`}
                />
                {analyzeMutation.isPending ? "Analyzing..." : "Analyze Setup"}
              </Button>
            </form>

            {selectProviderMutation.isError ? (
              <div className="mt-3">
                <ErrorState
                  error={selectProviderMutation.error}
                  title="Provider Switch Failed"
                />
              </div>
            ) : null}

            {analyzeMutation.isError ? (
              <div className="mt-3">
                <ErrorState
                  error={analyzeMutation.error}
                  title="Analysis Request Failed"
                  onRetry={() => analyzeMutation.mutate()}
                />
              </div>
            ) : null}

            {/* Recent Reports selector */}
            <div className="mt-5 border-t border-[var(--border-subtle)] pt-4">
              <p className="mb-2 text-xs font-semibold text-[var(--text-primary)]">
                Recent Reports ({reportsQuery.data?.total ?? 0})
              </p>
              {reportsQuery.isLoading ? (
                <SkeletonTable rows={2} />
              ) : reportsQuery.isError ? (
                <ErrorState
                  error={reportsQuery.error}
                  onRetry={() => void reportsQuery.refetch()}
                />
              ) : !reportsQuery.data?.items.length ? (
                <p className="text-xs text-[var(--text-muted)]">
                  No reports generated yet for {analysisSymbol}.
                </p>
              ) : (
                <div className="space-y-1.5">
                  {reportsQuery.data.items.slice(0, 5).map((rpt, idx) => (
                    <button
                      key={rpt.report_id ?? `${rpt.generated_at}-${idx}`}
                      type="button"
                      onClick={() => setActiveReport(rpt)}
                      className="flex w-full items-center justify-between rounded-[var(--radius-sm)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 text-left text-xs hover:bg-[var(--bg-hover)]"
                    >
                      <span className="font-medium text-[var(--text-primary)]">
                        {rpt.symbol} · {rpt.trigger_timeframe}
                      </span>
                      <Badge variant={verdictVariant(rpt.deterministic_verdict)}>
                        {rpt.deterministic_verdict}
                      </Badge>
                    </button>
                  ))}
                </div>
              )}
            </div>
          </CardContent>
        </Card>

        {/* Grounded Report Display */}
        <Card className="lg:col-span-8">
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <CardTitle>Intelligence Report</CardTitle>
                <CardDescription>
                  Strict separation between raw market observations, deterministic math, retrieved notes, and AI commentary.
                </CardDescription>
              </div>
              {displayedReport ? (
                <div className="flex flex-wrap items-center gap-1.5">
                  <Badge variant={verdictVariant(displayedReport.deterministic_verdict)}>
                    Verdict: {displayedReport.deterministic_verdict}
                  </Badge>
                  <Badge variant={displayedReport.is_reliable ? "bullish" : "warning"}>
                    {displayedReport.is_reliable ? (
                      <CheckCircle2 className="h-3 w-3" />
                    ) : (
                      <AlertTriangle className="h-3 w-3" />
                    )}
                    {displayedReport.is_reliable ? "Data Reliable" : "Data Incomplete / Degraded"}
                  </Badge>
                  <Badge variant="neutral">{displayedReport.analysis_mode}</Badge>
                </div>
              ) : null}
            </div>
          </CardHeader>
          <CardContent>
            {reportsQuery.isError && !displayedReport ? (
              <ErrorState
                error={reportsQuery.error}
                title="AI Reports Unavailable"
                onRetry={() => void reportsQuery.refetch()}
              />
            ) : reportsQuery.isLoading && !displayedReport ? (
              <SkeletonTable rows={3} />
            ) : !displayedReport ? (
              <EmptyState
                title="No Intelligence Report Selected"
                description="Run a grounded analysis on an active instrument to inspect verified candles, deterministic strategy math, cited personal notes, and optional AI commentary."
                badgeLabel="Deterministic-first pipeline"
              />
            ) : (
              <div className="space-y-4">
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--text-muted)]">
                  <span>
                    {displayedReport.symbol} ({displayedReport.trigger_timeframe}) · Generated{" "}
                    {formatDisplayTimestamp(displayedReport.generated_at, "utc")}
                  </span>
                  {displayedReport.token_usage ? (
                    <span className="tabular-nums">
                      Tokens: {displayedReport.token_usage.total_tokens ?? 0} total
                    </span>
                  ) : null}
                </div>

                {displayedReport.reliability_warnings.length > 0 ? (
                  <div
                    role="status"
                    className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--status-warning-soft)] p-3 text-xs"
                  >
                    <p className="font-semibold text-[var(--status-warning)]">
                      Data Quality & Reliability Warnings
                    </p>
                    <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[var(--text-primary)]">
                      {displayedReport.reliability_warnings.map((w, i) => (
                        <li key={i}>{w}</li>
                      ))}
                    </ul>
                  </div>
                ) : null}

                {displayedReport.ai_provider_error ? (
                  <div className="rounded-[var(--radius-md)] border border-[var(--market-bearish-border)] bg-[var(--market-bearish-soft)] p-3 text-xs text-[var(--text-primary)]">
                    <span className="font-semibold text-[var(--market-bearish)]">
                      LLM Provider Fallback:{" "}
                    </span>
                    {displayedReport.ai_provider_error}
                  </div>
                ) : null}

                {/* Section 1: Verified Facts & Section 2: Deterministic Math */}
                <div className="grid gap-3 md:grid-cols-2">
                  <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-3">
                    <p className="mb-2 text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                      1. Verified Market Facts
                    </p>
                    {displayedReport.facts.length === 0 ? (
                      <p className="text-xs text-[var(--text-muted)]">No verified market facts available.</p>
                    ) : (
                      <ul className="space-y-2 text-xs">
                        {displayedReport.facts.map((fact, idx) => (
                          <li key={idx} className="border-b border-[var(--border-subtle)] pb-1.5 last:border-b-0">
                            <p className="font-medium text-[var(--text-primary)]">{fact.label}</p>
                            <p className="text-[var(--text-secondary)]">{fact.value}</p>
                            <p className="text-[11px] text-[var(--text-muted)]">
                              Source: {fact.source}
                            </p>
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>

                  <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-3">
                    <p className="mb-2 text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                      2. Deterministic Strategy Math (Immutable)
                    </p>
                    {displayedReport.calculations ? (
                      <dl className="space-y-1.5 text-xs">
                        <div className="flex justify-between gap-2">
                          <dt className="text-[var(--text-secondary)]">Verdict</dt>
                          <dd className="font-semibold text-[var(--text-primary)]">
                            {displayedReport.calculations.direction}
                          </dd>
                        </div>
                        <div className="flex justify-between gap-2">
                          <dt className="text-[var(--text-secondary)]">EMA 9 Alignment</dt>
                          <dd className="font-medium text-[var(--text-primary)]">
                            {displayedReport.calculations.ema_alignment ?? "Unavailable"}
                          </dd>
                        </div>
                        <div className="flex justify-between gap-2">
                          <dt className="text-[var(--text-secondary)]">Entry Zone</dt>
                          <dd className="tabular-nums text-[var(--text-primary)]">
                            {displayedReport.calculations.entry_zone_low != null &&
                            displayedReport.calculations.entry_zone_high != null
                              ? `${formatPriceAdaptive(displayedReport.calculations.entry_zone_low)} - ${formatPriceAdaptive(displayedReport.calculations.entry_zone_high)}`
                              : "N/A"}
                          </dd>
                        </div>
                        <div className="flex justify-between gap-2">
                          <dt className="text-[var(--text-secondary)]">Stop Loss</dt>
                          <dd className="tabular-nums text-[var(--text-primary)]">
                            {displayedReport.calculations.stop_loss != null
                              ? formatPriceAdaptive(displayedReport.calculations.stop_loss)
                              : "N/A"}
                          </dd>
                        </div>
                        <div className="flex justify-between gap-2">
                          <dt className="text-[var(--text-secondary)]">Planned R:R</dt>
                          <dd className="tabular-nums text-[var(--text-primary)]">
                            {displayedReport.calculations.planned_risk_reward != null
                              ? `${displayedReport.calculations.planned_risk_reward.toFixed(2)}R`
                              : "N/A"}
                          </dd>
                        </div>
                        <div className="flex justify-between gap-2">
                          <dt className="text-[var(--text-secondary)]">Scope</dt>
                          <dd className="text-[var(--text-primary)]">
                            {displayedReport.calculations.is_underlying_only
                              ? "Underlying Analysis Only"
                              : "Contract Analysis"}
                          </dd>
                        </div>
                        {displayedReport.calculations.rejection_reasons.length > 0 ? (
                          <div className="pt-1">
                            <dt className="text-[var(--text-secondary)]">Rejection Reasons</dt>
                            <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[var(--market-bearish)]">
                              {displayedReport.calculations.rejection_reasons.map((r, i) => (
                                <li key={i}>{r}</li>
                              ))}
                            </ul>
                          </div>
                        ) : null}
                      </dl>
                    ) : (
                      <p className="text-xs text-[var(--text-muted)]">
                        Deterministic calculation summary unavailable.
                      </p>
                    )}
                  </div>
                </div>

                {/* Section 3: Cited Personal Knowledge Sources */}
                <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-3">
                  <p className="mb-2 text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                    3. Retrieved Personal Knowledge Sources ({displayedReport.retrieved_sources.length})
                  </p>
                  {displayedReport.retrieved_sources.length === 0 ? (
                    <p className="text-xs text-[var(--text-muted)]">
                      No matching personal notes found in the local knowledge base.
                    </p>
                  ) : (
                    <div className="space-y-2">
                      {displayedReport.retrieved_sources.map((src) => (
                        <div
                          key={`${src.document_id}-${src.chunk_index}`}
                          className="rounded-[var(--radius-sm)] border border-[var(--border-default)] bg-[var(--bg-surface)] p-2.5 text-xs"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <span className="font-semibold text-[var(--text-primary)]">
                              {src.title} (v{src.version})
                            </span>
                            <span className="text-[11px] text-[var(--text-muted)]">
                              {src.doc_type} · score {src.score.toFixed(2)}
                            </span>
                          </div>
                          <p className="mt-1 whitespace-pre-wrap text-[var(--text-secondary)]">
                            {src.excerpt}
                          </p>
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                {/* Section 4: AI Commentary */}
                <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-3">
                  <div className="mb-2 flex items-center justify-between gap-2">
                    <p className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                      4. AI Commentary & Interpretation (Non-Authoritative)
                    </p>
                    {displayedReport.provider ? (
                      <span className="text-[11px] text-[var(--text-muted)]">
                        {displayedReport.provider} / {displayedReport.model}
                      </span>
                    ) : null}
                  </div>
                  {displayedReport.ai_commentary ? (
                    <div className="space-y-2.5 text-xs">
                      <p className="font-medium text-[var(--text-primary)]">
                        {displayedReport.ai_commentary.summary}
                      </p>
                      <div className="grid gap-2 md:grid-cols-2">
                        <div>
                          <p className="font-semibold text-[var(--market-bullish)]">Bull Case</p>
                          <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[var(--text-secondary)]">
                            {displayedReport.ai_commentary.bull_case_notes.map((n, i) => (
                              <li key={i}>{n}</li>
                            ))}
                          </ul>
                        </div>
                        <div>
                          <p className="font-semibold text-[var(--market-bearish)]">Bear Case</p>
                          <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[var(--text-secondary)]">
                            {displayedReport.ai_commentary.bear_case_notes.map((n, i) => (
                              <li key={i}>{n}</li>
                            ))}
                          </ul>
                        </div>
                      </div>
                      {displayedReport.ai_commentary.risk_considerations.length > 0 ? (
                        <div>
                          <p className="font-semibold text-[var(--text-primary)]">
                            Risk Considerations
                          </p>
                          <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[var(--text-secondary)]">
                            {displayedReport.ai_commentary.risk_considerations.map((r, i) => (
                              <li key={i}>{r}</li>
                            ))}
                          </ul>
                        </div>
                      ) : null}
                      <p className="rounded-[var(--radius-sm)] border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-2 text-[11px] text-[var(--text-muted)]">
                        Uncertainty: {displayedReport.ai_commentary.uncertainty_statement}
                      </p>
                    </div>
                  ) : (
                    <p className="text-xs text-[var(--text-secondary)]">
                      No LLM narration attached for this run ({displayedReport.analysis_mode}). Verified
                      facts, deterministic math, and retrieved notes above remain complete and actionable.
                    </p>
                  )}
                </div>
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Personal RAG Knowledge Base Management */}
      <div className="grid gap-4 lg:grid-cols-12">
        <Card className="lg:col-span-5">
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <FilePlus2 className="h-4 w-4 text-[var(--text-muted)]" />
              Index Personal Trading Note
            </CardTitle>
            <CardDescription>
              Curated notes, playbooks, and research only (versions tracked via SHA-256; web scraping rejected).
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form onSubmit={handleIngestSubmit} className="space-y-3">
              <div className="grid gap-2 sm:grid-cols-2">
                <div>
                  <label
                    htmlFor="rag-source-key"
                    className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                  >
                    Source Key
                  </label>
                  <input
                    id="rag-source-key"
                    type="text"
                    required
                    value={docSourceKey}
                    onChange={(e) => setDocSourceKey(e.target.value)}
                    placeholder="notes/btc-sweep-playbook"
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 text-xs text-[var(--text-primary)]"
                  />
                </div>
                <div>
                  <label
                    htmlFor="rag-doc-type"
                    className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                  >
                    Category
                  </label>
                  <Select
                    id="rag-doc-type"
                    value={docType}
                    onChange={(e) => setDocType(e.target.value as RagDocType)}
                  >
                    {DOC_TYPES.map((dt) => (
                      <option key={dt.value} value={dt.value}>
                        {dt.label}
                      </option>
                    ))}
                  </Select>
                </div>
              </div>

              <div>
                <label
                  htmlFor="rag-title"
                  className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                >
                  Title
                </label>
                <input
                  id="rag-title"
                  type="text"
                  required
                  value={docTitle}
                  onChange={(e) => setDocTitle(e.target.value)}
                  placeholder="Liquidity Sweep + Daily Pivot Playbook"
                  className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 text-xs text-[var(--text-primary)]"
                />
              </div>

              <div>
                <label
                  htmlFor="rag-content"
                  className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                >
                  Content
                </label>
                <textarea
                  id="rag-content"
                  rows={4}
                  required
                  value={docContent}
                  onChange={(e) => setDocContent(e.target.value)}
                  placeholder="Write verified strategy rules, personal execution checklist, or Delta options sizing rules..."
                  className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 text-xs text-[var(--text-primary)]"
                />
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2">
                <Button type="submit" disabled={ingestMutation.isPending}>
                  {ingestMutation.isPending ? "Indexing..." : "Save & Version Document"}
                </Button>
                <label
                  className={`inline-flex items-center gap-1.5 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--text-secondary)] ${
                    uploadFileMutation.isPending
                      ? "cursor-not-allowed opacity-60"
                      : "cursor-pointer hover:bg-[var(--bg-hover)]"
                  }`}
                >
                  {uploadFileMutation.isPending
                    ? "Uploading..."
                    : "Upload .txt/.md/.json/.csv"}
                  <input
                    type="file"
                    accept=".txt,.md,.markdown,.json,.csv"
                    disabled={uploadFileMutation.isPending}
                    className="sr-only"
                    onChange={(e) => {
                      const file = e.target.files?.[0];
                      if (file) {
                        setIngestFeedback(null);
                        uploadFileMutation.mutate(file);
                        e.target.value = "";
                      }
                    }}
                  />
                </label>
              </div>
            </form>

            {ingestFeedback ? (
              <p className="mt-2.5 text-xs text-[var(--market-bullish)]">{ingestFeedback}</p>
            ) : null}
            {ingestMutation.isError ? (
              <div className="mt-2.5">
                <ErrorState error={ingestMutation.error} title="Document Rejected" />
              </div>
            ) : null}
            {uploadFileMutation.isError ? (
              <div className="mt-2.5">
                <ErrorState error={uploadFileMutation.error} title="File Upload Rejected" />
              </div>
            ) : null}
          </CardContent>
        </Card>

        <Card className="lg:col-span-7">
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <BookOpen className="h-4 w-4 text-[var(--text-muted)]" />
              Personal Knowledge Base ({docsQuery.data?.total ?? 0})
            </CardTitle>
            <CardDescription>
              Search your versioned trading notes or review indexed documents.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <form onSubmit={handleRetrieveSubmit} className="flex gap-2">
              <input
                type="text"
                value={ragQuery}
                onChange={(e) => setRagQuery(e.target.value)}
                placeholder="Query personal notes (e.g., theta decay limit or BTC sweep invalidation)..."
                className="flex-1 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-3 py-1.5 text-xs text-[var(--text-primary)]"
              />
              <Button type="submit" variant="outline" size="sm" disabled={retrieveMutation.isPending}>
                <Search className="mr-1 h-3.5 w-3.5" />
                {retrieveMutation.isPending ? "Searching..." : "Search"}
              </Button>
            </form>

            {retrieveMutation.isError ? (
              <ErrorState error={retrieveMutation.error} title="Knowledge Retrieval Failed" />
            ) : null}

            {ragResults !== null ? (
              <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-3">
                <p className="mb-2 text-xs font-semibold text-[var(--text-primary)]">
                  Query Results ({ragResults.length})
                </p>
                {ragResults.length === 0 ? (
                  <p className="text-xs text-[var(--text-muted)]">
                    No chunks matched this query.
                  </p>
                ) : (
                  <ul className="space-y-2 text-xs">
                    {ragResults.map((r) => (
                      <li key={`${r.document_id}-${r.chunk_index}`}>
                        <span className="font-semibold text-[var(--text-primary)]">
                          {r.title} v{r.version}
                        </span>{" "}
                        <span className="text-[11px] text-[var(--text-muted)]">
                          (score {r.score.toFixed(2)})
                        </span>
                        <p className="text-[var(--text-secondary)]">{r.excerpt}</p>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            ) : null}

            {docsQuery.isLoading ? (
              <SkeletonTable rows={3} />
            ) : docsQuery.isError ? (
              <ErrorState error={docsQuery.error} onRetry={() => void docsQuery.refetch()} />
            ) : !docsQuery.data?.items.length ? (
              <EmptyState
                title="Knowledge Base Is Empty"
                description="Add your personal trading playbooks or strategy notes on the left to make them searchable and citable during AI analysis."
                badgeLabel="No external web scraping"
              />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Title</TableHead>
                    <TableHead>Key</TableHead>
                    <TableHead>Type</TableHead>
                    <TableHead>Ver</TableHead>
                    <TableHead>Chunks</TableHead>
                    <TableHead>Indexed</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {docsQuery.data.items.map((doc) => (
                    <TableRow key={doc.id}>
                      <TableCell className="font-medium">{doc.title}</TableCell>
                      <TableCell className="font-mono text-[11px] text-[var(--text-muted)]">
                        {doc.source_key}
                      </TableCell>
                      <TableCell>
                        <Badge variant="neutral">{doc.doc_type}</Badge>
                      </TableCell>
                      <TableCell>v{doc.version}</TableCell>
                      <TableCell>{doc.chunk_count}</TableCell>
                      <TableCell className="text-[var(--text-muted)]">
                        <span className="inline-flex items-center gap-1">
                          <Database className="h-3 w-3" />
                          {formatDisplayTimestamp(doc.created_at, "utc")}
                        </span>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </CardContent>
        </Card>
      </div>
    </PageContainer>
  );
}

export default AiIntelligencePage;
