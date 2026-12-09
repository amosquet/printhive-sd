export interface PrinterConnectionPayload {
	provider: string;
	transport: string;
	config: Record<string, unknown>;
	credentials: Record<string, unknown>;
	enabled: boolean;
	preserve_credentials?: boolean;
}

export interface PrinterCreatePayload {
	id: string | null;
	display_name: string;
	manufacturer: string;
	model_key: string;
	loaded_material?: string | null;
	loaded_color?: string | null;
	camera_stream_url: string | null;
	connection: PrinterConnectionPayload;
}

export interface PrinterUpdatePayload {
	display_name: string;
	manufacturer: string;
	model_key: string;
	build_width_mm?: number;
	build_depth_mm?: number;
	build_height_mm?: number;
	loaded_material?: string | null;
	loaded_color?: string | null;
	camera_stream_url: string | null;
	connection: PrinterConnectionPayload;
}

function field(fd: FormData, name: string): string {
	return String(fd.get(name) ?? "").trim();
}

/**
 * Map the add-printer form fields to the POST /api/operator/printers payload,
 * switching provider-specific fields and normalizing provider/transport pairs.
 */
export function buildPrinterPayload(fd: FormData): PrinterCreatePayload {
	const provider = field(fd, "provider") || "prusa_link";
	const transport = field(fd, "transport") || "direct";
	const config: Record<string, unknown> = {};
	const credentials: Record<string, unknown> = {};
	let effectiveProvider = provider;
	let effectiveTransport = transport;
	if (provider === "prusa_link" || provider === "klipper") {
		const baseUrl = field(fd, "base_url");
		const apiKey = field(fd, "api_key");
		if (baseUrl) config.base_url = baseUrl;
		config.auth_type = apiKey ? "api_key" : provider === "klipper" ? "none" : "api_key";
		if (apiKey) credentials.api_key = apiKey;
	} else if (provider === "prusa_connect") {
		const connectPrinterId = field(fd, "connect_printer_id");
		const clientId = field(fd, "client_id");
		const clientSecret = field(fd, "client_secret");
		if (connectPrinterId) config.connect_printer_id = connectPrinterId;
		if (clientId) credentials.client_id = clientId;
		if (clientSecret) credentials.client_secret = clientSecret;
	} else if (provider === "bambu") {
		const host = field(fd, "host");
		const serial = field(fd, "serial");
		const accessCode = field(fd, "access_code");
		config.mode = "lan";
		if (host) config.host = host;
		if (serial) config.serial = serial;
		if (accessCode) credentials.access_code = accessCode;
	} else if (provider === "bambu_cloud") {
		effectiveProvider = "bambu";
		effectiveTransport = "direct";
		const region = field(fd, "cloud_region") || "us";
		const serial = field(fd, "cloud_serial");
		const uid = field(fd, "cloud_uid");
		const accessToken = field(fd, "cloud_access_token");
		config.mode = "cloud";
		config.region = region;
		if (serial) config.serial = serial;
		if (uid) credentials.uid = uid;
		if (accessToken) credentials.access_token = accessToken;
	}
	const rawId = field(fd, "id");
	const loadedMaterial = field(fd, "loaded_material");
	const loadedColor = field(fd, "loaded_color");
	const cameraUrl = field(fd, "camera_stream_url");
	return {
		id: rawId || null,
		display_name: field(fd, "display_name"),
		manufacturer: field(fd, "manufacturer"),
		model_key: field(fd, "model_key") || "custom",
		loaded_material: loadedMaterial || null,
		loaded_color: loadedColor || null,
		camera_stream_url: cameraUrl || null,
		connection: {
			provider: effectiveProvider,
			transport: effectiveTransport,
			config,
			credentials,
			enabled: true,
		},
	};
}

function optionalPositive(fd: FormData, name: string): number | undefined {
	const raw = field(fd, name);
	if (!raw) return undefined;
	const parsed = Number(raw);
	return Number.isFinite(parsed) && parsed > 0 ? parsed : undefined;
}

/**
 * Build the PATCH /api/operator/printers/{id} payload, preserving existing
 * credentials when secret inputs are left blank during an IP or setting edit.
 */
export function buildPrinterUpdatePayload(fd: FormData): PrinterUpdatePayload {
	const base = buildPrinterPayload(fd);
	const enabled = fd.get("enabled") === null ? true : fd.get("enabled") === "on" || fd.get("enabled") === "true";
	return {
		display_name: base.display_name,
		manufacturer: base.manufacturer,
		model_key: base.model_key,
		build_width_mm: optionalPositive(fd, "build_width_mm"),
		build_depth_mm: optionalPositive(fd, "build_depth_mm"),
		build_height_mm: optionalPositive(fd, "build_height_mm"),
		loaded_material: base.loaded_material ?? null,
		loaded_color: base.loaded_color ?? null,
		camera_stream_url: base.camera_stream_url,
		connection: {
			...base.connection,
			enabled,
			preserve_credentials: true,
		},
	};
}

export function describePrinterEndpoint(connection?: {
	provider?: string;
	config?: Record<string, unknown>;
} | null): string {
	const cfg = connection?.config ?? {};
	if (typeof cfg.base_url === "string" && cfg.base_url) return cfg.base_url;
	if (typeof cfg.host === "string" && cfg.host) return cfg.host;
	if (typeof cfg.connect_printer_id === "string" && cfg.connect_printer_id) {
		return `Connect ${cfg.connect_printer_id}`;
	}
	if (cfg.mode === "cloud" && typeof cfg.serial === "string" && cfg.serial) {
		return `Cloud (${String(cfg.region ?? "us")}) · ${cfg.serial}`;
	}
	return "";
}

export interface CameraBadge {
	text: string;
	offline: boolean;
	emptyText: string | null;
}

/**
 * Map a camera snapshot poll outcome to the badge/empty-state shown in the UI.
 */
export function cameraBadgeFor(status: number | null, frameSize = 0, imageVisible = false): CameraBadge {
	if (status === 200 && frameSize > 0) {
		return { text: "● LIVE", offline: false, emptyText: null };
	}
	if (status === 204) {
		return { text: "NO FEED", offline: true, emptyText: "No camera feed configured" };
	}
	return {
		text: "OFFLINE",
		offline: true,
		emptyText: imageVisible ? null : "Camera unreachable",
	};
}
