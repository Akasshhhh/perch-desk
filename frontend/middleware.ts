import { NextResponse, type NextRequest } from "next/server";

// Page gate only: the cookie must be present. Its HMAC is verified in the route
// handlers (node crypto is unavailable at the edge); a forged cookie gets past
// this redirect but every read shows the login prompt and every write gets 401.
const COOKIE = "desk_session";

export function middleware(request: NextRequest) {
  const signedIn = Boolean(request.cookies.get(COOKIE)?.value);
  const { pathname } = request.nextUrl;
  if (!signedIn && pathname !== "/login") {
    const url = request.nextUrl.clone();
    url.pathname = "/login";
    url.search = "";
    return NextResponse.redirect(url);
  }
  if (signedIn && pathname === "/login") {
    const url = request.nextUrl.clone();
    url.pathname = "/runs";
    url.search = "";
    return NextResponse.redirect(url);
  }
  return NextResponse.next();
}

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico|api/).*)"],
};
