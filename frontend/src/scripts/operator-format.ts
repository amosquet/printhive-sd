/** Pure formatting/summary helpers for the operator UI (unit-tested). */

export interface UpcomingJob {
	started_at?: string | null;
	duration_s?: number | null;
	status?: string | null;
	[key: string]: unknown;
}

export interface ShiftWindow {
	starts_at?: string | null;
	ends_at?: string | null;
}

export interface PlatePart {
	title?: string | null;
	email?: string | null;
	material?: string | null;
	color?: string | null;
}

/** Milliseconds until a job finishes; +Infinity when unknown so known ETAs sort first. */
export function etaMs(job: UpcomingJob): number {
	const started = job.started_at ? new Date(job.started_at).getTime() : NaN;
	if (!Number.isFinite(started)) return Number.POSITIVE_INFINITY;
	return started + (job.duration_s ?? 0) * 1000;
}

/** "~4:55 PM" style label for a job that started at startedAt and lasts durationS. */
export function estReadyLabel(startedAt: string | null | undefined, durationS: number | null | undefined, now: number = Date.now()): string {
	const base = startedAt ? new Date(startedAt).getTime() : NaN;
	const start = Number.isFinite(base) ? base : now;
	const ready = new Date(start + (durationS ?? 0) * 1000);
	return `~${formatTimeLabel(ready.toISOString())}`;
}

export function formatTimeLabel(iso: string | null | undefined): string {
	if (!iso) return "—";
	const date = new Date(iso);
	if (Number.isNaN(date.getTime())) return "—";
	return new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(date);
}

/** "5 s ago" / "3 min ago" from an ISO timestamp relative to server time. */
export function secondsAgo(iso: string | null | undefined, serverIso: string | null | undefined, now: number = Date.now()): string | null {
	const ref = serverIso ? new Date(serverIso).getTime() : now;
	if (!iso) return null;
	const at = new Date(iso).getTime();
	if (Number.isNaN(at) || Number.isNaN(ref)) return null;
	const diff = Math.round((ref - at) / 1000);
	if (diff < 0) return null;
	return diff < 60 ? `${diff} s ago` : `${Math.round(diff / 60)} min ago`;
}

/** "staffed 2:00 PM–6:00 PM" for a shift window. */
export function shiftLabel(shift: ShiftWindow | null | undefined): string {
	if (!shift?.starts_at || !shift?.ends_at) return "";
	return `staffed ${formatTimeLabel(shift.starts_at)}–${formatTimeLabel(shift.ends_at)}`;
}

/** Shift-fit note for a next job: does it finish before the shift ends? */
export function shiftNote(durationS: number | null | undefined, shift: ShiftWindow | null | undefined, now: number = Date.now()): string {
	if (!shift?.ends_at || !durationS) return "";
	const ready = now + durationS * 1000;
	const ends = new Date(shift.ends_at).getTime();
	if (Number.isNaN(ready) || Number.isNaN(ends)) return "";
	return ready <= ends
		? ` · finishes before the ${formatTimeLabel(shift.ends_at)} shift ends (FR-10)`
		: " · runs past this shift into the overnight window (FR-10)";
}

/** "Shared plate: Phone stand (pete@purdue.edu) + Cable clip ×2 (lee@purdue.edu) · PLA black" */
export function plateSummary(parts: PlatePart[] | null | undefined): string {
	if (!parts?.length) return "";
	const items = parts.map((p) => `${p.title ?? ""} (${p.email ?? ""})`).join(" + ");
	const first = parts[0]!;
	return `Shared plate: ${items} · ${first.material ?? ""} ${first.color ?? ""}`;
}
