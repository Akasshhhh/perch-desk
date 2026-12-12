import "@testing-library/jest-dom";
import { TextDecoder, TextEncoder } from "node:util";

// jsdom ships neither; the chat panel decodes an SSE byte stream.
if (typeof globalThis.TextDecoder === "undefined") {
  globalThis.TextDecoder = TextDecoder as unknown as typeof globalThis.TextDecoder;
}
if (typeof globalThis.TextEncoder === "undefined") {
  globalThis.TextEncoder = TextEncoder as unknown as typeof globalThis.TextEncoder;
}

// JSDOM has no EventSource; client components must degrade (disconnected state)
// rather than throw when a stream cannot be opened.
if (typeof globalThis.EventSource === "undefined") {
  class FakeEventSource {
    url: string;
    onerror: ((e: unknown) => void) | null = null;
    listeners: Record<string, ((e: { data: string }) => void)[]> = {};
    constructor(url: string) {
      this.url = url;
    }
    addEventListener(name: string, cb: (e: { data: string }) => void) {
      (this.listeners[name] ||= []).push(cb);
    }
    removeEventListener(name: string, cb: (e: { data: string }) => void) {
      this.listeners[name] = (this.listeners[name] || []).filter((f) => f !== cb);
    }
    close() {}
    emit(name: string, data: unknown) {
      for (const cb of this.listeners[name] || []) cb({ data: JSON.stringify(data) });
    }
  }
  // @ts-expect-error test-only shim
  globalThis.EventSource = FakeEventSource;
}
