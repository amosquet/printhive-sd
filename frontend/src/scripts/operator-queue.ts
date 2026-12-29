import { escapeHtml } from "./html";
import { api, apiModelBlob, formatTime } from "./operator-api";
import { estReadyLabel } from "./operator-format";
import { PrintPreview } from "./print-preview";
import { formatPrintTime } from "./preview-profile";
import {
  PROFILES,
  UNIT_SCALES,
  applySwatchAppearance,
  formatColorLabel,
  previewColor,
  type ModelUnits,
} from "./print-settings";
import { estimateFilament } from "./filament-estimate";
import { formatMiB } from "./file-validation.js";

export type QueueFilter = "all" | "printing" | "queued" | "pending_approval";

export interface QueueSliceInfo {
  printer_model_key: string;
  status: string;
  duration_s: number | null;
  filament_mm: number | null;
  error?: string | null;
  updated_at?: string;
}

export interface QueueBatchInfo {
  batch_id: string;
  batch_state: string;
  printer_id: string | null;
  printer_name: string | null;
  started_at: string | null;
  duration_s: number | null;
}

export interface QueuePart {
  id: string;
  submission_id: string;
  position: number;
  filename: string;
  file_size_bytes: number;
  profile: "draft" | "standard" | "high_strength";
  material: string;
  color: string;
  color_code: string;
  supports: "operator" | "none" | "tree" | "normal";
  support_angle: number | null;
  infill_percent?: number | null;
  units: ModelUnits;
  scale_percent: number;
  copies: number;
  mirror: boolean;
  rotation: number[];
  bbox_x_mm: number | null;
  bbox_y_mm: number | null;
  bbox_z_mm: number | null;
  lifecycle_status: string;
  model_url: string;
  slice_summary: {
    printer_model_key: string;
    duration_s: number | null;
    filament_mm: number | null;
  } | null;
  slices?: QueueSliceInfo[];
  batch?: QueueBatchInfo | null;
}

export interface QueueItem {
  id: string;
  title: string;
  email: string;
  notes: string;
  status: string;
  priority: number;
  approval_status: "pending" | "approved" | "rejected";
  reviewed_by: string | null;
  reviewed_at: string | null;
  operator_note: string | null;
  created_at: string;
  queue_state: "printing" | "queued" | "pending_approval";
  assigned_printer_id: string | null;
  assigned_printer_name: string | null;
  batch_id: string | null;
  batch_state: string | null;
  started_at: string | null;
  parts: QueuePart[];
}

interface PrinterOption {
  id: string;
  name?: string;
  display_name?: string;
  connection?: { enabled?: boolean } | null;
}

interface MaterialOption {
  name: string;
  colors: Array<{ name: string; code: string }>;
}

const IDENTITY_ROTATION = [1, 0, 0, 0, 1, 0, 0, 0, 1];
let activeQueuePreview: PrintPreview | null = null;
let queuePagehideBound = false;

export function formatQueueStateBadge(item: Pick<QueueItem, "queue_state" | "status">): {
  label: string;
  tone: string;
} {
  if (item.queue_state === "printing") {
    return { label: "printing", tone: "" };
  }
  if (item.queue_state === "pending_approval") {
    return { label: "awaiting approval", tone: "amber" };
  }
  return { label: item.status.replaceAll("_", " "), tone: "" };
}

export function formatPartDimensions(part: Pick<QueuePart, "bbox_x_mm" | "bbox_y_mm" | "bbox_z_mm">): string {
  if (
    typeof part.bbox_x_mm === "number" &&
    typeof part.bbox_y_mm === "number" &&
    typeof part.bbox_z_mm === "number"
  ) {
    return `${part.bbox_x_mm.toFixed(1)} × ${part.bbox_y_mm.toFixed(1)} × ${part.bbox_z_mm.toFixed(1)} mm`;
  }
  return "Calculated on slice";
}

export function filterQueueItems(items: QueueItem[], query: string): QueueItem[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return items;
  return items.filter((item) => {
    if (item.title.toLowerCase().includes(needle)) return true;
    if (item.email.toLowerCase().includes(needle)) return true;
    if ((item.assigned_printer_name ?? "").toLowerCase().includes(needle)) return true;
    return item.parts.some(
      (part) =>
        part.filename.toLowerCase().includes(needle) ||
        part.material.toLowerCase().includes(needle) ||
        part.color.toLowerCase().includes(needle),
    );
  });
}

export async function initOperatorQueuePage() {
  let currentFilter: QueueFilter = "all";
  let searchQuery = "";
  let items: QueueItem[] = [];
  let materials: MaterialOption[] = [];
  let selectedId: string | null = new URLSearchParams(window.location.search).get("id");
  let selectedPartIndex = 0;
  const fileCache = new Map<string, File>();
  let preview: PrintPreview | null = null;
  let busy = false;

  if (!queuePagehideBound) {
    queuePagehideBound = true;
    window.addEventListener("pagehide", (event) => {
      if (!event.persisted) {
        activeQueuePreview?.dispose();
        activeQueuePreview = null;
      }
    });
  }

  const listEl = document.querySelector<HTMLElement>("#queue-list")!;
  const searchInput = document.querySelector<HTMLInputElement>("#queue-search")!;
  const forceDispatchBtn = document.querySelector<HTMLButtonElement>("#queue-force-dispatch-btn")!;
  const refreshBtn = document.querySelector<HTMLButtonElement>("#queue-refresh-btn")!;
  const emptyEl = document.querySelector<HTMLElement>("#queue-empty")!;
  const workbenchEl = document.querySelector<HTMLElement>("#queue-workbench")!;
  const partSelectorEl = document.querySelector<HTMLElement>("#part-selector")!;
  const detailDl = document.querySelector<HTMLElement>("#queue-detail-dl")!;
  const slicesListEl = document.querySelector<HTMLElement>("#queue-slices-list")!;
  const autoBatchNote = document.querySelector<HTMLElement>("#q-auto-batch-note")!;
  const screenLink = document.querySelector<HTMLAnchorElement>("#q-screen-link")!;
  const watchLink = document.querySelector<HTMLAnchorElement>("#q-watch-link")!;
  const cancelBtn = document.querySelector<HTMLButtonElement>("#q-cancel-btn")!;
  const feedbackEl = document.querySelector<HTMLElement>("#q-action-feedback")!;

  function filteredItems(): QueueItem[] {
    return filterQueueItems(items, searchQuery);
  }

  function activeItem(): QueueItem | null {
    const visible = filteredItems();
    return visible.find((item) => item.id === selectedId) ?? items.find((item) => item.id === selectedId) ?? null;
  }

  function activePart(): QueuePart | null {
    const item = activeItem();
    if (!item || !item.parts.length) return null;
    return item.parts[selectedPartIndex] ?? item.parts[0] ?? null;
  }

  function resolveHexColor(materialName: string, colorName: string): string {
    const mat = materials.find((m) => m.name.toLowerCase() === materialName.toLowerCase());
    const col = mat?.colors.find((c) => c.name.toLowerCase() === colorName.toLowerCase());
    return col?.code ?? previewColor(colorName);
  }

  function ensurePreview(): PrintPreview {
    if (preview) return preview;
    const root = document.querySelector<HTMLElement>("#preview-root")!;
    preview = new PrintPreview(root, {
      onRotationChange: () => undefined,
      onUseMeters: () => undefined,
      onStateChange: () => {
        const part = activePart();
        if (part) updateSummaryCard(part);
      },
    });
    activeQueuePreview = preview;
    return preview;
  }

  function updateSummaryCard(part: QueuePart) {
    const profile = PROFILES.find((p) => p.id === part.profile) ?? PROFILES[1]!;
    const modelState = preview?.currentModel ?? null;
    const supportState = preview?.currentPreview ?? null;
    const estimate = estimateFilament({
      positions: modelState?.positions ?? null,
      sliceFilamentMm: part.slice_summary?.filament_mm,
      material: part.material,
      infill: part.infill_percent ?? profile.infill,
      walls: profile.walls,
      layerHeight: profile.layerHeight,
      supports: part.supports,
      supportSeconds: supportState?.supportSeconds,
      estimatedSeconds: supportState?.estimatedSeconds,
      copies: part.copies,
    });

    document.querySelector<HTMLElement>("#filament-grams")!.textContent =
      estimate.grams > 0 ? `${estimate.grams.toFixed(1)} g` : "Calculating…";
    document.querySelector<HTMLElement>("#filament-meters")!.textContent =
      estimate.meters > 0 ? `${estimate.meters.toFixed(2)} m` : "";
    document.querySelector<HTMLElement>("#filament-source")!.textContent =
      estimate.source === "sliced" ? "From Orca slice" : "Estimated from mesh";

    document.querySelector<HTMLElement>("#summary-material")!.textContent = part.material;
    document.querySelector<HTMLElement>("#summary-profile")!.textContent =
      `${profile.name} · ${profile.layerHeight} mm`;

    const swatch = document.querySelector<HTMLElement>("#summary-color-swatch")!;
    applySwatchAppearance(swatch, part.color, part.color_code || resolveHexColor(part.material, part.color));
    document.querySelector<HTMLElement>("#summary-color-name")!.textContent = formatColorLabel(part.color);
    document.querySelector<HTMLElement>("#summary-copies")!.textContent =
      `${part.copies} ${part.copies === 1 ? "copy" : "copies"}`;
  }

  function syncPreview(part: QueuePart) {
    ensurePreview();
    const profile = PROFILES.find((p) => p.id === part.profile) ?? PROFILES[1]!;
    const file = fileCache.get(part.id) ?? null;
    const hex = part.color_code || resolveHexColor(part.material, part.color);
    preview!.update({
      file,
      rotation: part.rotation,
      mirror: part.mirror,
      scale: ((UNIT_SCALES[part.units] ?? 1) * part.scale_percent) / 100,
      color: hex,
      colorName: part.color,
      copies: part.copies,
      units: part.units,
      infill: part.infill_percent ?? profile.infill,
      walls: profile.walls,
      layerHeight: profile.layerHeight,
      supports: part.supports,
      supportAngle: part.support_angle ?? undefined,
      settingsValid: true,
      readOnly: true,
      disabled: false,
      retainedFiles: file ? [file] : [],
    });
    updateSummaryCard(part);
  }

  function renderPartDetails(item: QueueItem, part: QueuePart) {
    const transformed =
      part.mirror ||
      part.scale_percent !== 100 ||
      part.units !== "mm" ||
      JSON.stringify(part.rotation) !== JSON.stringify(IDENTITY_ROTATION);
    const supportLabel =
      part.support_angle !== null ? `${part.supports} (${part.support_angle}°)` : part.supports;
    const printerSummary = part.batch?.printer_name
      ? `${part.batch.printer_name} (${part.batch.batch_state.replaceAll("_", " ")})`
      : item.assigned_printer_name
        ? `${item.assigned_printer_name}${item.batch_state ? ` (${item.batch_state.replaceAll("_", " ")})` : ""}`
        : "Not assigned to a batch yet";
    const eta =
      item.started_at && (part.batch?.duration_s ?? part.slice_summary?.duration_s)
        ? estReadyLabel(item.started_at, part.batch?.duration_s ?? part.slice_summary?.duration_s)
        : null;

    const rows: Array<[string, string]> = [
      ["File", `${part.filename} (${formatMiB(part.file_size_bytes)})`],
      ["Part status", part.lifecycle_status.replaceAll("_", " ")],
      ["Approval", item.approval_status === "approved" ? `Approved${item.reviewed_by ? ` by ${item.reviewed_by}` : ""}` : "Pending screening"],
      ["Dimensions", formatPartDimensions(part)],
      ["Supports", supportLabel],
      ["Scale / transforms", transformed ? `${part.scale_percent}% · ${part.units}${part.mirror ? " · mirrored" : ""}` : `100% · ${part.units} · default pose`],
      ["Printer", printerSummary],
      ...(eta ? [["Estimated finish", eta] as [string, string]] : []),
      ["Submission ID", item.id],
    ];
    detailDl.innerHTML = rows
      .map(
        ([label, value]) =>
          `<div class="queue-detail-row"><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd></div>`,
      )
      .join("");

    const slices = part.slices ?? [];
    if (!slices.length) {
      slicesListEl.innerHTML = `<p class="operator-muted">Not queued for slicing yet.</p>`;
    } else {
      slicesListEl.innerHTML = slices
        .map((slice) => {
          const duration =
            typeof slice.duration_s === "number" ? formatPrintTime(slice.duration_s) : "—";
          const filament =
            typeof slice.filament_mm === "number"
              ? `${(slice.filament_mm / 1000).toFixed(2)} m`
              : "—";
          const tone =
            slice.status === "failed" ? "danger" : slice.status === "pending" || slice.status === "processing" ? "amber" : "";
          return `<div class="queue-slice-item">
            <div class="queue-slice-top">
              <strong>${escapeHtml(slice.printer_model_key)}</strong>
              <span class="status-pill ${tone}">${escapeHtml(slice.status)}</span>
            </div>
            <div class="queue-slice-meta">${escapeHtml(duration)} · ${escapeHtml(filament)}</div>
            ${slice.error ? `<p class="error-message">${escapeHtml(slice.error)}</p>` : ""}
          </div>`;
        })
        .join("");
    }
  }

  async function renderSelectedItem() {
    const item = activeItem();
    if (!item || !item.parts.length) {
      emptyEl.hidden = false;
      workbenchEl.hidden = true;
      return;
    }
    emptyEl.hidden = true;
    workbenchEl.hidden = false;
    feedbackEl.textContent = "";

    document.querySelector<HTMLElement>("#q-sub-title")!.textContent = item.title;
    const statusPill = document.querySelector<HTMLElement>("#q-status-pill")!;
    const badge = formatQueueStateBadge(item);
    statusPill.textContent = badge.label;
    statusPill.className = `status-pill ${badge.tone}`;

    const priorityTag = item.priority > 0 ? ` · priority ${item.priority}` : "";
    document.querySelector<HTMLElement>("#q-sub-meta")!.textContent =
      `${item.email} · submitted ${formatTime(item.created_at)}${priorityTag}`;

    const notesEl = document.querySelector<HTMLElement>("#q-sub-notes")!;
    const notesParts: string[] = [];
    if (item.notes.trim()) notesParts.push(`Student note: ${item.notes}`);
    if (item.operator_note?.trim()) notesParts.push(`Operator note: ${item.operator_note}`);
    if (notesParts.length) {
      notesEl.textContent = notesParts.join(" · ");
      notesEl.hidden = false;
    } else {
      notesEl.hidden = true;
    }

    if (item.parts.length > 1) {
      partSelectorEl.hidden = false;
      partSelectorEl.innerHTML = item.parts
        .map(
          (p, idx) =>
            `<button type="button" class="button secondary part-pill ${idx === selectedPartIndex ? "active" : ""}" data-part-idx="${idx}">${escapeHtml(p.filename)} (${p.copies}×)</button>`,
        )
        .join("");
      partSelectorEl.querySelectorAll<HTMLButtonElement>("[data-part-idx]").forEach((btn) => {
        btn.addEventListener("click", () => {
          selectedPartIndex = Number(btn.dataset.partIdx || 0);
          void renderSelectedItem();
        });
      });
    } else {
      partSelectorEl.hidden = true;
      partSelectorEl.innerHTML = "";
    }

    const part = activePart()!;
    renderPartDetails(item, part);

    const isAutoQueued =
      item.approval_status === "approved" &&
      item.queue_state !== "printing" &&
      !item.batch_id &&
      !item.assigned_printer_id;
    autoBatchNote.hidden = !isAutoQueued;

    screenLink.href = `/operators/approvals?id=${encodeURIComponent(item.id)}`;
    screenLink.hidden = false;
    screenLink.textContent =
      item.approval_status === "pending" ? "Review & approve →" : "Open in screening →";
    watchLink.hidden = !item.assigned_printer_id;
    const canCancelActive = item.queue_state === "printing" && Boolean(item.assigned_printer_id);
    const canCancelQueued =
      item.queue_state !== "printing" &&
      item.status !== "canceled" &&
      item.status !== "picked_up" &&
      item.status !== "ready";
    cancelBtn.hidden = !(canCancelActive || canCancelQueued);
    cancelBtn.disabled = busy;

    syncPreview(part);

    if (!fileCache.has(part.id)) {
      const loadingEl = document.querySelector<HTMLElement>("#preview-loading");
      if (loadingEl) loadingEl.hidden = false;
      try {
        const blob = await apiModelBlob(part.model_url);
        const file = new File([blob], part.filename, { type: "application/octet-stream" });
        fileCache.set(part.id, file);
        if (activePart()?.id === part.id) {
          syncPreview(part);
        }
      } catch (err) {
        feedbackEl.textContent = err instanceof Error ? err.message : "Could not load 3D model.";
      } finally {
        if (loadingEl) loadingEl.hidden = true;
      }
    }
  }

  function renderList() {
    const visible = filteredItems();
    if (!visible.length) {
      listEl.innerHTML = `<div class="operator-panel"><p class="operator-muted">${searchQuery.trim() ? "No queued prints match your filter." : "No active prints in this queue filter."}</p></div>`;
      return;
    }
    listEl.innerHTML = visible
      .map((item, idx) => {
        const first = item.parts[0];
        const totalCopies = item.parts.reduce((acc, p) => acc + p.copies, 0);
        const selected = item.id === selectedId;
        const badge = formatQueueStateBadge(item);
        const printerOrSlices = item.assigned_printer_name
          ? item.assigned_printer_name
          : first?.slice_summary?.duration_s
            ? formatPrintTime(first.slice_summary.duration_s)
            : badge.label;
        return `<button type="button" class="approval-card ${selected ? "selected" : ""}" data-sub-id="${escapeHtml(item.id)}">
          <div class="approval-card-top">
            <strong>#${idx + 1} · ${escapeHtml(item.title)}</strong>
            <span class="status-pill ${badge.tone}">${escapeHtml(badge.label)}</span>
          </div>
          <p class="operator-muted">${escapeHtml(item.email)}</p>
          <div class="approval-card-meta">
            <span>${item.parts.length} part${item.parts.length === 1 ? "" : "s"} · ${totalCopies}×${first ? ` · ${escapeHtml(first.material)} ${escapeHtml(first.color)}` : ""}</span>
            <span>${escapeHtml(printerOrSlices)}</span>
          </div>
        </button>`;
      })
      .join("");

    listEl.querySelectorAll<HTMLButtonElement>("[data-sub-id]").forEach((btn) => {
      btn.addEventListener("click", () => {
        selectedId = btn.dataset.subId ?? null;
        selectedPartIndex = 0;
        const url = new URL(window.location.href);
        if (selectedId) url.searchParams.set("id", selectedId);
        window.history.replaceState({}, "", url.toString());
        renderList();
        void renderSelectedItem();
      });
    });
  }

  async function refreshQueue() {
    const data = await api(`/api/operator/queue?status=${currentFilter}`);
    items = data.items ?? [];
    materials = data.materials ?? [];

    const counts = data.counts ?? { all: 0, printing: 0, queued: 0, pending_approval: 0 };
    document.querySelector<HTMLElement>("#q-count-all")!.textContent = String(counts.all ?? 0);
    document.querySelector<HTMLElement>("#q-count-printing")!.textContent = String(counts.printing ?? 0);
    document.querySelector<HTMLElement>("#q-count-queued")!.textContent = String(counts.queued ?? 0);
    document.querySelector<HTMLElement>("#q-count-pending")!.textContent = String(counts.pending_approval ?? 0);

    const visible = filteredItems();
    if (!visible.some((item) => item.id === selectedId)) {
      selectedId = visible[0]?.id ?? null;
      selectedPartIndex = 0;
    }
    renderList();
    await renderSelectedItem();
  }

  searchInput.addEventListener("input", () => {
    searchQuery = searchInput.value;
    const visible = filteredItems();
    if (!visible.some((item) => item.id === selectedId)) {
      selectedId = visible[0]?.id ?? null;
      selectedPartIndex = 0;
    }
    renderList();
    void renderSelectedItem();
  });

  forceDispatchBtn.addEventListener("click", async () => {
    if (busy) return;
    busy = true;
    forceDispatchBtn.disabled = true;
    feedbackEl.textContent = "Batching & dispatching to idle printers…";
    try {
      const res = await api("/api/operator/queue/schedule", { method: "POST" });
      const count = Array.isArray(res.dispatched) ? res.dispatched.length : 0;
      feedbackEl.textContent =
        count > 0
          ? `Dispatched ${count} batch${count === 1 ? "" : "es"} to available printer${count === 1 ? "" : "s"}.`
          : "No idle printers or compatible queued prints to dispatch.";
      await refreshQueue();
    } catch (err) {
      feedbackEl.textContent = err instanceof Error ? err.message : "Force dispatch failed.";
    } finally {
      busy = false;
      forceDispatchBtn.disabled = false;
    }
  });

  refreshBtn.addEventListener("click", () => {
    void refreshQueue();
  });

  document.querySelectorAll<HTMLButtonElement>(".filter-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      const next = tab.dataset.filter as QueueFilter;
      if (!next || next === currentFilter) return;
      currentFilter = next;
      document.querySelectorAll<HTMLButtonElement>(".filter-tab").forEach((t) => {
        const active = t === tab;
        t.classList.toggle("active", active);
        t.setAttribute("aria-pressed", active ? "true" : "false");
      });
      void refreshQueue();
    });
  });

  cancelBtn.addEventListener("click", async () => {
    const item = activeItem();
    if (!item || busy) return;
    const isActivePrint = item.queue_state === "printing" && Boolean(item.assigned_printer_id);
    const promptMsg = isActivePrint
      ? `Cancel “${item.title}” on ${item.assigned_printer_name || item.assigned_printer_id}? Reason (optional):`
      : `Remove “${item.title}” from the queue? Reason (optional):`;
    const reason = prompt(promptMsg, "Canceled by operator");
    if (reason === null) return;
    busy = true;
    cancelBtn.disabled = true;
    feedbackEl.textContent = isActivePrint ? "Canceling active print…" : "Removing from queue…";
    try {
      const endpoint = isActivePrint
        ? `/api/operator/printers/${encodeURIComponent(item.assigned_printer_id!)}/cancel`
        : `/api/operator/queue/${encodeURIComponent(item.id)}/cancel`;
      await api(endpoint, {
        method: "POST",
        body: JSON.stringify({ reason: reason.trim() || null }),
      });
      feedbackEl.textContent = isActivePrint ? "Print canceled." : "Removed from queue.";
      await refreshQueue();
    } catch (err) {
      feedbackEl.textContent = err instanceof Error ? err.message : "Could not cancel print.";
    } finally {
      busy = false;
      cancelBtn.disabled = false;
    }
  });

  await refreshQueue();
}
