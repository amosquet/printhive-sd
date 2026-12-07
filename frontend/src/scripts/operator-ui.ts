export interface PrinterProgressInput {
	state?: string | null;
	progress_pct?: unknown;
	telemetry?: Record<string, unknown> | null;
}

export function escapeHtml(value: unknown): string {
	return String(value ?? "").replace(
		/[&<>'"]/g,
		(c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" })[c]!,
	);
}

export function printerProgressPercent(printer: PrinterProgressInput): number | null {
	if (printer.state !== "printing") return null;
	const raw = printer.progress_pct ?? printer.telemetry?.progress_pct ?? printer.telemetry?.progress;
	if (typeof raw !== "number" || !Number.isFinite(raw)) return null;
	return Math.max(0, Math.min(100, Math.round(raw)));
}

export function printerStateLabel(printer: PrinterProgressInput): string {
	const progress = printerProgressPercent(printer);
	if (progress !== null) return `Printing · ${progress}%`;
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
