import { afterEach, describe, expect, it, vi } from "vitest";

afterEach(() => { vi.unstubAllGlobals(); vi.resetModules(); vi.restoreAllMocks(); });

function chromeStub(token: string | null) {
  return {
    runtime: { id: "extension-id", onMessage: { addListener: vi.fn() } },
    alarms: { create: vi.fn(), onAlarm: { addListener: vi.fn() } },
    storage: {
      session: { get: vi.fn(async () => ({})), set: vi.fn(async () => {}) },
      local: {
        get: vi.fn(async (key: string) =>
          key === "privagentLocalToken" && token ? { privagentLocalToken: token } : {}),
      },
    },
    tabs: {
      get: vi.fn(async () => ({ url: "https://example.org/" })),
      sendMessage: vi.fn(async () => ({})),
      create: vi.fn(async () => ({})),
    },
    scripting: { executeScript: vi.fn(async () => []) },
    webNavigation: { onCommitted: { addListener: vi.fn() }, onCompleted: { addListener: vi.fn() } },
  };
}

type SocketLike = {
  url: string;
  protocols?: string[];
  readyState: number;
  onclose?: (event: { code?: number }) => void;
  onmessage?: (event: { data: string }) => void;
  addEventListener: ReturnType<typeof vi.fn>;
  close: ReturnType<typeof vi.fn>;
  send: ReturnType<typeof vi.fn>;
};

function makeSocketClass(sockets: SocketLike[]) {
  return class Socket {
    static OPEN = 1;
    static CONNECTING = 0;
    readyState = 1;
    onclose?: (event: { code?: number }) => void;
    onmessage?: (event: { data: string }) => void;
    addEventListener = vi.fn();
    close = vi.fn();
    send = vi.fn();
    protocols: string[] | undefined;
    constructor(
      public url: string,
      protocols?: string[],
    ) {
      this.protocols = protocols;
      sockets.push(this as unknown as SocketLike);
    }
  };
}

describe("websocket auth pairing (C3)", () => {
  it("logs the pairing step once on a 1008 close and keeps retrying", async () => {
    const sockets: SocketLike[] = [];
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    vi.stubGlobal("WebSocket", makeSocketClass(sockets));
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => ({}) })));
    vi.stubGlobal("chrome", chromeStub(null)); // no token stored
    await import("../src/background");
    await new Promise(resolve => setTimeout(resolve, 0));
    // No token: both sockets connect without ?token= and the backend
    // must refuse them (1008) — the extension must say how to pair.
    expect(sockets.map(s => s.url)).toContain("ws://localhost:8000/ws/extension");
    expect(sockets.map(s => s.url)).toContain("ws://localhost:8000/ws/client");
    expect(sockets.every(s => !s.url.includes("token="))).toBe(true);
    const relay = sockets.find(s => s.url.endsWith("/ws/extension"))!;
    const closeHandler = relay.addEventListener.mock.calls.find(c => c[0] === "close")![1] as (
      event: { code?: number },
    ) => void;
    closeHandler({ code: 1008 });
    expect(errorSpy).toHaveBeenCalledWith(expect.stringContaining("privagentLocalToken"));
    expect(errorSpy).toHaveBeenCalledWith(expect.stringContaining("print_local_token.py"));
    // A second 1008 (the /ws/client socket, or a reconnect) does not
    // spam the console again.
    closeHandler({ code: 1008 });
    expect(errorSpy).toHaveBeenCalledTimes(1);
  });

  it("sends the token as a WebSocket subprotocol on both sockets when a token is stored (L1)", async () => {
    const sockets: SocketLike[] = [];
    vi.stubGlobal("WebSocket", makeSocketClass(sockets));
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => ({}) })));
    vi.stubGlobal("chrome", chromeStub("operator-token-abc"));
    await import("../src/background");
    await new Promise(resolve => setTimeout(resolve, 0));
    // L1: no token in the URL on either socket -- it travels as the
    // second offered subprotocol value after the fixed marker.
    expect(sockets.map(s => s.url)).toContain("ws://localhost:8000/ws/extension");
    expect(sockets.map(s => s.url)).toContain("ws://localhost:8000/ws/client");
    expect(sockets.every(s => !s.url.includes("token="))).toBe(true);
    for (const s of sockets) {
      expect(s.protocols).toEqual(["privagent.v1", "operator-token-abc"]);
    }
  });
});
