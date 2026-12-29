import { escapeHtml as esc } from './html';
import { getConfiguredApiBase, resolveApiBase } from './operator-api-base';

interface PublicPrintingJob {
	id: string;
	title: string;
	printer: string;
	material: string;
	color: string;
	profile_name: string;
	progress: number;
	duration_s: number | null;
	started_at: string | null;
}

interface PublicQueuedJob {
	id: string;
	title: string;
	printer: string;
	material: string;
	color: string;
	profile_name: string;
	est_duration_seconds: number | null;
	queue_state: string;
	created_at: string | null;
}

interface PublicPrinter {
	id: string;
	name: string;
	model_key?: string;
	manufacturer: string;
	bed_x_mm?: number;
	bed_y_mm?: number;
	bed_z_mm?: number;
	loaded_material?: string | null;
	loaded_color?: string | null;
	status: string;
}

interface PublicQueuePayload {
	printing?: PublicPrintingJob[];
	queued?: PublicQueuedJob[];
	printers?: PublicPrinter[];
}

function formatDuration(seconds: number | null | undefined): string {
	if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds <= 0) return '';
	const totalMinutes = Math.max(1, Math.round(seconds / 60));
	const hours = Math.floor(totalMinutes / 60);
	const mins = totalMinutes % 60;
	if (!hours) return `${totalMinutes} min`;
	return mins ? `${hours} h ${mins} m` : `${hours} h`;
}

function formatEstReady(startedAt: string | null, durationS: number | null): string {
	if (!startedAt || typeof durationS !== 'number' || durationS <= 0) return '';
	const startMs = Date.parse(startedAt);
	if (!Number.isFinite(startMs)) return '';
	const ready = new Date(startMs + durationS * 1000);
	let h = ready.getHours() % 12;
	if (h === 0) h = 12;
	const ampm = ready.getHours() >= 12 ? 'PM' : 'AM';
	return `Est. ready ~${h}:${String(ready.getMinutes()).padStart(2, '0')} ${ampm}`;
}

function queueBadge(state: string): { cls: string; label: string } {
	if (state === 'slicing') return { cls: 'badge-amber', label: 'Slicing' };
	if (state === 'dispatch_pending') return { cls: 'badge-green', label: 'Starting soon' };
	if (state === 'ready') return { cls: 'badge-green', label: 'Ready to print' };
	return { cls: 'badge-gray', label: 'Queued' };
}

function printerBadge(status: string): { cls: string; label: string } {
	if (status === 'available') return { cls: 'badge-green', label: '● Available' };
	if (status === 'printing') return { cls: 'badge-amber', label: '● Printing' };
	if (status === 'dispatch_pending') return { cls: 'badge-amber', label: '● Starting' };
	if (status === 'finished_needs_clearing') return { cls: 'badge-amber', label: '● Clearing plate' };
	if (status === 'held') return { cls: 'badge-amber', label: '● Held' };
	if (status === 'maintenance') return { cls: 'badge-gray', label: '● Maintenance' };
	if (status === 'error') return { cls: 'badge-gray', label: '● Error' };
	return { cls: 'badge-gray', label: '● Offline' };
}

export function renderPrinterCard(printer: PublicPrinter): string {
	const badge = printerBadge(printer.status);
	const hasVolume =
		typeof printer.bed_x_mm === 'number' &&
		typeof printer.bed_y_mm === 'number' &&
		typeof printer.bed_z_mm === 'number';
	const volume = hasVolume
		? `${Math.round(printer.bed_x_mm!)} × ${Math.round(printer.bed_y_mm!)} × ${Math.round(printer.bed_z_mm!)} mm`
		: '—';
	const filament = [printer.loaded_material, printer.loaded_color]
		.map((part) => (typeof part === 'string' ? part.trim() : ''))
		.filter(Boolean)
		.join(' ');
	return `<article class="printer-card">
  <div class="printer-top">
    <div>
      <p class="printer-lab">${esc(printer.manufacturer)}</p>
      <h3 class="printer-name">${esc(printer.name)}</h3>
    </div>
    <span class="badge ${badge.cls}">${esc(badge.label)}</span>
  </div>
  <dl class="printer-specs">
    <div><dt>Build volume</dt><dd>${esc(volume)}</dd></div>
    ${filament ? `<div><dt>Loaded filament</dt><dd>${esc(filament)}</dd></div>` : ''}
  </dl>
</article>`;
}

function renderPrinters(printers: PublicPrinter[]): void {
	const grid = document.querySelector<HTMLElement>('#printers .printer-grid');
	if (!grid) return;
	if (!printers.length) {
		grid.innerHTML = `<article class="printer-card"><p class="job-title">No printers configured</p><p class="job-meta">Operators can add printers from the Operator Dashboard.</p></article>`;
		return;
	}
	grid.innerHTML = printers.map(renderPrinterCard).join('');
}

function renderPublicQueue(data: PublicQueuePayload): void {
	const root = document.getElementById('queue-main');
	if (!root) return;

	const printing = Array.isArray(data.printing) ? data.printing : [];
	const queued = Array.isArray(data.queued) ? data.queued : [];

	const printingHtml = printing.length
		? printing
				.map((job) => {
					const pct = Math.max(0, Math.min(100, Math.round(job.progress ?? 0)));
					const est = formatEstReady(job.started_at, job.duration_s);
					const meta = [job.printer, `${job.material} ${job.color}`, `${job.profile_name} profile`, est]
						.filter(Boolean)
						.join(' · ');
					return `<div class="job-row">
  <div class="job-badges"><span class="badge badge-amber">Printing</span></div>
  <div class="job-info">
    <p class="job-title">${esc(job.title)}</p>
    <p class="job-meta">${esc(meta)}</p>
  </div>
  <div class="job-side">
    <div class="job-progress">
      <div class="progress-track" role="img" aria-label="${pct}% complete"><span style="width:${pct}%"></span></div>
      <span class="job-pct">${pct}%</span>
    </div>
  </div>
</div>`;
				})
				.join('')
		: `<div class="job-row"><div class="job-info">
  <p class="job-title">Nothing printing right now</p>
  <p class="job-meta">Printers are idle and ready for the next job.</p>
</div></div>`;

	const queuedHtml = queued.length
		? queued
				.map((job) => {
					const badge = queueBadge(job.queue_state);
					const dur = formatDuration(job.est_duration_seconds);
					const meta = [job.printer, `${job.material} ${job.color}`, `${job.profile_name} profile`, dur ? `Est. ${dur}` : '']
						.filter(Boolean)
						.join(' · ');
					return `<div class="job-row">
  <div class="job-badges"><span class="badge ${badge.cls}">${esc(badge.label)}</span></div>
  <div class="job-info">
    <p class="job-title">${esc(job.title)}</p>
    <p class="job-meta">${esc(meta)}</p>
  </div>
</div>`;
				})
				.join('')
		: `<div class="job-row"><div class="job-info">
  <p class="job-title">Queue is empty</p>
  <p class="job-meta">Submit a print and it will appear here.</p>
</div></div>`;

	root.innerHTML = `<section class="queue-section" aria-label="Currently printing">
  <div class="section-head"><h2>Printing</h2><span class="count-chip">${printing.length}</span></div>
  <div class="job-list">${printingHtml}</div>
</section>
<section class="queue-section" aria-label="Queued prints">
  <div class="section-head"><h2>Queued</h2><span class="count-chip">${queued.length}</span></div>
  <div class="job-list">${queuedHtml}</div>
</section>
<p class="queue-note">Updates every 15 seconds.</p>`;

	if (Array.isArray(data.printers)) {
		renderPrinters(data.printers);
	}
}

let pollInFlight = false;
let pollTimer: number | null = null;

function getPublicApiBase(): string {
	const hostname = typeof window !== 'undefined' ? window.location.hostname : 'localhost';
	return resolveApiBase(getConfiguredApiBase(), hostname);
}

async function refreshPublicQueue(): Promise<void> {
	if (pollInFlight) return;
	pollInFlight = true;
	try {
		const apiBase = getPublicApiBase();
		const res = await fetch(`${apiBase}/api/queue`, { cache: 'no-store' });
		if (!res.ok) return;
		const payload = (await res.json()) as PublicQueuePayload;
		renderPublicQueue(payload);
	} catch {
		/* Keep current queue view if backend is unreachable. */
	} finally {
		pollInFlight = false;
	}
}

function stopPublicPolling(): void {
	if (pollTimer !== null) {
		window.clearInterval(pollTimer);
		pollTimer = null;
	}
}

function startPublicPolling(): void {
	stopPublicPolling();
	if (document.hidden) return;
	pollTimer = window.setInterval(() => {
		if (!document.hidden) void refreshPublicQueue();
	}, 15_000);
}

if (typeof document !== 'undefined' && document.getElementById('queue-main') && !document.getElementById('my-print')) {
	if (!document.hidden) {
		void refreshPublicQueue();
		startPublicPolling();
	}
	document.addEventListener('visibilitychange', () => {
		if (document.hidden) {
			stopPublicPolling();
		} else {
			void refreshPublicQueue();
			startPublicPolling();
		}
	});
	window.addEventListener('pagehide', stopPublicPolling);
	window.addEventListener('pageshow', (event) => {
		if (event.persisted && !document.hidden) {
			void refreshPublicQueue();
			startPublicPolling();
		}
	});
}
