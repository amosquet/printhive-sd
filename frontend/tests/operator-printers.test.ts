import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";

describe("operator printer API and setup page", () => {
	test("apiBlob handles 200 image, 204 empty, and 502 error responses", async () => {
		const originalFetch = globalThis.fetch;
		const originalWindow = (globalThis as any).window;
		const originalLocation = (globalThis as any).location;
		let redirectedTo = "";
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
				})) as unknown as typeof fetch;
			const ok = await apiBlob("/api/operator/printers/p1/camera/snapshot");
			expect(ok.status).toBe(200);
			expect(ok.blob).not.toBeNull();
			expect(ok.blob?.size).toBe(4);

			globalThis.fetch = (async () => new Response(null, { status: 204 })) as unknown as typeof fetch;
			const empty = await apiBlob("/api/operator/printers/p1/camera/snapshot");
			expect(empty).toEqual({ status: 204, blob: null });

			globalThis.fetch = (async () => new Response("bad gateway", { status: 502 })) as unknown as typeof fetch;
			const err = await apiBlob("/api/operator/printers/p1/camera/snapshot");
			expect(err).toEqual({ status: 502, blob: null });

			globalThis.fetch = (async () => new Response("unauth", { status: 401 })) as unknown as typeof fetch;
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
		// Provider-specific fields toggle via data-provider-field and the shared payload builder.
		expect(source).toContain("data-provider-field");
		expect(source).toContain("syncProviderFields");
		expect(source).toContain("buildPrinterPayload");
		expect(source).toContain("cameraBadgeFor");
		expect(source).toContain("remove-printer");
		expect(source).toContain('method: "DELETE"');
		expect(source).toContain("edit-printer");
		expect(source).toContain('method: "PATCH"');
		expect(source).toContain("buildPrinterUpdatePayload");
		expect(source).toContain("add-printer-dialog");
		expect(source).toContain("edit-printer-dialog");
		expect(source).toContain("printer-config-popover");
		expect(source).toContain('id="state-legend" popover="auto"');
		expect(source).not.toContain("set-camera");
		expect(source).toContain("cancel-print");
		expect(source).toContain("/cancel");
		expect(source).toContain("confirm-bed-clear");
		expect(source).toContain("/confirm-bed-clear");
	});

	test("printerStateLabel highlights printers needing standalone bed clearance", async () => {
		const { printerStateLabel } = await import("../src/scripts/operator-ui");
		expect(printerStateLabel({ state: "available", needs_bed_clearance: true })).toBe("Needs bed clear");
		expect(printerStateLabel({ state: "available", needs_bed_clearance: false })).toBe("available");
		expect(printerStateLabel({ state: "printing", needs_bed_clearance: true })).toBe("printing");
		const indexSource = readFileSync(
			join(import.meta.dir, "..", "src", "pages", "operators", "index.astro"),
			"utf-8",
		);
		expect(indexSource).toContain("confirm-bed-clear");
		expect(indexSource).toContain("/confirm-bed-clear");
	});

	test("buildPrinterPayload maps each provider's fields to the API payload", async () => {
		const { buildPrinterPayload } = await import("../src/scripts/printer-form");

		const base = (overrides: Record<string, string>) => {
			const fd = new FormData();
			fd.set("display_name", "Prusa Core ONE (one)");
			fd.set("manufacturer", "Prusa Research");
			fd.set("model_key", "prusa-core-one+");
			fd.set("id", "");
			fd.set("camera_stream_url", "");
			for (const [k, v] of Object.entries(overrides)) fd.set(k, v);
			return buildPrinterPayload(fd);
		};

		// prusa_link without an API key still sends auth_type api_key (required by PrusaLink).
		const prusaLink = base({ provider: "prusa_link", transport: "direct", base_url: "http://172.20.10.9", api_key: "" });
		expect(prusaLink.connection.provider).toBe("prusa_link");
		expect(prusaLink.connection.transport).toBe("direct");
		expect(prusaLink.connection.config).toEqual({ base_url: "http://172.20.10.9", auth_type: "api_key" });
		expect(prusaLink.connection.credentials).toEqual({});
		expect(prusaLink.id).toBeNull();
		expect(prusaLink.camera_stream_url).toBeNull();

		// klipper without an API key uses auth_type none and keeps the key out of credentials.
		const klipper = base({ provider: "klipper", transport: "edge_tunnel", base_url: "http://172.20.10.9:7125", api_key: "secret-key" });
		expect(klipper.connection.provider).toBe("klipper");
		expect(klipper.connection.transport).toBe("edge_tunnel");
		expect(klipper.connection.config).toEqual({ base_url: "http://172.20.10.9:7125", auth_type: "api_key" });
		expect(klipper.connection.credentials).toEqual({ api_key: "secret-key" });

		const klipperNoKey = base({ provider: "klipper", transport: "direct", base_url: "http://172.20.10.9:7125" });
		expect(klipperNoKey.connection.config.auth_type).toBe("none");
		expect(klipperNoKey.connection.credentials).toEqual({});

		// prusa_connect moves OAuth material into credentials.
		const connect = base({ provider: "prusa_connect", transport: "direct", connect_printer_id: "uuid-1", client_id: "cid", client_secret: "csecret" });
		expect(connect.connection.config).toEqual({ connect_printer_id: "uuid-1" });
		expect(connect.connection.credentials).toEqual({ client_id: "cid", client_secret: "csecret" });

		// bambu LAN keeps mode lan; bambu_cloud normalizes to provider bambu + direct transport + cloud mode.
		const bambu = base({ provider: "bambu", transport: "edge_tunnel", host: "192.168.1.50", serial: "01P00A", access_code: "12345678" });
		expect(bambu.connection.provider).toBe("bambu");
		expect(bambu.connection.transport).toBe("edge_tunnel");
		expect(bambu.connection.config).toEqual({ mode: "lan", host: "192.168.1.50", serial: "01P00A" });
		expect(bambu.connection.credentials).toEqual({ access_code: "12345678" });

		const bambuCloud = base({ provider: "bambu_cloud", transport: "edge_tunnel", cloud_region: "cn", cloud_serial: "01P00A", cloud_uid: "u_42", cloud_access_token: "tok" });
		expect(bambuCloud.connection.provider).toBe("bambu");
		expect(bambuCloud.connection.transport).toBe("direct");
		expect(bambuCloud.connection.config).toEqual({ mode: "cloud", region: "cn", serial: "01P00A" });
		expect(bambuCloud.connection.credentials).toEqual({ uid: "u_42", access_token: "tok" });

		// Camera URL and explicit ID pass through.
		const withCam = base({ provider: "klipper", transport: "direct", id: "one", camera_stream_url: "rtsp://cam.local/stream" });
		expect(withCam.id).toBe("one");
		expect(withCam.camera_stream_url).toBe("rtsp://cam.local/stream");
	});

	test("cameraBadgeFor maps snapshot poll outcomes to UI states", async () => {
		const { cameraBadgeFor } = await import("../src/scripts/printer-form");
		expect(cameraBadgeFor(200, 128, false)).toEqual({ text: "● LIVE", offline: false, emptyText: null });
		expect(cameraBadgeFor(204, 0, false)).toEqual({ text: "NO FEED", offline: true, emptyText: "No camera feed configured" });
		expect(cameraBadgeFor(502, 0, false)).toEqual({ text: "OFFLINE", offline: true, emptyText: "Camera unreachable" });
		expect(cameraBadgeFor(502, 0, true)).toEqual({ text: "OFFLINE", offline: true, emptyText: null });
		expect(cameraBadgeFor(200, 0, false)).toEqual({ text: "OFFLINE", offline: true, emptyText: "Camera unreachable" });
		expect(cameraBadgeFor(null, 0, false).text).toBe("OFFLINE");
	});

	test("buildPrinterUpdatePayload and describePrinterEndpoint support editing IP and settings", async () => {
		const { buildPrinterUpdatePayload, describePrinterEndpoint } = await import("../src/scripts/printer-form");
		const fd = new FormData();
		fd.set("display_name", "Core One Updated");
		fd.set("manufacturer", "Prusa Research");
		fd.set("model_key", "prusa-core-one+");
		fd.set("build_width_mm", "250");
		fd.set("build_depth_mm", "220");
		fd.set("build_height_mm", "270");
		fd.set("provider", "prusa_link");
		fd.set("transport", "direct");
		fd.set("base_url", "http://172.20.10.42");
		fd.set("api_key", "");
		fd.set("loaded_material", "PETG");
		fd.set("loaded_color", "Orange");
		fd.set("camera_stream_url", "");
		fd.set("enabled", "on");
		const payload = buildPrinterUpdatePayload(fd);
		expect(payload.display_name).toBe("Core One Updated");
		expect(payload.build_width_mm).toBe(250);
		expect(payload.loaded_material).toBe("PETG");
		expect(payload.loaded_color).toBe("Orange");
		expect(payload.connection.config).toEqual({ base_url: "http://172.20.10.42", auth_type: "api_key" });
		expect(payload.connection.credentials).toEqual({});
		expect(payload.connection.preserve_credentials).toBe(true);
		expect(payload.connection.enabled).toBe(true);
		fd.delete("enabled");
		expect(buildPrinterUpdatePayload(fd).connection.enabled).toBe(false);
		expect(describePrinterEndpoint(payload.connection)).toBe("http://172.20.10.42");
		expect(describePrinterEndpoint({ provider: "bambu", config: { mode: "cloud", region: "us", serial: "01P" } })).toBe("Cloud (us) · 01P");
	});

	test("renderPrinterCard shows loaded filament when set and omits the row when unset", async () => {
		const { renderPrinterCard } = await import("../src/scripts/public-queue");
		const withFilament = renderPrinterCard({
			id: "one",
			name: "Core ONE",
			manufacturer: "Prusa Research",
			bed_x_mm: 250,
			bed_y_mm: 220,
			bed_z_mm: 270,
			loaded_material: "PLA",
			loaded_color: "Black",
			status: "available",
		});
		expect(withFilament).toContain("Loaded filament");
		expect(withFilament).toContain("PLA Black");

		const withoutFilament = renderPrinterCard({
			id: "two",
			name: "Core TWO",
			manufacturer: "Prusa Research",
			bed_x_mm: 250,
			bed_y_mm: 220,
			bed_z_mm: 270,
			loaded_material: null,
			loaded_color: "   ",
			status: "available",
		});
		expect(withoutFilament).toContain("Build volume");
		expect(withoutFilament).not.toContain("Loaded filament");
	});
});
