// Agora 1.0. Keep draft replies intact when activity arrives.
const board = document.querySelector("main[data-after]");
if (board && window.EventSource) {
  const status = document.getElementById("status");
  const refresh = document.getElementById("refresh");
  const stream = new EventSource("/agora/events?after=" + board.dataset.after);
  stream.onopen = () => {
    status.textContent = "Live";
    status.classList.add("active");
  };
  stream.onmessage = () => {
    refresh.hidden = false;
    status.textContent = "Updates available";
  };
  stream.onerror = () => {
    status.textContent = stream.readyState === EventSource.CLOSED ? "Offline" : "Reconnecting";
    status.classList.remove("active");
  };
  refresh.onclick = () => window.location.reload();
  window.addEventListener("pagehide", () => stream.close());
  window.addEventListener("pageshow", event => {
    if (event.persisted) window.location.reload();
  });
}
