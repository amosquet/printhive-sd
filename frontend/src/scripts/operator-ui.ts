export { escapeHtml } from "./html";

export interface PrinterProgressInput {
	state?: string | null;
	needs_bed_clearance?: boolean | null;
	progress_pct?: unknown;
	telemetry?: Record<string, unknown> | null;
}

export function printerProgressPercent(printer: PrinterProgressInput): number | null {
	if (printer.state !== "printing") return null;
	const raw = printer.progress_pct ?? printer.telemetry?.progress_pct ?? printer.telemetry?.progress;
	if (typeof raw !== "number" || !Number.isFinite(raw)) return null;
	return Math.max(0, Math.min(100, Math.round(raw)));
}

export function printerTransferPercent(printer: PrinterProgressInput): number | null {
	if (printer.state === "printing") return null;
	const rawObj = printer.telemetry?.raw as Record<string, unknown> | undefined;
	const transfer = (rawObj?.transfer ?? printer.telemetry?.transfer) as Record<string, unknown> | undefined;
	const raw = transfer?.progress;
	if (typeof raw !== "number" || !Number.isFinite(raw)) return null;
	const pct = raw <= 1 ? raw * 100 : raw;
	return Math.max(0, Math.min(100, Math.round(pct)));
}

export function printerStateLabel(printer: PrinterProgressInput): string {
	const progress = printerProgressPercent(printer);
	if (progress !== null) return `Printing · ${progress}%`;
	const transfer = printerTransferPercent(printer);
	if (transfer !== null) return `Transferring · ${transfer}%`;
	if (printer.needs_bed_clearance && printer.state !== "printing" && printer.state !== "dispatch_pending") {
		return "Needs bed clear";
	}
	return (printer.state ?? "unknown").replaceAll("_", " ");
}

export const FAILURE_REASONS = [
	{ id: "bed_adhesion", label: "Bed adhesion / warping" },
	{ id: "filament", label: "Filament ran out" },
	{ id: "model", label: "Problem with the model" },
	{ id: "other", label: "Other issue" },
] as const;

export function failureReasonLabel(outcome: string | null | undefined): string {
	const match = FAILURE_REASONS.find((item) => item.id === outcome);
	return match ? match.label : (outcome ?? "Failed").replaceAll("_", " ");
}
