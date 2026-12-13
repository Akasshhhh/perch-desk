"use client";

// Route-level error boundary. Rendering never places an order, so the copy says
// exactly what did and did not happen.
export default function Error({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  return (
    <div>
      <h1>This view failed to load</h1>
      <p className="error-note" role="alert">
        {error.message || "The desk could not render this view."}
        {error.digest ? ` (digest ${error.digest})` : ""}
      </p>
      <p className="muted">
        No order was placed, cancelled or approved by this page. The kill switch and the
        last known state stay in the bar above.
      </p>
      <button type="button" onClick={reset}>
        Try again
      </button>
    </div>
  );
}
