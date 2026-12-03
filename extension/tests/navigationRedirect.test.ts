import { afterEach, describe, expect, it, vi } from "vitest";
import { clearExtensionSessions, executeAction } from "../src/actionExecutor";
import type { BrowserAction } from "../src/contracts";

describe("navigate settlement across same-host redirects", () => {
  afterEach(() => {
    clearExtensionSessions();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("waits for navigation transition off initialUrl and records the redirected final URL as evidence", async () => {
    let tabUrl = "https://github.com/fastapi/fastapi";
    let tabStatus: "loading" | "complete" = "complete";
    let getCalls = 0;

    const executeScript = vi.fn(async ({ func }: { func: (...args: any[]) => any }) => {
      const fnStr = func.toString();
      if (fnStr.includes("document.readyState")) {
        return [{ result: { ready: tabStatus === "complete", interactiveCount: 12, isConnecting: false } }];
      }
      if (fnStr.includes("devicePixelRatio")) {
        return [{ result: { y: 0, w: 1280, h: 800, dpr: 1 } }];
      }
      if (fnStr.includes("interactive")) {
        return [{ result: [] }];
      }
      if (fnStr.includes("innerText")) {
        return [{ result: "Release 0.165.1 Latest Dec 3, 2026 MIT License" }];
      }
      return [{ result: null }];
    });

    vi.stubGlobal("chrome", {
      tabs: {
        query: vi.fn(async () => [{ id: 7, url: tabUrl, active: true, windowId: 1 }]),
        update: vi.fn(async (_id: number, props?: { url?: string }) => {
          if (props?.url) {
            // Simulate Chrome flipping status="loading" quickly while tab.url stays on
            // initialUrl past 450ms (the pageStatus fallback window) before committing
            // the new URL and redirecting /releases/latest -> /releases/tag/0.165.1.
            setTimeout(() => {
              tabStatus = "loading";
            }, 30);
            setTimeout(() => {
              tabUrl = "https://github.com/fastapi/fastapi/releases/latest";
            }, 520);
            setTimeout(() => {
              tabUrl = "https://github.com/fastapi/fastapi/releases/tag/0.165.1";
              tabStatus = "complete";
            }, 620);
          }
          return { id: 7, url: tabUrl, status: tabStatus, active: true, windowId: 1 };
        }),
        get: vi.fn(async (id: number) => {
          getCalls++;
          return {
            id,
            url: tabUrl,
            title: tabUrl.includes("0.165.1") ? "Release 0.165.1 · fastapi/fastapi" : "GitHub - fastapi/fastapi",
            status: tabStatus,
            active: true,
            windowId: 1,
          };
        }),
        captureVisibleTab: vi.fn(async () => "data:image/jpeg;base64,mock"),
      },
      windows: {
        get: vi.fn(async () => ({ id: 1, focused: true })),
        update: vi.fn(async () => ({})),
      },
      scripting: { executeScript },
      debugger: {
        attach: vi.fn(async () => { throw new Error("CDP unavailable"); }),
        detach: vi.fn(async () => ({})),
        sendCommand: vi.fn(async () => { throw new Error("CDP unavailable"); }),
      },
    });

    const action: BrowserAction = {
      type: "navigate",
      params: { url: "https://github.com/fastapi/fastapi/releases/latest" },
      risk: "write",
      verify: "latest release page",
      timeoutMs: 10000,
    };

    const result = await executeAction(action, "task-nav-redirect");
    expect(result.ok).toBe(true);
    expect(getCalls).toBeGreaterThan(2);
    expect(result.evidence).toBe("https://github.com/fastapi/fastapi/releases/tag/0.165.1");
    expect(result.observation?.url).toBe("https://github.com/fastapi/fastapi/releases/tag/0.165.1");
  });
});
