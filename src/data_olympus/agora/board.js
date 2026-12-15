// Agora 1.0. Keep draft replies intact when activity arrives.
const statusLabel = document.querySelector("#status[data-after]");
if (statusLabel && window.EventSource) {
  const refresh = document.getElementById("refresh");
  const stream = new EventSource("/agora/events?after=" + statusLabel.dataset.after);
  stream.onopen = () => {
    statusLabel.textContent = "Live";
    statusLabel.classList.add("active");
  };
  stream.onmessage = () => {
    refresh.hidden = false;
    statusLabel.textContent = "Updates available";
  };
  stream.onerror = () => {
    statusLabel.textContent = stream.readyState === EventSource.CLOSED ? "Offline" : "Reconnecting";
    statusLabel.classList.remove("active");
  };
  refresh.onclick = () => window.location.reload();
  window.addEventListener("pagehide", () => stream.close());
  window.addEventListener("pageshow", event => {
    if (event.persisted) window.location.reload();
  });
}
