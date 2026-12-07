import { api } from "./operator-api";

const SEEN_KEY = "printhive_seen_pending_approvals";
const POLL_INTERVAL_MS = 15_000;

interface PendingApprovalSummary {
  id: string;
  title: string;
  email: string;
  created_at: string;
}

interface ApprovalsPollResponse {
  submissions: PendingApprovalSummary[];
  counts?: {
    pending?: number;
  };
}

function readSeenIds(): Set<string> | null {
  try {
    const raw = sessionStorage.getItem(SEEN_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return new Set(parsed.filter((item): item is string => typeof item === "string"));
    }
  } catch {
    // Ignore malformed storage
  }
  return null;
}

function writeSeenIds(ids: Iterable<string>) {
  try {
    sessionStorage.setItem(SEEN_KEY, JSON.stringify([...ids]));
  } catch {
    // Ignore storage quota errors
  }
}

function updateNavBadge(count: number) {
  const badge = document.querySelector<HTMLElement>("#approvals-badge");
  if (!badge) return;
  if (count > 0) {
    badge.textContent = String(count);
    badge.hidden = false;
  } else {
    badge.textContent = "0";
    badge.hidden = true;
  }
}

function announceLive(message: string) {
  const live = document.querySelector<HTMLElement>("#operator-alert-live");
  if (live) {
    live.textContent = message;
  }
}

function notifyBrowser(item: PendingApprovalSummary) {
  if (!("Notification" in window) || Notification.permission !== "granted") {
    return;
  }
  const notification = new Notification("New print awaiting approval", {
    body: `${item.title} · ${item.email}`,
    tag: `approval-${item.id}`,
  });
  notification.onclick = () => {
    window.focus();
    window.location.assign(`/operators/approvals?id=${encodeURIComponent(item.id)}`);
    notification.close();
  };
}

function updateToggleButton(button: HTMLButtonElement) {
  if (!("Notification" in window)) {
    button.textContent = "Alerts unsupported";
    button.disabled = true;
    button.title = "This browser does not support desktop notifications.";
    return;
  }
  const perm = Notification.permission;
  if (perm === "granted") {
    button.textContent = "Alerts enabled";
    button.disabled = false;
    button.classList.add("alerts-on");
    button.title = "Browser notifications are enabled for new print submissions.";
  } else if (perm === "denied") {
    button.textContent = "Alerts blocked";
    button.disabled = true;
    button.classList.remove("alerts-on");
    button.title = "Notifications were blocked in your browser site settings.";
  } else {
    button.textContent = "Enable alerts";
    button.disabled = false;
    button.classList.remove("alerts-on");
    button.title = "Get browser notifications when a new print awaits screening.";
  }
}

export function wireNotificationToggle(button: HTMLButtonElement | null) {
  if (!button) return;
  updateToggleButton(button);
  button.addEventListener("click", async () => {
    if (!("Notification" in window)) {
      updateToggleButton(button);
      return;
    }
    if (Notification.permission === "default") {
      try {
        await Notification.requestPermission();
      } catch {
        // Ignore permission dialog cancellation errors
      }
    }
    updateToggleButton(button);
  });
}

let pollTimer: number | null = null;

export function startApprovalNotifications() {
  if (pollTimer !== null) return;

  const checkPending = async () => {
    try {
      const data = (await api("/api/operator/approvals?status=pending")) as ApprovalsPollResponse;
      const pending = Array.isArray(data.submissions) ? data.submissions : [];
      const count = typeof data.counts?.pending === "number" ? data.counts.pending : pending.length;
      updateNavBadge(count);

      const currentIds = new Set(pending.map((item) => item.id));
      const seen = readSeenIds();
      if (seen === null) {
        // Baseline on first visit in this session so existing items don't spam alerts.
        writeSeenIds(currentIds);
        return;
      }

      const newlyArrived = pending.filter((item) => !seen.has(item.id));
      if (newlyArrived.length > 0) {
        for (const item of newlyArrived) {
          notifyBrowser(item);
        }
        announceLive(
          newlyArrived.length === 1
            ? `New print awaiting approval: ${newlyArrived[0]!.title}`
            : `${newlyArrived.length} new prints awaiting approval`,
        );
        window.dispatchEvent(
          new CustomEvent("printhive:approvals-updated", { detail: { count, newlyArrived } }),
        );
      }
      writeSeenIds(currentIds);
    } catch {
      // Silently ignore transient polling failures
    }
  };

  void checkPending();
  pollTimer = window.setInterval(() => {
    if (!document.hidden) {
      void checkPending();
    }
  }, POLL_INTERVAL_MS);

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      void checkPending();
    }
  });
}
