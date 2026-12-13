// Operator session (server-side only).
//
// The cookie holds an HMAC of the operator password keyed by APP_SECRET — never
// the password itself, and never anything a browser script can read (httpOnly).
// Route handlers verify the cookie, then attach `x-operator-password` from the
// server env when calling FastAPI. Trade-off: one shared operator credential, no
// per-user identity (documented in README); a real deployment wants SSO here.
// Server-only by import graph (route handlers + server components); the browser
// never imports this module.
import { createHmac, timingSafeEqual } from "node:crypto";

export const SESSION_COOKIE = "desk_session";
export const SESSION_MAX_AGE = 60 * 60 * 8; // one operator shift

export function sessionToken(): string | null {
  const password = process.env.OPERATOR_PASSWORD;
  const secret = process.env.APP_SECRET;
  // Fail closed on either unset: no password means no operator, and an empty
  // HMAC key is a public key — anyone could mint the cookie.
  if (!password || !secret) return null;
  return createHmac("sha256", secret).update(`c5-session:${password}`).digest("hex");
}

export function isSession(value: string | undefined | null): boolean {
  const expected = sessionToken();
  if (!expected || !value) return false;
  const a = Buffer.from(value);
  const b = Buffer.from(expected);
  return a.length === b.length && timingSafeEqual(a, b);
}

export function operatorPassword(): string | null {
  return process.env.OPERATOR_PASSWORD || null;
}
