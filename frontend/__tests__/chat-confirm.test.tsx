import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChatPanel } from "@/components/ChatPanel";

// C6 rule: a typed "yes" is only text. The confirm card's explicit button is the
// sole caller of the write proxy.

function sse(frame: { event: string; data: unknown }[]): Response {
  const text = frame
    .map((f) => `event: ${f.event}\ndata: ${JSON.stringify(f.data)}\n\n`)
    .join("");
  let sent = false;
  const encoded = new TextEncoder().encode(text);
  return {
    ok: true,
    status: 200,
    body: {
      getReader: () => ({
        read: async () => {
          if (sent) return { done: true, value: undefined };
          sent = true;
          return { done: false, value: encoded };
        },
      }),
    },
  } as unknown as Response;
}

const card = {
  confirm_id: "aaaaaaaa-0000-0000-0000-000000000001",
  action: "kill_all",
  summary: {
    action: "kill_all",
    network: "paper",
    effects: "Blocks every new order on this network immediately and is audited.",
    gate_checks: ["kill_switch", "network_locked", "order_notional"],
    ttl_seconds: 300,
  },
  expires_at: "2026-12-13T10:05:00Z",
};

function streamFor() {
  return sse([
    { event: "token", data: { text: "I prepared a " } },
    { event: "token", data: { text: "kill_all card." } },
    { event: "confirm_required", data: card },
    { event: "done", data: { answer: "Prepared.", sources: [], confirm: card } },
  ]);
}

describe("chat confirm card", () => {
  const originalFetch = global.fetch;

  afterEach(() => {
    global.fetch = originalFetch;
    jest.restoreAllMocks();
  });

  it("typing yes in chat does not confirm; only the button does", async () => {
    const fetchMock = jest.fn(async (url: string) => {
      if (url === "/api/chat") return streamFor();
      if (url === "/api/actions/chat/confirm") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            confirm_id: card.confirm_id,
            action: "kill_all",
            status: "executed",
            result: { kill_switch: { engaged: true } },
          }),
        } as unknown as Response;
      }
      throw new Error(`unexpected fetch ${url}`);
    });
    global.fetch = fetchMock as unknown as typeof fetch;

    const user = userEvent.setup();
    render(<ChatPanel />);
    await user.click(screen.getByRole("button", { name: "Copilot" }));

    await user.type(screen.getByLabelText("Message the copilot"), "kill everything");
    await user.click(screen.getByRole("button", { name: "Send" }));

    // The card appears with the exact action and network, and nothing executed.
    const confirmButton = await screen.findByRole("button", { name: "Confirm" });
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText("kill_all")).toBeInTheDocument();
    expect(screen.getByText("paper")).toBeInTheDocument();
    expect(
      fetchMock.mock.calls.filter(([u]) => u === "/api/actions/chat/confirm"),
    ).toHaveLength(0);

    // A typed "yes" is just another chat message: the card stays, no write fires.
    await user.type(screen.getByLabelText("Message the copilot"), "yes");
    await user.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(
      fetchMock.mock.calls.filter(([u]) => u === "/api/actions/chat/confirm"),
    ).toHaveLength(0);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(confirmButton).toBeInTheDocument();

    // Only the explicit button executes, exactly once, with the card id.
    await user.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.filter(([u]) => u === "/api/actions/chat/confirm"),
      ).toHaveLength(1),
    );
    const [, init] = fetchMock.mock.calls.find(
      ([u]) => u === "/api/actions/chat/confirm",
    ) as unknown as [string, RequestInit];
    expect(JSON.parse(String(init.body))).toEqual({ confirm_id: card.confirm_id });
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("cancel closes the card without executing", async () => {
    const fetchMock = jest.fn(async (url: string) => {
      if (url === "/api/chat") return streamFor();
      throw new Error(`unexpected fetch ${url}`);
    });
    global.fetch = fetchMock as unknown as typeof fetch;

    const user = userEvent.setup();
    render(<ChatPanel />);
    await user.click(screen.getByRole("button", { name: "Copilot" }));
    await user.type(screen.getByLabelText("Message the copilot"), "kill everything");
    await user.click(screen.getByRole("button", { name: "Send" }));
    await screen.findByRole("button", { name: "Confirm" });

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(fetchMock.mock.calls.filter(([u]) => u === "/api/actions/chat/confirm")).toHaveLength(0);
  });
});
