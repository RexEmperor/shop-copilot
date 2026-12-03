export interface CitationItem {
  doc_key?: string;
  title: string;
  heading_path?: string;
  source_path?: string;
  vector_score?: number | null;
}

export interface ConfirmationField {
  label: string;
  value: string;
}

export interface ConfirmationSummary {
  tool?: string;
  actionLabel?: string;
  title?: string;
  confirmLabel?: string;
  confirmCommand?: string;
  fields?: ConfirmationField[];
  orderNo?: string;
  aftersaleType?: string;
  typeCode?: number;
  reason?: string;
  productId?: number;
  productName?: string;
  quantity?: number;
  unitPriceYuan?: string;
  totalAmountYuan?: string;
  receiverName?: string;
  receiverPhone?: string;
  shippingAddress?: string;
}

export interface UserMemoryItem {
  key: string;
  label: string;
  value: string;
  confidence: number;
  source_session_id?: string;
  updated_at?: string;
}

export interface ChatMessageItem {
  id: string;
  role: "user" | "assistant";
  content: string;
  citations?: CitationItem[];
  memoryRecalledCount?: number;
  confirmation?: {
    confirm_id: string;
    summary: ConfirmationSummary;
    resolved?: "confirmed" | "cancelled";
  } | null;
  meta?: {
    route?: string;
    agents_used?: string[];
    elapsed_s?: number;
    total_tokens?: number;
    degraded?: boolean;
    blocked_by_guardrail?: string | null;
  };
}

export interface SessionSummary {
  session_id: string;
  title: string;
  message_count: number;
  created_at: string;
  last_active_at: string;
}

export interface NotificationItem {
  event_id: string;
  order_no: string;
  status_text: string;
  message: string;
  occurred_at: string;
}

export interface TraceEntry {
  id: string;
  icon: string;
  label: string;
  detail?: string;
  kind: "route" | "agent" | "tool" | "result" | "citation" | "confirm" | "final" | "error";
}

export interface MetricsSnapshot {
  uptime_s: number;
  requests_total: number;
  degraded_total: number;
  guardrail_blocked_total: number;
  confirmation_required_total: number;
  confirmation_executed_total: number;
  tokens_total: number;
  avg_latency_s: number;
  llm_circuit_breaker?: {
    state?: string;
    consecutive_failures?: number;
  };
}

export type StreamEvent =
  | { type: "memory_recalled"; count: number; items: Array<{ label: string; value: string }> }
  | { type: "route"; route: string; plan?: string[]; reason?: string }
  | { type: "agent_status"; agent: string; label?: string; status: string; failed?: boolean }
  | { type: "tool_status"; agent?: string; name: string; args?: Record<string, unknown> }
  | { type: "tool_result"; agent?: string; name: string; output: string }
  | { type: "citations"; agent?: string; citations: CitationItem[] }
  | { type: "confirmation_required"; agent?: string; confirm_id: string; summary: ConfirmationSummary }
  | { type: "delta"; content: string }
  | {
      type: "final";
      content: string;
      route: string;
      agents_used?: string[];
      citations?: CitationItem[];
      pending_confirmation?: { confirm_id: string; summary: ConfirmationSummary } | null;
      degraded?: boolean;
      blocked_by_guardrail?: string | null;
      usage?: { total_tokens?: number };
      elapsed_s?: number;
    }
  | { type: "error"; message: string };
