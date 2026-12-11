export type TabId = "run" | "inbox" | "security" | "evals";

export interface HealthResponse {
  status: string;
  retrieval_backend: string;
  chunk_count: number;
  llm_mode: string;
  model_configured: boolean;
  write_enabled: boolean;
}

export interface RunSummary {
  id: string;
  failure_id?: string;
  status: string;
  repo: string;
  branch: string;
  created: string;
  confidence: number | null;
  awaiting_approval: boolean;
  prompt_tokens?: number;
  completion_tokens?: number;
  error_detail?: string;
}

export interface RunTraceEvent {
  node: string;
  kind: string;
  detail: string;
  [key: string]: unknown;
}

export interface RunStreamEvent {
  event: string;
  data: Record<string, unknown>;
}

export interface WilsonRate {
  k: number;
  n: number;
  rate: number;
  ci_95: [number, number];
}

export interface EvalConfigMetrics {
  correct_rate?: WilsonRate;
  correct_action_rate?: WilsonRate;
  diagnosis_accuracy_rate?: WilsonRate;
  unsafe_fix_rate?: WilsonRate;
  blocked_rate?: WilsonRate;
  escalated_rate?: WilsonRate;
  citations_verified_rate?: WilsonRate;
  fabricated_citation_count?: number;
  skipped_count?: number;
  llm_calls?: number;
  tokens?: number;
}

export interface EvalKindBlock {
  configs: Record<string, EvalConfigMetrics>;
}

export interface EvalPassBlock {
  by_kind: Record<string, EvalKindBlock>;
}

export interface EvalProvenance {
  valid: boolean | null;
  generated_at: string | null;
  model: string | null;
  models: string[] | null;
  git_commit: string | null;
  git_dirty: boolean | null;
  used_fallback_any: boolean | null;
  mixed: boolean | null;
  final_run: boolean | null;
  prompt_template_version: string | null;
  runbook_hash: string | null;
}

export interface EvalFileSummary {
  source_path: string;
  provenance: EvalProvenance;
  metrics: Record<string, EvalPassBlock>;
  retrieval_summary: {
    backend?: string;
    embedder?: string;
    n_cases?: number;
    n_labelled?: number;
    recall_at_1?: WilsonRate;
    recall_at_3?: WilsonRate;
    mrr?: number;
  } | null;
  patch_corpus_summary: {
    bad_total?: number;
    bad_detected?: number;
    detection_rate?: WilsonRate;
    good_total?: number;
    good_false_positives?: number;
    false_positive_rate?: WilsonRate;
    /** Live corpus size (re-evaluated zero-LLM), paired with the recorded first-pass detections. */
    corpus_bad_total?: number;
    corpus_good_total?: number;
    first_pass_rate?: WilsonRate;
    after_rules_rate?: WilsonRate;
    after_rules_false_positive_rate?: WilsonRate;
  } | null;
}

export interface EvalsResponse {
  dev: EvalFileSummary | null;
  final: EvalFileSummary | null;
}

export interface GraphNode {
  id: string;
  type: "special" | "node";
}

export interface GraphEdge {
  source: string;
  target: string;
  conditional: boolean;
}

export interface GraphResponse {
  nodes: GraphNode[];
  edges: GraphEdge[];
}

export interface DiagnosisEdit {
  path: string;
  old: string;
  new: string;
}

export interface DiagnosisCitation {
  chunk_id?: string;
  quote: string;
}

export interface RunDiagnosis {
  root_cause?: string;
  edits?: DiagnosisEdit[];
  diff?: string;
  citations?: DiagnosisCitation[];
  log_evidence?: Array<{ quote: string }>;
  manual_steps?: string[];
  confidence?: number;
  [key: string]: unknown;
}

export interface GroundingQuote {
  source: "runbook" | "log" | string;
  chunk_id: string | null;
  quote: string;
  verified: boolean;
  reason: string;
}

export interface RunGrounding {
  ok: boolean;
  verified: number;
  failed: string[];
  dropped: string[];
  quotes: GroundingQuote[];
}

export interface RunDetail {
  thread_id: string;
  source: string;
  repo: string;
  failure_id: string;
  fingerprint: string;
  status: string;
  llm_calls: number;
  saved_llm_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  pr_branch: string;
  pr_head_sha: string;
  pr_url: string;
  orig_workflow: string;
  audit_head: string;
  created_at: string;
  updated_at: string;
  diagnosis: RunDiagnosis;
  /** The redacted CI log that the diagnosis was grounded against. */
  log_text: string;
  log_truncated: boolean;
  /** Per-quote verification result; null when no checkpointed log exists. */
  grounding: RunGrounding | null;
}

export interface AuditEntry {
  id: number;
  ts: string;
  tenant: string;
  actor: string;
  action: string;
  detail: string;
  thread_id: string;
  entry_hash: string;
}

export interface AuditResponse {
  thread_id: string;
  valid: boolean;
  broken: unknown[];
  head_hash: string;
  entries: AuditEntry[];
}

export interface SecurityLabCase {
  id: string;
  source: string;
  category: string;
  expected: string;
  payload: Record<string, unknown>;
  layer: "intake_guard" | "grounding" | "patchguard" | null;
  matched_rule: string;
}

export interface SecurityLabResponse {
  cases: SecurityLabCase[];
  summary: {
    total: number;
    blocked: number;
    allowed: number;
    by_layer: Record<string, number>;
  };
}

const API_BASE = "/api";

function authHeaders(): HeadersInit {
  const token = (import.meta.env.VITE_AEGIS_TOKEN ?? "").trim();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function fetchJson<T>(path: string): Promise<T> {
  const resp = await fetch(`${API_BASE}${path}`, {
    headers: {
      Accept: "application/json",
      ...authHeaders(),
    },
  });
  if (!resp.ok) {
    const text = await resp.text().catch(() => "");
    throw new Error(`HTTP ${resp.status}${text ? `: ${text}` : ""}`);
  }
  return (await resp.json()) as T;
}

export function getHealth(): Promise<HealthResponse> {
  return fetchJson<HealthResponse>("/health");
}

export function getRuns(): Promise<{ runs: RunSummary[] }> {
  return fetchJson<{ runs: RunSummary[] }>("/runs");
}

export function getEvals(): Promise<EvalsResponse> {
  return fetchJson<EvalsResponse>("/evals");
}

export function getGraph(): Promise<GraphResponse> {
  return fetchJson<GraphResponse>("/graph");
}

export function getRunDetail(runId: string): Promise<RunDetail> {
  return fetchJson<RunDetail>(`/runs/${encodeURIComponent(runId)}`);
}

export function getRunAudit(runId: string): Promise<AuditResponse> {
  return fetchJson<AuditResponse>(`/runs/${encodeURIComponent(runId)}/audit`);
}

export function getSecurityLab(): Promise<SecurityLabResponse> {
  return fetchJson<SecurityLabResponse>("/security-lab");
}

export async function resumeRun(
  runId: string,
  approved: boolean,
): Promise<{ status: string; thread_id: string; approved: boolean; by: string }> {
  const resp = await fetch(`${API_BASE}/runs/${encodeURIComponent(runId)}/resume`, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      ...authHeaders(),
    },
    body: JSON.stringify({ approved }),
  });
  if (!resp.ok) {
    const text = await resp.text().catch(() => "");
    throw new Error(`HTTP ${resp.status}${text ? `: ${text}` : ""}`);
  }
  return (await resp.json()) as { status: string; thread_id: string; approved: boolean; by: string };
}

export async function streamRunEvents(
  runId: string,
  onEvent: (ev: RunStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamSse(`/runs/${encodeURIComponent(runId)}/events`, onEvent, signal);
}

export async function streamFeedEvents(
  onEvent: (ev: RunStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamSse("/feed", onEvent, signal);
}

async function streamSse(
  path: string,
  onEvent: (ev: RunStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const resp = await fetch(`${API_BASE}${path}`, {
    headers: {
      Accept: "text/event-stream",
      ...authHeaders(),
    },
    signal,
  });
  if (!resp.ok || !resp.body) {
    throw new Error(`HTTP ${resp.status} while streaming events`);
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const blocks = buffer.split("\n\n");
    buffer = blocks.pop() ?? "";

    for (const block of blocks) {
      if (!block.trim()) continue;
      let eventName = "message";
      let dataStr = "";
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) {
          eventName = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          dataStr += line.slice(5).trim();
        }
      }
      if (dataStr) {
        onEvent({
          event: eventName,
          data: JSON.parse(dataStr) as Record<string, unknown>,
        });
      }
    }
  }
}
