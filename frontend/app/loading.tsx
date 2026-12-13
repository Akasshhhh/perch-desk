// Route-level loading state: a slow or hung API shows this immediately instead of
// a blank page while the server component waits on its fetch timeout.
export default function Loading() {
  return (
    <div role="status" aria-live="polite">
      <h1>Loading…</h1>
      <p className="muted">
        Waiting for the API. If this stays, the backend is slow or down — the bar above
        keeps the last known network, model and kill-switch state.
      </p>
    </div>
  );
}
