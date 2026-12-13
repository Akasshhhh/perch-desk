/**
 * @jest-environment node
 */
// The session cookie must be httpOnly, SameSite=strict, and must never contain the
// password. Login is throttled per client IP and refuses a foreign Origin.
import { POST, DELETE } from "@/app/api/session/route";
import { isSameOrigin } from "@/lib/route";
import { resetThrottle } from "@/lib/throttle";

const PASSWORD = "s3cret-operator";

function request(body: unknown, headers: Record<string, string> = {}) {
  return new Request("http://localhost:3000/api/session", {
    method: "POST",
    headers: { "content-type": "application/json", ...headers },
    body: JSON.stringify(body),
  }) as unknown as Parameters<typeof POST>[0];
}

describe("login route handler", () => {
  beforeEach(() => {
    jest.clearAllMocks();
    resetThrottle();
    process.env.OPERATOR_PASSWORD = PASSWORD;
    process.env.APP_SECRET = "app-secret";
  });

  it("sets an httpOnly, sameSite=strict cookie holding a hash — never the password", async () => {
    global.fetch = jest.fn(async () => new Response("{}", { status: 200 })) as unknown as typeof fetch;
    const res = await POST(request({ password: PASSWORD }));

    expect(res.status).toBe(200);
    const header = res.headers.get("set-cookie") ?? "";
    expect(header).toMatch(/desk_session=/);
    expect(header).toMatch(/HttpOnly/i);
    expect(header).toMatch(/SameSite=strict/i);
    expect(header).toMatch(/Path=\//);
    expect(header).not.toContain(PASSWORD);
    expect(header).toMatch(/Max-Age=28800/);

    const cookie = res.cookies.get("desk_session");
    expect(cookie?.value).toMatch(/^[a-f0-9]{64}$/);

    // The backend was called with the operator header, from the server only.
    const [, init] = (global.fetch as jest.Mock).mock.calls[0];
    expect((init.headers as Record<string, string>)["x-operator-password"]).toBe(PASSWORD);
  });

  it("refuses a wrong password without setting a cookie", async () => {
    global.fetch = jest.fn(async () => new Response("{}", { status: 401 })) as unknown as typeof fetch;
    const res = await POST(request({ password: "nope" }));
    expect(res.status).toBe(401);
    expect(res.headers.get("set-cookie")).toBeNull();
  });

  it("fails closed when the backend has no operator password configured", async () => {
    global.fetch = jest.fn(async () => new Response("{}", { status: 503 })) as unknown as typeof fetch;
    const res = await POST(request({ password: PASSWORD }));
    expect(res.status).toBe(503);
    expect(res.headers.get("set-cookie")).toBeNull();
  });

  it("fails closed when the web server has no operator password", async () => {
    process.env.OPERATOR_PASSWORD = "";
    global.fetch = jest.fn() as unknown as typeof fetch;
    const res = await POST(request({ password: PASSWORD }));
    expect(res.status).toBe(503);
    expect(global.fetch).not.toHaveBeenCalled();
  });

  it("fails closed when APP_SECRET is unset — no empty-key HMAC session", async () => {
    delete process.env.APP_SECRET;
    global.fetch = jest.fn(async () => new Response("{}", { status: 200 })) as unknown as typeof fetch;
    const res = await POST(request({ password: PASSWORD }));
    expect(res.status).toBe(503);
    expect(res.headers.get("set-cookie")).toBeNull();

    process.env.APP_SECRET = "";
    const empty = await POST(request({ password: PASSWORD }));
    expect(empty.status).toBe(503);
    expect(empty.headers.get("set-cookie")).toBeNull();
  });

  it("rejects a foreign Origin before checking the password", async () => {
    global.fetch = jest.fn() as unknown as typeof fetch;
    const res = await POST(
      request({ password: PASSWORD }, { origin: "https://evil.example" }),
    );
    expect(res.status).toBe(403);
    expect(res.headers.get("set-cookie")).toBeNull();
    expect(global.fetch).not.toHaveBeenCalled();
  });

  it("accepts the same-origin browser request", async () => {
    global.fetch = jest.fn(async () => new Response("{}", { status: 200 })) as unknown as typeof fetch;
    const res = await POST(
      request({ password: PASSWORD }, { origin: "http://localhost:3000", host: "localhost:3000" }),
    );
    expect(res.status).toBe(200);
  });

  it("throttles a client IP to 10 attempts a minute, then 429s without calling the backend", async () => {
    global.fetch = jest.fn(async () => new Response("{}", { status: 401 })) as unknown as typeof fetch;
    const ip = { "x-forwarded-for": "203.0.113.9" };
    for (let i = 0; i < 10; i += 1) {
      const res = await POST(request({ password: "guess" }, ip));
      expect(res.status).toBe(401);
    }
    const blocked = await POST(request({ password: "guess" }, ip));
    expect(blocked.status).toBe(429);
    expect(blocked.headers.get("retry-after")).toBe("60");
    expect(global.fetch).toHaveBeenCalledTimes(10);

    // A different client IP keeps its own budget.
    const other = await POST(request({ password: "guess" }, { "x-forwarded-for": "198.51.100.4" }));
    expect(other.status).toBe(401);
  });

  it("clears the cookie on sign-out", async () => {
    const res = await DELETE();
    expect(res.headers.get("set-cookie")).toMatch(/desk_session=;|Max-Age=0/);
  });
});

describe("same-origin guard", () => {
  const headers = (h: Record<string, string>) => ({ headers: new Headers(h) });

  it("allows a non-browser request with no Origin or Referer", () => {
    expect(isSameOrigin(headers({ host: "localhost:3000" }))).toBe(true);
  });

  it("allows a same-origin browser request (Origin, then Referer fallback)", () => {
    expect(
      isSameOrigin(headers({ host: "desk.local:3000", origin: "http://desk.local:3000" })),
    ).toBe(true);
    expect(
      isSameOrigin(headers({ host: "desk.local:3000", referer: "http://desk.local:3000/desk" })),
    ).toBe(true);
  });

  it("refuses a foreign origin, a null origin, and a missing host", () => {
    expect(isSameOrigin(headers({ host: "localhost:3000", origin: "https://evil.example" }))).toBe(
      false,
    );
    expect(isSameOrigin(headers({ host: "localhost:3000", origin: "null" }))).toBe(false);
    expect(isSameOrigin(headers({ origin: "http://localhost:3000" }))).toBe(false);
  });
});
