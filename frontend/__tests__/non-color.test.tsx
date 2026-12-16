import { render, screen } from "@testing-library/react";
import { PnL, SidePill, StatusBadge } from "@/components/bits";
import { orderLevel } from "@/lib/format";

// The accessibility rule: side and PnL must be readable without colour.
describe("non-colour side and PnL", () => {
  it("renders a short side as the word SHORT plus SELL", () => {
    render(<SidePill side="sell" />);
    const el = screen.getByText(/SHORT · SELL/);
    expect(el).toBeInTheDocument();
  });

  it("renders a long side as the word LONG plus BUY", () => {
    render(<SidePill side="buy" />);
    expect(screen.getByText(/LONG · BUY/)).toBeInTheDocument();
  });

  it("carries the sign and the word for a loss", () => {
    render(<PnL value="-12.4" />);
    expect(screen.getByText("-$12.40")).toBeInTheDocument();
    expect(screen.getByLabelText("uPnL loss")).toBeInTheDocument();
  });

  it("carries the sign for a gain and says flat at zero", () => {
    const { unmount } = render(<PnL value="12.4" />);
    expect(screen.getByText("+$12.40")).toBeInTheDocument();
    expect(screen.getByLabelText("uPnL gain")).toBeInTheDocument();
    unmount();
    render(<PnL value="0" label="realised PnL" />);
    expect(screen.getByLabelText("realised PnL flat")).toBeInTheDocument();
  });

  it("does not render a dash as if it were a number", () => {
    render(<PnL value={null} />);
    expect(screen.getByText("—")).toBeInTheDocument();
  });

  it("shows the raw status word, not only a colour class", () => {
    render(<StatusBadge status="partially_filled" />);
    expect(screen.getByText("partially filled")).toBeInTheDocument();
  });
});

describe("order price column", () => {
  it("shows a resting entry's limit price, not the intent stop", () => {
    expect(orderLevel({ order_role: "entry", stop_price: "44050", price: "43450" })).toBe("43,450.0");
  });
  it("shows a stop row as its trigger", () => {
    expect(orderLevel({ order_role: "stop", stop_price: "44050", price: "43450" })).toBe("trigger 44,050.0");
  });
});
