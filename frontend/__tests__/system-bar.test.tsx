import { render, screen } from "@testing-library/react";
import { SystemBar } from "@/components/SystemBar";
import type { AppState } from "@/lib/contracts";

const state: AppState = {
  network: "mainnet",
  model_profile: "free",
  kill_switch: {
    network: "mainnet",
    engaged: false,
    flatten: false,
    reason: null,
    engaged_at: null,
    engaged_by: null,
    updated_at: null,
  },
  mainnet: { locked: false, unlocked_until: "2026-12-13T11:00:00Z" },
  operator_surface: true,
  checked_at: "2026-12-13T10:00:00Z",
};

describe("persistent bar", () => {
  it("makes mainnet unmistakable in text, not only in colour", () => {
    render(<SystemBar state={state} fetchedAt="2026-12-13T10:00:00Z" />);
    const banner = screen.getByRole("alert");
    expect(banner).toHaveTextContent(/MAINNET — REAL FUNDS/);
    expect(banner).toHaveTextContent(/operator approval/);
    expect(screen.getByText(/NETWORK: MAINNET \(REAL FUNDS\)/)).toBeInTheDocument();
    expect(screen.getByText(/UNLOCKED until 2026-12-13 11:00:00 UTC/)).toBeInTheDocument();
  });

  it("labels paper and testnet, and never shows the mainnet banner for them", () => {
    const { rerender } = render(
      <SystemBar
        state={{ ...state, network: "paper", mainnet: { locked: true, unlocked_until: null } }}
        fetchedAt="2026-12-13T10:00:00Z"
      />,
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByText(/NETWORK: PAPER \(simulated\)/)).toBeInTheDocument();
    expect(screen.getByText("LOCKED")).toBeInTheDocument();

    rerender(
      <SystemBar state={{ ...state, network: "testnet" }} fetchedAt="2026-12-13T10:00:00Z" />,
    );
    expect(screen.getByText(/NETWORK: TESTNET \(no real funds\)/)).toBeInTheDocument();
  });

  it("degrades honestly when the backend state did not load", () => {
    render(
      <SystemBar state={null} error="backend unreachable" fetchedAt="2026-12-13T10:00:00Z" />,
    );
    expect(screen.getByText(/NETWORK: UNKNOWN/)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(/backend unreachable/);
    expect(screen.getByText("UNKNOWN")).toBeInTheDocument(); // kill switch, not ARMED
  });
});
