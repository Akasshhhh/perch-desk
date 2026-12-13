import { render, screen, within } from "@testing-library/react";
import { DataHealth } from "@/components/DataHealth";
import type { DataHealthRow } from "@/lib/contracts";

// C1 spec: gap + stale detection must be visible in the UI, with symbol, channel,
// age, and a non-colour "STALE" label.
const checked = "2026-12-13T12:00:00Z";

const rows: DataHealthRow[] = [
  {
    venue: "hyperliquid",
    symbol: "BTC",
    channel: "candles",
    last_ts: "2026-12-13T09:00:00Z", // 3h old, budget 2h -> stale
    gap_seconds: 7200,
    stale: true,
    checked_at: checked,
  },
  {
    venue: "hyperliquid",
    symbol: "ETH",
    channel: "mark",
    last_ts: "2026-12-13T11:59:00Z", // 60s old, budget 15m -> fresh
    gap_seconds: 0,
    stale: false,
    checked_at: checked,
  },
];

describe("data health panel", () => {
  it("names every stale channel with symbol, channel and age, and says STALE in text", () => {
    render(<DataHealth rows={rows} />);

    const summary = screen.getByRole("status");
    expect(summary).toHaveTextContent(/STALE/);
    expect(summary).toHaveTextContent(/BTC/);
    expect(summary).toHaveTextContent(/candles/);
    expect(summary).toHaveTextContent(/3\.0h old/);
    expect(summary).toHaveTextContent(/GAP · BTC candles/);
    expect(summary).not.toHaveTextContent(/ETH/);

    const table = screen.getByRole("table");
    const btc = within(table).getByText("STALE");
    const eth = within(table).getByText("fresh");
    expect(btc.closest("tr")).toHaveTextContent(/BTC/);
    expect(eth.closest("tr")).toHaveTextContent(/ETH/);
    expect(btc.closest("tr")).toHaveTextContent(/candles/);
    expect(btc.closest("tr")).toHaveTextContent(/09:00:00 UTC/);
  });

  it("says the feed is healthy when nothing is stale or gapped", () => {
    render(<DataHealth rows={[rows[1]]} />);
    expect(screen.getByRole("status")).toHaveTextContent(/feed healthy/);
    expect(screen.getByRole("status")).not.toHaveTextContent(/STALE/);
  });

  it("shows an empty state rather than a blank section", () => {
    render(<DataHealth rows={[]} />);
    expect(screen.getByText(/No health rows yet/)).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });
});
