import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ConfirmCard } from "@/components/ChatPanel";
import type { ChatConfirm } from "@/lib/contracts";

// Modal keyboard contract: focus starts inside the card, Tab cycles inside it, and
// closing restores focus to whatever had it before.
const card: ChatConfirm = {
  confirm_id: "aaaaaaaa-0000-0000-0000-000000000001",
  action: "kill_all",
  summary: {
    action: "kill_all",
    network: "paper",
    effects: "Blocks every new order on this network immediately and is audited.",
    gate_checks: ["kill_switch", "order_notional"],
    ttl_seconds: 300,
  },
  expires_at: "2026-12-13T10:05:00Z",
};

describe("confirm card focus trap", () => {
  it("focuses the card, wraps Tab inside it, and restores focus on close", async () => {
    const user = userEvent.setup();
    const outside = document.createElement("button");
    outside.textContent = "desk control behind the card";
    document.body.appendChild(outside);
    outside.focus();
    expect(outside).toHaveFocus();

    const { unmount } = render(
      <ConfirmCard card={card} busy={false} error={null} onConfirm={() => {}} onCancel={() => {}} />,
    );
    const confirm = screen.getByRole("button", { name: "Confirm" });
    const cancel = screen.getByRole("button", { name: "Cancel" });
    expect(confirm).toHaveFocus();

    // Forward: Confirm -> Cancel -> wraps back to Confirm.
    await user.tab();
    expect(cancel).toHaveFocus();
    await user.tab();
    expect(confirm).toHaveFocus();

    // Backward: Confirm -> wraps back to Cancel.
    await user.tab({ shift: true });
    expect(cancel).toHaveFocus();

    unmount();
    expect(outside).toHaveFocus();
    outside.remove();
  });
});
