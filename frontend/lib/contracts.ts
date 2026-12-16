// Mirrors docs/CONTRACTS.md (TypeScript) plus the C5 read shapes returned by
// backend/app/api_c5.py. Decimals arrive as strings; render, never parse to float
// for money display.

export type Network = "paper" | "testnet" | "mainnet";
export type Side = "buy" | "sell";
export type OrderState =
  | "intent"
  | "checked"
  | "submitted"
  | "acknowledged"
  | "partially_filled"
  | "filled"
  | "cancelled"
  | "rejected"
  | "expired";

export type RunStatus =
  | "queued"
  | "running"
  | "completed"
  | "no_trade"
  | "budget_exceeded"
  | "failed";

export interface OrderIntent {
  intent_id: string;
  run_id: string;
  as_of: string;
  symbol: "BTC" | "ETH" | "SOL";
  side: Side;
  notional_usd: string;
  order_type: "market" | "limit";
  limit_price: string | null;
  leverage: string;
  stop_loss: string;
  take_profit: string | null;
  reduce_only: boolean;
  time_in_force: "Gtc" | "Ioc" | "Alo";
  thesis: string;
  invalidation: string;
}

export interface GateCheck {
  name: string;
  ok: boolean;
  observed: string;
  limit: string;
  reason: string | null;
}

export interface GateVerdict {
  verdict_id?: string;
  intent_id: string;
  run_id: string;
  network: Network;
  mode: "approval" | "auto";
  verdict: "pass" | "reject";
  checks: GateCheck[];
  reasons: string[];
  created_at: string;
  mark_price: string | null;
  data_ts: string | null;
}

export interface Run {
  id: string;
  as_of: string;
  symbol: string;
  network: Network;
  model_profile: string;
  status: RunStatus;
  chop_score: string | null;
  tokens_in: number;
  tokens_out: number;
  cost_usd: string;
  started_at: string;
  finished_at: string | null;
  error: string | null;
}

export interface AgentOutput {
  id: string;
  role: string;
  stage: string;
  model: string;
  content: Record<string, unknown>;
  tokens_in: number;
  tokens_out: number;
  cost_usd: string;
  created_at: string;
}

export interface Approval {
  intent_id: string;
  run_id: string;
  status: "pending" | "approved" | "rejected" | "edited";
  edited_notional: string | null;
  decided_by: string | null;
  decided_at: string | null;
  symbol?: string;
  network?: Network;
}

export interface ExecutionResult {
  status: "executed" | "refused" | "noop" | "deferred" | "error";
  order_id?: string | null;
  state?: string | null;
  reason?: string | null;
  filled_size?: string | null;
  avg_price?: string | null;
  latency_ms?: number | null;
  stop_order_id?: string | null;
}

export interface RunDetail {
  run: Run;
  agent_outputs: AgentOutput[];
  intent: OrderIntent | null;
  verdict: GateVerdict | null;
  approval: Approval | null;
  approvals: Approval[];
}

export interface KillSwitchState {
  network: Network;
  engaged: boolean;
  flatten: boolean;
  reason: string | null;
  engaged_at: string | null;
  engaged_by: string | null;
  updated_at: string | null;
}

export interface AppState {
  network: Network;
  model_profile: string;
  kill_switch: KillSwitchState;
  mainnet: { locked: boolean; unlocked_until: string | null };
  operator_surface: boolean;
  checked_at: string;
}

export interface Position {
  network: Network;
  symbol: string;
  size: string;
  entry_price: string | null;
  mark_price: string | null;
  liquidation_price: string | null;
  unrealized_pnl: string | null;
  funding_paid: string | null;
  updated_at: string;
}

export interface DeskOrder {
  id: string;
  symbol: string;
  side: Side;
  order_type: string;
  size: string;
  price: string | null;
  stop_price: string | null;
  reduce_only: boolean;
  state: OrderState;
  order_role: string;
  cloid: string;
  venue_oid: string | null;
  filled_size: string | null;
  avg_fill_price: string | null;
  created_at: string;
}

export interface Fill {
  order_id: string | null;
  symbol: string | null;
  venue_fill_id: string;
  price: string;
  size: string;
  fee_usd: string | null;
  ts: string;
}

export interface Desk {
  network: Network;
  equity: { value: string | null; source: string | null; note: string | null };
  positions: Position[];
  orders: DeskOrder[];
  fills: Fill[];
  updated_at: string;
  stale_seconds: number | null;
}

/** `GET /api/data-health` — one row per (venue, symbol, channel), refreshed on read. */
export interface DataHealthRow {
  venue: string;
  symbol: string;
  channel: string;
  last_ts: string | null;
  gap_seconds: number;
  stale: boolean;
  checked_at: string;
}

export interface LatencyBucket {
  label: string;
  count: number;
}

export interface History {
  network: Network;
  runs: Run[];
  decisions: {
    id: number;
    run_id: string;
    approved: boolean;
    action: string;
    final_notional: string | null;
    horizon_h: number;
    pnl_usd: string | null;
    fees_usd: string | null;
    funding_usd: string | null;
    scored_at: string | null;
  }[];
  orders: {
    id: string;
    run_id: string;
    symbol: string;
    side: Side;
    state: OrderState;
    size: string;
    price: string | null;
    order_role: string;
    latency_ms: number | null;
    created_at: string;
  }[];
  audit: {
    id: number;
    ts: string;
    actor: string;
    actor_type: string;
    action: string;
    network: string | null;
    run_id: string | null;
    order_id: string | null;
    payload: Record<string, unknown> | null;
  }[];
  cost: {
    runs: number;
    total_usd: string;
    avg_usd: string;
    per_run: {
      run_id: string;
      symbol: string;
      cost_usd: string;
      status: RunStatus;
      started_at: string;
    }[];
  };
  latency: {
    samples: number;
    p50_ms: number | null;
    p95_ms: number | null;
    buckets: LatencyBucket[];
    checked_at: string;
  };
}

// --- C6 chat copilot ---------------------------------------------------------

export interface ChatSource {
  kind:
    | "run"
    | "intent"
    | "verdict"
    | "decision"
    | "position"
    | "order"
    | "fill"
    | "market"
    | "news"
    | "config"
    | "audit"
    | "latency";
  id: string;
  ts: string | null;
  label: string;
}

/** Exactly what the confirm card shows. A typed "yes" is never a confirm. */
export interface ConfirmSummary {
  action: "start_run" | "cut_position" | "kill_all" | string;
  network: Network;
  symbol?: string;
  model_profile?: string;
  fraction?: string;
  position_size?: string;
  side?: string;
  reduce_only?: boolean;
  notional_estimate_usd?: string;
  effects?: string;
  gate_checks: string[];
  ttl_seconds?: number;
}

export interface ChatConfirm {
  confirm_id: string;
  action: string;
  summary: ConfirmSummary;
  expires_at: string;
}

export interface ChatTurn {
  turn_id: number | null;
  answer: string;
  sources: ChatSource[];
  tool_calls: { name: string; args: Record<string, unknown>; rows?: number }[];
  confirm: ChatConfirm | null;
  refusal: string | null;
  data_missing: string[];
  injection_flagged?: boolean;
  profile: string;
  model: string;
  usage: {
    tokens_in: number;
    tokens_out: number;
    cost_usd: number;
    latency_ms: number;
  };
}
