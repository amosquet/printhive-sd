import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";

describe("operator printer API and setup page", () => {
	test("apiBlob handles 200 image, 204 empty, and 502 error responses", async () => {
		const originalFetch = globalThis.fetch;
		const originalWindow = (globalThis as any).window;
		const originalLocation = (globalThis as any).location;
		let redirectedTo: string | null = null;
		(globalThis as any).window = { location: { hostname: "localhost" } };
		(globalThis as any).location = {
			assign(url: string) {
				redirectedTo = url;
			},
		};

		try {
			const { apiBlob } = await import("../src/scripts/operator-api");

			globalThis.fetch = (async () =>
				new Response(new Uint8Array([0xff, 0xd8, 0xff, 0xd9]), {
					status: 200,
					headers: { "content-type": "image/jpeg" },
				})) as typeof fetch;
			const ok = await apiBlob("/api/operator/printers/p1/camera/snapshot");
			expect(ok.status).toBe(200);
			expect(ok.blob).not.toBeNull();
			expect(ok.blob?.size).toBe(4);

			globalThis.fetch = (async () => new Response(null, { status: 204 })) as typeof fetch;
			const empty = await apiBlob("/api/operator/printers/p1/camera/snapshot");
			expect(empty).toEqual({ status: 204, blob: null });

			globalThis.fetch = (async () => new Response("bad gateway", { status: 502 })) as typeof fetch;
			const err = await apiBlob("/api/operator/printers/p1/camera/snapshot");
			expect(err).toEqual({ status: 502, blob: null });

			globalThis.fetch = (async () => new Response("unauth", { status: 401 })) as typeof fetch;
			await expect(apiBlob("/api/operator/printers/p1/camera/snapshot")).rejects.toThrow(
				"Operator sign-in required.",
			);
			expect(redirectedTo).toBe("/operators/sign-in");
		} finally {
			globalThis.fetch = originalFetch;
			(globalThis as any).window = originalWindow;
			(globalThis as any).location = originalLocation;
		}
	});

	test("printers.astro renders provider setup fields and camera controls", () => {
		const source = readFileSync(
			join(import.meta.dir, "..", "src", "pages", "operators", "printers.astro"),
			"utf-8",
		);
		expect(source).toContain("prusa_link");
		expect(source).toContain("prusa_connect");
		expect(source).toContain("klipper");
		expect(source).toContain("bambu");
		expect(source).toContain("apiBlob");
	});
});
