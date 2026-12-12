import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { KillSwitch } from "@/components/KillSwitch";
import type { KillSwitchState } from "@/lib/contracts";

const checkedAt = "2026-12-13T10:00:00Z";

const armed: KillSwitchState = {
  network: "paper",
  engaged: false,
  flatten: false,
  reason: null,
  engaged_at: null,
  engaged_by: null,
  updated_at: null,
};

describe("kill switch", () => {
  beforeEach(() => {
    global.fetch = jest.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ ...armed, engaged: true, reason: "volatile tape" }),
    })) as unknown as typeof fetch;
  });

  it("cannot be used without a reason and names the active network", async () => {
    const user = userEvent.setup();
    render(<KillSwitch initial={armed} network="paper" initialCheckedAt={checkedAt} />);

    expect(screen.getByText(/network/i)).toHaveTextContent("network paper");
    expect(screen.getByText(/KILL SWITCH ARMED/)).toBeInTheDocument();

    const button = screen.getByRole("button", { name: "Engage kill switch" });
    expect(button).toBeDisabled();
    await user.type(screen.getByLabelText(/Reason \(required, audited\)/), "ab");
    expect(button).toBeDisabled();
    await user.type(screen.getByLabelText(/Reason \(required, audited\)/), "c");
    await waitFor(() => expect(button).toBeEnabled());

    await user.click(button);
    await waitFor(() => expect(global.fetch).toHaveBeenCalledTimes(1));
    const [url, init] = (global.fetch as jest.Mock).mock.calls[0];
    expect(url).toBe("/api/actions/kill-switch");
    expect(JSON.parse(init.body)).toEqual({
      engage: true,
      flatten: false,
      reason: "abc",
    });
    await waitFor(() =>
      expect(screen.getByText(/KILL SWITCH ENGAGED — new orders blocked/)).toBeInTheDocument(),
    );
  });

  it("reports the engaged state with its reason and time, and offers re-arm", () => {
    render(
      <KillSwitch
        initial={{
          ...armed,
          engaged: true,
          reason: "volatile tape",
          engaged_at: checkedAt,
          engaged_by: "operator",
        }}
        network="paper"
        initialCheckedAt={checkedAt}
      />,
    );
    expect(screen.getByRole("button", { name: "Re-arm" })).toBeInTheDocument();
    expect(screen.getByText(/reason: volatile tape/)).toBeInTheDocument();
    expect(screen.getAllByText(/2026-12-13 10:00:00 UTC/).length).toBeGreaterThan(0);
  });

  it("says UNKNOWN rather than pretending to know when state never loaded", () => {
    render(<KillSwitch initial={null} network={null} initialCheckedAt={checkedAt} />);
    expect(screen.getByText(/KILL SWITCH STATE UNKNOWN/)).toBeInTheDocument();
  });
});
