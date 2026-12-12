import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ApprovalTicket } from "@/components/ApprovalTicket";
import type { GateVerdict, OrderIntent } from "@/lib/contracts";

const refresh = jest.fn();
jest.mock("next/navigation", () => ({ useRouter: () => ({ refresh }) }));

const intent: OrderIntent = {
  intent_id: "11111111-1111-1111-1111-111111111111",
  run_id: "22222222-2222-2222-2222-222222222222",
  as_of: "2026-12-13T10:00:00Z",
  symbol: "BTC",
  side: "buy",
  notional_usd: "500",
  order_type: "market",
  limit_price: null,
  leverage: "2",
  stop_loss: "95000",
  take_profit: null,
  reduce_only: false,
  time_in_force: "Ioc",
  thesis: "range breakout with funding still neutral",
  invalidation: "close back inside the range",
};

const verdict: GateVerdict = {
  verdict_id: "33333333-3333-3333-3333-333333333333",
  intent_id: intent.intent_id,
  run_id: intent.run_id,
  network: "paper",
  mode: "approval",
  verdict: "pass",
  checks: [
    { name: "kill_switch", ok: true, observed: "disengaged", limit: "must be disengaged", reason: null },
    { name: "max_notional", ok: true, observed: "$500.00", limit: "<= $1000.00", reason: null },
    {
      name: "data_freshness",
      ok: false,
      observed: "42 min",
      limit: "<= 10 min",
      reason: "mark snapshot is older than the freshness limit",
    },
  ],
  reasons: ["mark snapshot is older than the freshness limit"],
  created_at: "2026-12-13T10:01:00Z",
  mark_price: "100000",
  data_ts: "2026-12-13T09:20:00Z",
};

const approval = {
  intent_id: intent.intent_id,
  run_id: intent.run_id,
  status: "pending" as const,
  edited_notional: null,
  decided_by: null,
  decided_at: null,
};

describe("approval ticket", () => {
  beforeEach(() => {
    refresh.mockReset();
    global.fetch = jest.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ status: "edited" }),
    })) as unknown as typeof fetch;
  });

  it("shows one line per gate check with observed, limit and reason", () => {
    render(<ApprovalTicket intent={intent} verdict={verdict} approval={approval} network="paper" />);

    expect(screen.getByRole("row", { name: /kill_switch/ })).toBeInTheDocument();
    expect(screen.getByRole("row", { name: /max_notional/ })).toBeInTheDocument();
    const failing = screen.getByRole("row", { name: /data_freshness/ });
    expect(failing).toHaveTextContent("FAIL");
    expect(failing).toHaveTextContent("42 min");
    expect(failing).toHaveTextContent("<= 10 min");
    expect(failing).toHaveTextContent("mark snapshot is older than the freshness limit");
  });

  it("shows the ticket intent, evidence and gate verdict verbatim", () => {
    render(<ApprovalTicket intent={intent} verdict={verdict} approval={approval} network="paper" />);
    expect(screen.getByText("Approval ticket")).toBeInTheDocument();
    expect(screen.getByText(/range breakout with funding still neutral/)).toBeInTheDocument();
    expect(screen.getByText(/close back inside the range/)).toBeInTheDocument();
    expect(screen.getByText("gate pass")).toBeInTheDocument();
    expect(screen.getByText("PENDING")).toBeInTheDocument();
    expect(screen.getByText(/1 check failed/)).toBeInTheDocument();
  });

  it("posts an edit with the new notional so the backend can re-gate it", async () => {
    const user = userEvent.setup();
    render(<ApprovalTicket intent={intent} verdict={verdict} approval={approval} network="paper" />);

    await user.click(screen.getByRole("button", { name: "Edit size" }));
    const input = screen.getByLabelText("New notional (USD)");
    await user.clear(input);
    await user.type(input, "750");
    await user.click(screen.getByRole("button", { name: /Submit edit \(re-gates\)/ }));

    await waitFor(() => expect(global.fetch).toHaveBeenCalledTimes(1));
    const [url, init] = (global.fetch as jest.Mock).mock.calls[0];
    expect(url).toBe(`/api/actions/approvals/${intent.intent_id}`);
    expect(JSON.parse(init.body)).toEqual({ action: "edit", notional: "750" });
    await waitFor(() => expect(refresh).toHaveBeenCalled());
  });

  it("disables decisions once the ticket is no longer pending", () => {
    render(
      <ApprovalTicket
        intent={intent}
        verdict={verdict}
        approval={{ ...approval, status: "approved" }}
        network="paper"
      />,
    );
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Edit size" })).toBeDisabled();
  });
});
