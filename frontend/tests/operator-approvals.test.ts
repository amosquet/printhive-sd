import { expect, mock, test } from "bun:test";

const submission = {
  id: "submission",
  title: "Multipart job",
  email: "student@test.invalid",
  notes: "",
  status: "submitted",
  approval_status: "pending",
  operator_note: null,
  created_at: "2026-12-01T00:00:00Z",
  parts: ["one", "two"].map((id) => ({
    id, filename: `${id}.stl`, model_url: `/models/${id}`, rotation: [],
    scale_percent: 100, copies: 1, mirror: false, units: "mm", material: "PLA",
    color: "black", profile: "standard", support_angle: null, supports: "operator",
  })),
};

const approve = mock((_body: unknown) => {
  return new Response(JSON.stringify({ detail: "Temporary approval failure" }), {
    status: 500,
    headers: { "content-type": "application/json" },
  });
});
mock.module("../src/scripts/print-preview", () => ({
  PrintPreview: class { update() {} },
}));

class Control {
  value = "";
  textContent = "";
  disabled = false;
  hidden = false;
  innerHTML = "";
  dataset: Record<string, string> = {};
  style = {};
  classList = { toggle() {} };
  listeners = new Map<string, () => unknown>();
  appendChild() {}
  setAttribute() {}
  addEventListener(name: string, listener: () => unknown) { this.listeners.set(name, listener); }
  querySelectorAll() { return [] as Control[]; }
}

test("part and note drafts survive navigation and polling, and approval can be retried", async () => {
  const controls = new Map<string, Control>();
  const get = (selector: string) => {
    if (!controls.has(selector)) controls.set(selector, new Control());
    return controls.get(selector)!;
  };
  const partButtons = ["0", "1"].map((partIdx) => Object.assign(new Control(), { dataset: { partIdx } }));
  get("#part-selector").querySelectorAll = () => partButtons;
  const windowMock = Object.assign(new Control(), {
    location: { search: "", hostname: "localhost", assign() {} },
  });
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
  const originalFetch = globalThis.fetch;
  Object.defineProperty(globalThis, "window", { configurable: true, value: windowMock });
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: { cookie: "", querySelector: get, querySelectorAll: () => [], createElement: () => new Control() },
  });
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/approve")) return approve(init?.body);
    if (url.endsWith("/printers")) return Response.json({ printers: [] });
    if (url.includes("/models/")) return new Response("mock model", { status: 200 });
    return Response.json({ submissions: [submission] });
  }) as unknown as typeof fetch;
  try {
    const { initApprovalsPage } = await import("../src/scripts/operator-approvals");
    await initApprovalsPage();
    const copies = get("#mod-copies");
    copies.value = "3";
    copies.listeners.get("input")?.();
    const note = get("#mod-note");
    note.value = "Check the overhang";
    note.listeners.get("input")!();

    partButtons[1]!.listeners.get("click")!();
    expect(note.value).toBe("Check the overhang");
    partButtons[0]!.listeners.get("click")!();
    windowMock.listeners.get("printhive:approvals-updated")!();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(copies.value).toBe("3");
    expect(note.value).toBe("Check the overhang");

    const approveButton = get("#approve-btn");
    await approveButton.listeners.get("click")!();
    expect(approveButton.disabled).toBe(false);
    expect(get("#reject-open-btn").disabled).toBe(false);
    expect(get("#action-feedback").textContent).toBe("Temporary approval failure");
    const body = JSON.parse(String(approve.mock.calls[0]?.[0]));
    expect(body.parts.map((part: { copies: number }) => part.copies)).toEqual([3, 1]);
    expect(body.operator_note).toBe("Check the overhang");
  } finally {
    globalThis.fetch = originalFetch;
    if (originalWindow) Object.defineProperty(globalThis, "window", originalWindow);
    else Reflect.deleteProperty(globalThis, "window");
    if (originalDocument) Object.defineProperty(globalThis, "document", originalDocument);
    else Reflect.deleteProperty(globalThis, "document");
  }
});
