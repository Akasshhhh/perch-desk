/**
 * @jest-environment node
 */
// The session cookie must be httpOnly and must never contain the password.
import { POST, DELETE } from "@/app/api/session/route";

const PASSWORD = "s3cret-operator";

function request(body: unknown) {
  return new Request("http://localhost:3000/api/session", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  }) as unknown as Parameters<typeof POST>[0];
}

describe("login route handler", () => {
  beforeEach(() => {
    jest.clearAllMocks();
    process.env.OPERATOR_PASSWORD = PASSWORD;
    process.env.APP_SECRET = "app-secret";
  });

  it("sets an httpOnly, sameSite=lax cookie holding a hash — never the password", async () => {
    global.fetch = jest.fn(async () => new Response("{}", { status: 200 })) as unknown as typeof fetch;
    const res = await POST(request({ password: PASSWORD }));

    expect(res.status).toBe(200);
    const header = res.headers.get("set-cookie") ?? "";
    expect(header).toMatch(/desk_session=/);
    expect(header).toMatch(/HttpOnly/i);
    expect(header).toMatch(/SameSite=lax/i);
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

  it("clears the cookie on sign-out", async () => {
    const res = await DELETE();
    expect(res.headers.get("set-cookie")).toMatch(/desk_session=;|Max-Age=0/);
  });
});
