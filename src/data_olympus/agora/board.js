// Agora 1.0. Keep draft replies intact when activity arrives.
const inbox = document.getElementById("inbox");
const alerts = document.getElementById("alerts");
const alertKey = "olympus.alerts";
const alertSession = document.currentScript.dataset.alerts;

function forgetAlerts() {
  try {
    sessionStorage.removeItem(alertKey);
  } catch {
    // Storage can be blocked by browser policy.
  }
}

try {
  // Retire the RC1 preference without carrying consent between sign-ins.
  for (const key of Object.keys(localStorage)) {
    if (key.startsWith(alertKey + ".")) localStorage.removeItem(key);
  }
} catch {
  // Private browsing may block local storage.
}

// Send only a revocation signal. Suspended tabs also lose their server-side
// marker on opt-out and cannot resume consent when the account returns.
const revocations = window.BroadcastChannel ? new BroadcastChannel(alertKey) : null;
if (revocations) revocations.onmessage = () => {
  forgetAlerts();
  if (alerts) alerts.textContent = "Enable alerts";
};

document.addEventListener("submit", event => {
  const field = name => event.target.elements.namedItem(name)?.value;
  if (field("action") === "logout" ||
      (field("action") === "preferences" && field("mode") === "off")) {
    forgetAlerts();
    revocations?.postMessage("off");
  }
});

function alertsEnabled() {
  try {
    return window.Notification && Notification.permission === "granted" &&
      alertSession && sessionStorage.getItem(alertKey) === alertSession;
  } catch {
    return false;
  }
}

if (!alertsEnabled()) forgetAlerts();

if (alertSession && alerts && window.Notification && window.isSecureContext) {
  alerts.hidden = false;
  const showSetting = () => {
    alerts.textContent = alertsEnabled() ? "Disable alerts" : "Enable alerts";
    if (Notification.permission === "denied") {
      alerts.textContent = "Alerts blocked in browser settings";
      alerts.disabled = true;
    }
  };
  showSetting();
  alerts.onclick = async () => {
    try {
      if (alertsEnabled()) forgetAlerts();
      else if (await Notification.requestPermission() === "granted") {
        sessionStorage.setItem(alertKey, alertSession);
      }
      showSetting();
    } catch {
      alerts.textContent = "Alerts unavailable in this browser";
    }
  };
}

function requestIds(panel) {
  return [...panel.querySelectorAll("[data-request]")].map(el => el.dataset.request);
}

// Compare the first live response against what was actually rendered. A
// request can arrive before EventSource opens or while the page is loading.
const rendered = document.getElementById("requests");
let seen = rendered ? new Set(requestIds(rendered)) : null;
let updating = false;
let pending = false;
let retry;
const title = document.title;

async function updateInbox() {
  if (!inbox) return;
  if (updating) {
    pending = true;
    return;
  }
  updating = true;
  clearTimeout(retry);
  try {
    const current = document.getElementById("requests");
    const scope = current?.dataset.scope || "";
    const response = await fetch("/agora/notifications?scope=" + encodeURIComponent(scope),
                                 {cache: "no-store", redirect: "error"});
    if (response.status === 403) {
      forgetAlerts();
      statusLabel.textContent = "Sign in again";
      return;
    }
    if (!response.ok) throw new Error();
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    const panel = page.getElementById("requests");
    if (!panel || panel.dataset.session !== inbox.dataset.session) {
      forgetAlerts();
      statusLabel.textContent = "Session changed";
      return;
    }
    const keys = requestIds(panel);
    const added = seen && keys.some(key => !seen.has(key));
    seen = new Set(keys);
    inbox.textContent = (scope ? "In scope" : "Needs you") + " (" + keys.length + ")";
    inbox.href = scope ? "#requests" : "/agora/#requests";
    document.title = (keys.length ? "(" + keys.length + ") " : "") + title;
    if (current && current.contains(document.activeElement)) {
      current.addEventListener("focusout", () => setTimeout(updateInbox, 0), {once: true});
    } else if (current) {
      current.replaceWith(panel);
    }
    if (added && document.hidden && alertsEnabled()) {
      try {
        const notice = new Notification("Data Olympus", {
          body: "A request in Agora needs your attention.", tag: alertKey
        });
        notice.onclick = () => { window.focus(); location.assign(inbox.href); };
      } catch {
        // Some mobile browsers only support notifications from a service worker.
      }
    }
  } catch {
    retry = setTimeout(updateInbox, 5000);
  } finally {
    updating = false;
    if (pending) {
      pending = false;
      setTimeout(updateInbox, 250);
    }
  }
}

const statusLabel = document.querySelector("#status[data-after]");
if (statusLabel && window.EventSource) {
  const refresh = document.getElementById("refresh");
  const stream = new EventSource("/agora/events?after=" + statusLabel.dataset.after);
  stream.onopen = () => {
    updateInbox();
    statusLabel.textContent = refresh.hidden ? "Live" : "Updates available";
    statusLabel.classList.add("active");
  };
  stream.onmessage = () => {
    updateInbox();
    refresh.hidden = false;
    const empty = document.getElementById("empty-activity");
    if (empty) empty.textContent = "Refresh to check for new activity.";
    statusLabel.textContent = "Updates available";
  };
  stream.onerror = () => {
    if (stream.readyState === EventSource.CLOSED) forgetAlerts();
    statusLabel.textContent = stream.readyState === EventSource.CLOSED ? "Offline" : "Reconnecting";
    statusLabel.classList.remove("active");
  };
  refresh.onclick = () => window.location.reload();
  window.addEventListener("pagehide", () => stream.close());
  window.addEventListener("pageshow", event => {
    if (event.persisted) window.location.reload();
  });
}
