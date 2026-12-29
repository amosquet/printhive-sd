import { escapeHtml } from "./html";
import { api, apiModelBlob, formatTime } from "./operator-api";
import { PrintPreview } from "./print-preview";
import {
  PROFILES,
  RANDOM_COLOR,
  UNIT_SCALES,
  applySwatchAppearance,
  formatColorLabel,
  isRandomColor,
  previewColor,
  type ModelUnits,
} from "./print-settings";
import { estimateFilament } from "./filament-estimate";

interface SliceSummary {
  printer_model_key: string;
  duration_s: number | null;
  filament_mm: number | null;
}

interface ApprovalPart {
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
  infill_percent: number | null;
  units: ModelUnits;
  scale_percent: number;
  copies: number;
  mirror: boolean;
  rotation: number[];
  model_url: string;
  slice_summary: SliceSummary | null;
}

interface ApprovalSubmission {
  id: string;
  title: string;
  email: string;
  notes: string;
  status: string;
  approval_status: "pending" | "approved" | "rejected";
  reviewed_by: string | null;
  reviewed_at: string | null;
  rejection_message: string | null;
  operator_note: string | null;
  created_at: string;
  parts: ApprovalPart[];
}

interface MaterialOption {
  id: string;
  name: string;
  is_default: boolean;
  colors: Array<{ id: string; name: string; code: string; is_default: boolean }>;
}

interface PrinterOption {
  id: string;
  name?: string;
  display_name?: string;
  model_key?: string;
  state?: string;
  status?: string;
  connection?: { provider?: string; enabled?: boolean } | null;
}

interface PartDraft {
  rotation: number[];
  mirror: boolean;
  scale_percent: number;
  units: ModelUnits;
  material: string;
  color: string;
  profile: "draft" | "standard" | "high_strength";
  supports: "operator" | "none" | "tree" | "normal";
  support_angle: number | null;
  infill_percent: number | null;
  copies: number;
}

let activeApprovalsPreview: PrintPreview | null = null;
let approvalsPagehideBound = false;

export async function initApprovalsPage() {
  let currentFilter: "pending" | "approved" | "rejected" = "pending";
  let submissions: ApprovalSubmission[] = [];
  let materials: MaterialOption[] = [];
  let selectedId: string | null = new URLSearchParams(window.location.search).get("id");
  let selectedPartIndex = 0;
  const drafts = new Map<string, PartDraft>();
  const noteDrafts = new Map<string, string>();
  const fileCache = new Map<string, File>();
  let preview: PrintPreview | null = null;
  let busy = false;

  if (!approvalsPagehideBound) {
    approvalsPagehideBound = true;
    window.addEventListener("pagehide", (event) => {
      if (!event.persisted) {
        activeApprovalsPreview?.dispose();
        activeApprovalsPreview = null;
      }
    });
  }

  const listEl = document.querySelector<HTMLElement>("#approvals-list")!;
  const emptyEl = document.querySelector<HTMLElement>("#screening-empty")!;
  const workbenchEl = document.querySelector<HTMLElement>("#screening-workbench")!;
  const partSelectorEl = document.querySelector<HTMLElement>("#part-selector")!;
  const modMaterial = document.querySelector<HTMLSelectElement>("#mod-material")!;
  const modColor = document.querySelector<HTMLSelectElement>("#mod-color")!;
  const modProfile = document.querySelector<HTMLSelectElement>("#mod-profile")!;
  const modSupports = document.querySelector<HTMLSelectElement>("#mod-supports")!;
  const modSupportAngle = document.querySelector<HTMLInputElement>("#mod-support-angle")!;
  const modInfillPercent = document.querySelector<HTMLInputElement>("#mod-infill-percent")!;
  const modScale = document.querySelector<HTMLInputElement>("#mod-scale")!;
  const modCopies = document.querySelector<HTMLInputElement>("#mod-copies")!;
  const modNote = document.querySelector<HTMLTextAreaElement>("#mod-note")!;
  const modBadge = document.querySelector<HTMLElement>("#mod-badge")!;
  const approveBtn = document.querySelector<HTMLButtonElement>("#approve-btn")!;
  const rejectOpenBtn = document.querySelector<HTMLButtonElement>("#reject-open-btn")!;
  const feedbackEl = document.querySelector<HTMLElement>("#action-feedback")!;
  const rejectDialog = document.querySelector<HTMLDialogElement>("#reject-dialog")!;
  const rejectForm = document.querySelector<HTMLFormElement>("#reject-form")!;
  const rejectMsg = document.querySelector<HTMLTextAreaElement>("#reject-message")!;
  const rejectError = document.querySelector<HTMLElement>("#reject-error")!;
  const dispatchBox = document.querySelector<HTMLElement>("#dispatch-box")!;
  const dispatchWatchLink = document.querySelector<HTMLAnchorElement>("#dispatch-watch-link")!;

  modProfile.innerHTML = "";
  for (const profile of PROFILES) {
    const opt = document.createElement("option");
    opt.value = profile.id;
    opt.textContent = `${profile.name} (${profile.layerHeight} mm)`;
    modProfile.appendChild(opt);
  }

  function activeSubmission(): ApprovalSubmission | null {
    return submissions.find((s) => s.id === selectedId) ?? null;
  }

  function activePart(): ApprovalPart | null {
    const sub = activeSubmission();
    if (!sub || !sub.parts.length) return null;
    return sub.parts[selectedPartIndex] ?? sub.parts[0] ?? null;
  }

  function makeDraft(part: ApprovalPart): PartDraft {
    return {
      rotation: [...part.rotation],
      mirror: part.mirror,
      scale_percent: part.scale_percent,
      units: part.units,
      material: part.material,
      color: part.color,
      profile: part.profile,
      supports: part.supports,
      support_angle: part.support_angle,
      infill_percent: part.infill_percent ?? null,
      copies: part.copies,
    };
  }

  function isPartModified(part: ApprovalPart, draft: PartDraft): boolean {
    return (
      JSON.stringify(draft.rotation) !== JSON.stringify(part.rotation) ||
      draft.mirror !== part.mirror ||
      Math.abs(draft.scale_percent - part.scale_percent) > 1e-4 ||
      draft.units !== part.units ||
      draft.material !== part.material ||
      draft.color !== part.color ||
      draft.profile !== part.profile ||
      draft.supports !== part.supports ||
      draft.support_angle !== part.support_angle ||
      draft.infill_percent !== (part.infill_percent ?? null) ||
      draft.copies !== part.copies
    );
  }

  function anyPartModified(sub: ApprovalSubmission): boolean {
    return sub.parts.some((part) => {
      const draft = drafts.get(part.id);
      return draft ? isPartModified(part, draft) : false;
    });
  }

  function resolveHexColor(materialName: string, colorName: string): string {
    const mat = materials.find((m) => m.name.toLowerCase() === materialName.toLowerCase());
    const col = mat?.colors.find((c) => c.name.toLowerCase() === colorName.toLowerCase());
    return col?.code ?? previewColor(colorName);
  }

  function populateMaterialSelect(selectedMaterial: string) {
    modMaterial.innerHTML = "";
    const names = new Set(materials.map((m) => m.name));
    if (selectedMaterial && !names.has(selectedMaterial)) {
      const opt = document.createElement("option");
      opt.value = selectedMaterial;
      opt.textContent = selectedMaterial;
      modMaterial.appendChild(opt);
    }
    for (const mat of materials) {
      const opt = document.createElement("option");
      opt.value = mat.name;
      opt.textContent = mat.name;
      modMaterial.appendChild(opt);
    }
    modMaterial.value = selectedMaterial;
  }

  function populateColorSelect(materialName: string, selectedColor: string) {
    modColor.innerHTML = "";
    const mat = materials.find((m) => m.name.toLowerCase() === materialName.toLowerCase());
    const colors = mat?.colors ?? [];
    const names = new Set(colors.map((c) => c.name.toLowerCase()));
    if (selectedColor && !names.has(selectedColor.toLowerCase()) && !isRandomColor(selectedColor)) {
      const opt = document.createElement("option");
      opt.value = selectedColor;
      opt.textContent = selectedColor;
      modColor.appendChild(opt);
    }
    for (const c of colors) {
      const opt = document.createElement("option");
      opt.value = c.name;
      opt.textContent = formatColorLabel(c.name);
      modColor.appendChild(opt);
    }
    if (!names.has(RANDOM_COLOR)) {
      const opt = document.createElement("option");
      opt.value = RANDOM_COLOR;
      opt.textContent = formatColorLabel(RANDOM_COLOR);
      modColor.appendChild(opt);
    }
    modColor.value = isRandomColor(selectedColor) ? RANDOM_COLOR : selectedColor;
  }

  function getProfile(profileId: PartDraft["profile"]) {
    return PROFILES.find((p) => p.id === profileId) ?? PROFILES[1]!;
  }

  function updateSummaryCard(part: ApprovalPart, draft: PartDraft) {
    const profile = getProfile(draft.profile);
    const modified = isPartModified(part, draft);
    const modelState = preview?.currentModel ?? null;
    const supportState = preview?.currentPreview ?? null;
    const estimate = estimateFilament({
      positions: modelState?.positions ?? null,
      sliceFilamentMm: !modified ? part.slice_summary?.filament_mm : null,
      material: draft.material,
      infill: draft.infill_percent ?? profile.infill,
      walls: profile.walls,
      layerHeight: profile.layerHeight,
      supports: draft.supports,
      supportSeconds: supportState?.supportSeconds,
      estimatedSeconds: supportState?.estimatedSeconds,
      copies: draft.copies,
    });

    document.querySelector<HTMLElement>("#filament-grams")!.textContent =
      estimate.grams > 0 ? `${estimate.grams.toFixed(1)} g` : "Calculating…";
    document.querySelector<HTMLElement>("#filament-meters")!.textContent =
      estimate.meters > 0 ? `${estimate.meters.toFixed(2)} m` : "";
    document.querySelector<HTMLElement>("#filament-support-note")!.textContent =
      estimate.supportGrams > 0 ? `incl. ~${estimate.supportGrams.toFixed(1)} g supports` : "";
    document.querySelector<HTMLElement>("#filament-source")!.textContent =
      estimate.source === "sliced" ? "From Orca slice" : "Estimated from mesh";

    document.querySelector<HTMLElement>("#summary-material")!.textContent = draft.material;
    document.querySelector<HTMLElement>("#summary-profile")!.textContent =
      `${profile.name} · ${profile.layerHeight} mm`;

    const hex = resolveHexColor(draft.material, draft.color);
    const swatch = document.querySelector<HTMLElement>("#summary-color-swatch")!;
    applySwatchAppearance(swatch, draft.color, hex);
    document.querySelector<HTMLElement>("#summary-color-name")!.textContent = formatColorLabel(draft.color);
    document.querySelector<HTMLElement>("#summary-copies")!.textContent =
      `${draft.copies} ${draft.copies === 1 ? "copy" : "copies"}`;

    const sub = activeSubmission();
    const anyMod = sub ? anyPartModified(sub) : false;
    modBadge.hidden = !anyMod;
    approveBtn.textContent = anyMod ? "Add to queue with modifications" : "Add to queue";

    const mirrorBtn = document.querySelector<HTMLButtonElement>("#toggle-mirror")!;
    mirrorBtn.setAttribute("aria-pressed", draft.mirror ? "true" : "false");
    mirrorBtn.classList.toggle("active-toggle", draft.mirror);
  }

  function syncPreviewFromDraft(part: ApprovalPart, draft: PartDraft) {
    if (!preview) return;
    const profile = getProfile(draft.profile);
    const file = fileCache.get(part.id) ?? null;
    const hex = resolveHexColor(draft.material, draft.color);
    const readOnly = activeSubmission()?.approval_status === "approved";

    preview.update({
      file,
      rotation: draft.rotation,
      mirror: draft.mirror,
      scale: ((UNIT_SCALES[draft.units] ?? 1) * draft.scale_percent) / 100,
      color: hex,
      colorName: draft.color,
      copies: draft.copies,
      units: draft.units,
      infill: draft.infill_percent ?? profile.infill,
      walls: profile.walls,
      layerHeight: profile.layerHeight,
      supports: draft.supports,
      supportAngle: draft.support_angle ?? undefined,
      settingsValid: true,
      readOnly,
      disabled: false,
      retainedFiles: file ? [file] : [],
    });
    updateSummaryCard(part, draft);
  }

  function ensurePreview(): PrintPreview {
    if (preview) return preview;
    const root = document.querySelector<HTMLElement>("#preview-root")!;
    preview = new PrintPreview(root, {
      onRotationChange: (rotation) => {
        const part = activePart();
        if (!part) return;
        const draft = drafts.get(part.id);
        if (!draft) return;
        draft.rotation = rotation;
        syncPreviewFromDraft(part, draft);
      },
      onUseMeters: () => {
        const part = activePart();
        if (!part) return;
        const draft = drafts.get(part.id);
        if (!draft) return;
        draft.units = "m";
        syncPreviewFromDraft(part, draft);
      },
      onStateChange: () => {
        const part = activePart();
        if (!part) return;
        const draft = drafts.get(part.id);
        if (!draft) return;
        updateSummaryCard(part, draft);
      },
    });
    activeApprovalsPreview = preview;
    return preview;
  }

  function syncActionButtons() {
    const sub = activeSubmission();
    const isApproved = sub?.approval_status === "approved";
    const locked = !sub || isApproved || busy;
    approveBtn.disabled = locked;
    rejectOpenBtn.disabled = locked;
  }

  async function loadPartIntoWorkbench(sub: ApprovalSubmission, part: ApprovalPart) {
    let draft = drafts.get(part.id);
    if (!draft) {
      draft = makeDraft(part);
      drafts.set(part.id, draft);
    }

    populateMaterialSelect(draft.material);
    populateColorSelect(draft.material, draft.color);
    modProfile.value = draft.profile;
    modSupports.value = draft.supports;
    modSupportAngle.value = draft.support_angle !== null ? String(draft.support_angle) : "";
    modInfillPercent.value = draft.infill_percent !== null ? String(draft.infill_percent) : "";
    modScale.value = String(draft.scale_percent);
    modCopies.value = String(draft.copies);

    const isApproved = sub.approval_status === "approved";
    for (const ctrl of [
      modMaterial,
      modColor,
      modProfile,
      modSupports,
      modSupportAngle,
      modInfillPercent,
      modScale,
      modCopies,
      modNote,
    ]) {
      ctrl.disabled = isApproved;
    }
    syncActionButtons();
    dispatchBox.hidden = !isApproved;
    dispatchWatchLink.hidden = sub.status !== "printing";

    ensurePreview();
    syncPreviewFromDraft(part, draft);

    if (!fileCache.has(part.id)) {
      const loadingEl = document.querySelector<HTMLElement>("#preview-loading");
      if (loadingEl) loadingEl.hidden = false;
      try {
        const blob = await apiModelBlob(part.model_url);
        const file = new File([blob], part.filename, { type: "application/octet-stream" });
        fileCache.set(part.id, file);
        if (activePart()?.id === part.id) {
          syncPreviewFromDraft(part, draft);
        }
      } catch (err) {
        feedbackEl.textContent = err instanceof Error ? err.message : "Could not load 3D model.";
      } finally {
        if (loadingEl) loadingEl.hidden = true;
      }
    }
  }

  async function renderSelectedSubmission() {
    const sub = activeSubmission();
    if (!sub || !sub.parts.length) {
      emptyEl.hidden = false;
      workbenchEl.hidden = true;
      return;
    }
    emptyEl.hidden = true;
    workbenchEl.hidden = false;
    feedbackEl.textContent = "";

    document.querySelector<HTMLElement>("#sub-title")!.textContent = sub.title;
    const statusPill = document.querySelector<HTMLElement>("#sub-status-pill")!;
    statusPill.textContent = sub.approval_status;
    statusPill.className = `status-pill ${sub.approval_status === "pending" ? "amber" : sub.approval_status === "rejected" ? "danger" : ""}`;

    document.querySelector<HTMLElement>("#sub-meta")!.textContent =
      `Submitted by ${sub.email} · ${formatTime(sub.created_at)}${sub.reviewed_by ? ` · Reviewed by ${sub.reviewed_by}` : ""}`;

    const notesEl = document.querySelector<HTMLElement>("#sub-notes")!;
    if (sub.notes.trim()) {
      notesEl.textContent = `Student notes: ${sub.notes}`;
      notesEl.hidden = false;
    } else if (sub.rejection_message) {
      notesEl.textContent = `Rejection reason: ${sub.rejection_message}`;
      notesEl.hidden = false;
    } else {
      notesEl.hidden = true;
    }

    modNote.value = noteDrafts.get(sub.id) ?? sub.operator_note ?? "";

    if (sub.parts.length > 1) {
      partSelectorEl.hidden = false;
      partSelectorEl.innerHTML = sub.parts
        .map(
          (p, idx) =>
            `<button type="button" class="button secondary part-pill ${idx === selectedPartIndex ? "active" : ""}" data-part-idx="${idx}">${escapeHtml(p.filename)} (${p.copies}×)</button>`,
        )
        .join("");
      partSelectorEl.querySelectorAll<HTMLButtonElement>("[data-part-idx]").forEach((btn) => {
        btn.addEventListener("click", () => {
          selectedPartIndex = Number(btn.dataset.partIdx || 0);
          void renderSelectedSubmission();
        });
      });
    } else {
      partSelectorEl.hidden = true;
      partSelectorEl.innerHTML = "";
    }

    const part = activePart()!;
    await loadPartIntoWorkbench(sub, part);
  }

  function renderList() {
    if (!submissions.length) {
      listEl.innerHTML = `<div class="operator-panel"><p class="operator-muted">No ${escapeHtml(currentFilter)} submissions.</p></div>`;
      return;
    }
    listEl.innerHTML = submissions
      .map((sub) => {
        const first = sub.parts[0];
        const totalCopies = sub.parts.reduce((acc, p) => acc + p.copies, 0);
        const selected = sub.id === selectedId;
        return `<button type="button" class="approval-card ${selected ? "selected" : ""}" data-sub-id="${escapeHtml(sub.id)}">
          <div class="approval-card-top">
            <strong>${escapeHtml(sub.title)}</strong>
            <span class="operator-muted">${formatTime(sub.created_at)}</span>
          </div>
          <p class="operator-muted">${escapeHtml(sub.email)}</p>
          <div class="approval-card-meta">
            <span>${sub.parts.length} part${sub.parts.length === 1 ? "" : "s"} · ${totalCopies} cop${totalCopies === 1 ? "y" : "ies"}</span>
            ${first ? `<span>${escapeHtml(first.material)} · ${escapeHtml(first.color)}</span>` : ""}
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
        void renderSelectedSubmission();
      });
    });
  }

  function syncFilterTabs() {
    document.querySelectorAll<HTMLButtonElement>(".filter-tab").forEach((t) => {
      const active = t.dataset.filter === currentFilter;
      t.classList.toggle("active", active);
      t.setAttribute("aria-pressed", active ? "true" : "false");
    });
  }

  async function refreshList(
    allowDeepLinkLookup = false,
    pinnedSubmission?: ApprovalSubmission,
  ) {
    const data = await api(`/api/operator/approvals?status=${currentFilter}`);
    submissions = data.submissions ?? [];
    if (
      pinnedSubmission &&
      pinnedSubmission.approval_status === currentFilter &&
      !submissions.some((s) => s.id === pinnedSubmission.id)
    ) {
      submissions = [pinnedSubmission, ...submissions];
    }
    for (const sub of submissions) {
      if (sub.approval_status === "approved") {
        noteDrafts.delete(sub.id);
        for (const part of sub.parts) drafts.delete(part.id);
      }
    }
    materials = data.materials ?? [];
    const counts = data.counts ?? { pending: 0, approved: 0, rejected: 0 };
    document.querySelector<HTMLElement>("#count-pending")!.textContent = String(counts.pending ?? 0);
    document.querySelector<HTMLElement>("#count-approved")!.textContent = String(counts.approved ?? 0);
    document.querySelector<HTMLElement>("#count-rejected")!.textContent = String(counts.rejected ?? 0);

    if (allowDeepLinkLookup && selectedId && !submissions.some((s) => s.id === selectedId)) {
      try {
        const detail = await api(`/api/operator/approvals/${encodeURIComponent(selectedId)}`);
        const fetched = detail?.submission as ApprovalSubmission | undefined;
        const status = fetched?.approval_status;
        if (fetched && (status === "pending" || status === "approved" || status === "rejected")) {
          if (status !== currentFilter) {
            currentFilter = status;
            syncFilterTabs();
            await refreshList(false, fetched);
            return;
          }
          if (!submissions.some((s) => s.id === fetched.id)) {
            submissions = [fetched, ...submissions];
          }
        }
      } catch {
        /* Submission not found or inaccessible; fall back to current filter list. */
      }
    }

    if (!submissions.some((s) => s.id === selectedId)) {
      selectedId = submissions[0]?.id ?? null;
      selectedPartIndex = 0;
    }
    renderList();
    await renderSelectedSubmission();
  }

  function applyDraftChange(mutator: (draft: PartDraft) => void) {
    const part = activePart();
    if (!part) return;
    const draft = drafts.get(part.id);
    if (!draft) return;
    mutator(draft);
    syncPreviewFromDraft(part, draft);
  }

  modNote.addEventListener("input", () => {
    const sub = activeSubmission();
    if (sub) noteDrafts.set(sub.id, modNote.value);
  });

  modMaterial.addEventListener("change", () => {
    const matName = modMaterial.value;
    const mat = materials.find((m) => m.name === matName);
    const defaultColor =
      mat?.colors.find((c) => c.is_default)?.name ?? mat?.colors[0]?.name ?? modColor.value;
    populateColorSelect(matName, defaultColor);
    applyDraftChange((draft) => {
      draft.material = matName;
      draft.color = modColor.value;
    });
  });

  modColor.addEventListener("change", () => {
    applyDraftChange((draft) => {
      draft.color = modColor.value;
    });
  });

  modProfile.addEventListener("change", () => {
    applyDraftChange((draft) => {
      draft.profile = modProfile.value as PartDraft["profile"];
    });
  });

  modSupports.addEventListener("change", () => {
    applyDraftChange((draft) => {
      draft.supports = modSupports.value as PartDraft["supports"];
    });
  });

  modSupportAngle.addEventListener("input", () => {
    const raw = modSupportAngle.value.trim();
    const parsed = raw === "" ? null : Math.max(0, Math.min(90, Math.round(Number(raw))));
    applyDraftChange((draft) => {
      draft.support_angle = Number.isFinite(parsed as number) ? parsed : null;
    });
  });

  modInfillPercent.addEventListener("input", () => {
    const raw = modInfillPercent.value.trim();
    const parsed = raw === "" ? null : Math.max(0, Math.min(100, Math.round(Number(raw))));
    applyDraftChange((draft) => {
      draft.infill_percent = Number.isFinite(parsed as number) ? parsed : null;
    });
  });

  modScale.addEventListener("input", () => {
    const raw = modScale.value.trim();
    if (raw === "") return;
    const parsed = Number(raw);
    if (!Number.isFinite(parsed) || parsed < 0.01 || parsed > 10000) return;
    applyDraftChange((draft) => {
      draft.scale_percent = parsed;
    });
  });

  modScale.addEventListener("blur", () => {
    const part = activePart();
    const draft = part ? drafts.get(part.id) : undefined;
    if (!part || !draft) return;
    const raw = modScale.value.trim();
    const parsed = Number(raw);
    if (raw === "" || !Number.isFinite(parsed)) {
      modScale.value = String(draft.scale_percent);
      return;
    }
    const clamped = Math.max(0.01, Math.min(10000, parsed));
    if (clamped !== parsed) {
      modScale.value = String(clamped);
    }
    if (clamped !== draft.scale_percent) {
      applyDraftChange((d) => {
        d.scale_percent = clamped;
      });
    }
  });

  modCopies.addEventListener("input", () => {
    const val = Math.max(1, Math.min(100, Math.round(Number(modCopies.value) || 1)));
    applyDraftChange((draft) => {
      draft.copies = val;
    });
  });

  document.querySelector("#rot-x-90")?.addEventListener("click", () => preview?.rotateByAxis("x", 90));
  document.querySelector("#rot-y-90")?.addEventListener("click", () => preview?.rotateByAxis("y", 90));
  document.querySelector("#rot-z-90")?.addEventListener("click", () => preview?.rotateByAxis("z", 90));
  document.querySelector("#toggle-mirror")?.addEventListener("click", () => {
    applyDraftChange((draft) => {
      draft.mirror = !draft.mirror;
    });
  });

  document.querySelectorAll<HTMLButtonElement>(".filter-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      const next = tab.dataset.filter as "pending" | "approved" | "rejected";
      if (!next || next === currentFilter) return;
      currentFilter = next;
      syncFilterTabs();
      void refreshList();
    });
  });

  approveBtn.addEventListener("click", async () => {
    const sub = activeSubmission();
    if (!sub || busy) return;
    busy = true;
    approveBtn.disabled = true;
    rejectOpenBtn.disabled = true;
    feedbackEl.textContent = "Adding to queue…";
    try {
      const partMods = sub.parts.map((part) => {
        const draft = drafts.get(part.id) ?? makeDraft(part);
        return {
          part_id: part.id,
          rotation: draft.rotation,
          mirror: draft.mirror,
          scale_percent: draft.scale_percent,
          units: draft.units,
          material: draft.material,
          color: draft.color,
          profile: draft.profile,
          supports: draft.supports,
          support_angle: draft.support_angle,
          infill_percent: draft.infill_percent,
          copies: draft.copies,
        };
      });
      await api(`/api/operator/approvals/${encodeURIComponent(sub.id)}/approve`, {
        method: "POST",
        body: JSON.stringify({
          operator_note: modNote.value.trim() || null,
          parts: partMods,
        }),
      });
      noteDrafts.delete(sub.id);
      for (const part of sub.parts) drafts.delete(part.id);
      selectedId = null;
      await refreshList();
      feedbackEl.textContent = "Approved — queued for slicing.";
    } catch (err) {
      feedbackEl.textContent = err instanceof Error ? err.message : "Approval failed.";
    } finally {
      busy = false;
      syncActionButtons();
    }
  });

  rejectOpenBtn.addEventListener("click", () => {
    rejectMsg.value = "";
    rejectError.hidden = true;
    rejectDialog.showModal();
  });

  document.querySelector("#reject-cancel-btn")?.addEventListener("click", () => {
    rejectDialog.close();
  });

  document.querySelectorAll<HTMLButtonElement>(".reject-preset").forEach((btn) => {
    btn.addEventListener("click", () => {
      const reason = btn.dataset.reason ?? "";
      rejectMsg.value = rejectMsg.value.trim() ? `${rejectMsg.value.trim()} ${reason}` : reason;
      rejectMsg.focus();
    });
  });

  rejectForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const sub = activeSubmission();
    if (!sub || busy) return;
    const message = rejectMsg.value.trim();
    if (!message) {
      rejectError.textContent = "Please enter a rejection message for the student.";
      rejectError.hidden = false;
      return;
    }
    busy = true;
    rejectError.hidden = true;
    try {
      await api(`/api/operator/approvals/${encodeURIComponent(sub.id)}/reject`, {
        method: "POST",
        body: JSON.stringify({ message }),
      });
      rejectDialog.close();
      feedbackEl.textContent = "Submission rejected.";
      await refreshList();
    } catch (err) {
      rejectError.textContent = err instanceof Error ? err.message : "Rejection failed.";
      rejectError.hidden = false;
    } finally {
      busy = false;
      syncActionButtons();
    }
  });

  window.addEventListener("printhive:approvals-updated", () => {
    const sub = activeSubmission();
    const hasUnsavedEdits =
      sub !== null &&
      (anyPartModified(sub) || modNote.value.trim() !== (sub.operator_note ?? "").trim());
    if (currentFilter === "pending" && !busy && !hasUnsavedEdits) {
      void refreshList();
    }
  });

  await refreshList(true);
}
