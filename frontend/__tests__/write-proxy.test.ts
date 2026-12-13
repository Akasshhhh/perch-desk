/**
 * @jest-environment node
 */
// Every state-changing web route is CSRF-guarded: a foreign Origin gets 403 before
// the cookie or the backend is touched.
import { writeProxy } from "@/lib/route";

const PASSWORD = "s3cret-operator";

function fakeRequest(headers: Record<string, string>) {
  return {
    headers: new Headers(headers),
    cookies: { get: () => undefined },
    text: async () => "{}",
  } as unknown as Parameters<typeof writeProxy>[0];
}

describe("write proxy", () => {
  const originalFetch = global.fetch;

  beforeEach(() => {
    process.env.OPERATOR_PASSWORD = PASSWORD;
    process.env.APP_SECRET = "app-secret";
  });

  afterEach(() => {
    global.fetch = originalFetch;
  });

  it("refuses a cross-origin write with 403 and never calls the API", async () => {
    const fetchMock = jest.fn();
    global.fetch = fetchMock as unknown as typeof fetch;
    const res = await writeProxy(
      fakeRequest({ host: "localhost:3000", origin: "https://evil.example" }),
      "/api/kill-switch",
    );
    expect(res.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refuses an unauthenticated same-origin write with 401", async () => {
    const fetchMock = jest.fn();
    global.fetch = fetchMock as unknown as typeof fetch;
    const res = await writeProxy(
      fakeRequest({ host: "localhost:3000", origin: "http://localhost:3000" }),
      "/api/kill-switch",
    );
    expect(res.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
