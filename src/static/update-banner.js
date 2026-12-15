(() => {
  const update = document.getElementById("updateBanner");
  const version = document.getElementById("updateVersion");
  const stoppedOverlay = document.getElementById("serverStoppedOverlay");
  const skippedKey = "moscow-burials.skippedVersion";
  let skipped = null;
  let polling = false;

  function readSkipped() {
    try { skipped = localStorage.getItem(skippedKey) || skipped; } catch (_) {}
    return skipped && skipped.length <= 30 ? skipped : null;
  }

  async function poll() {
    if (polling || document.visibilityState !== "visible" || stoppedOverlay.classList.contains("active")) return;
    polling = true;
    try {
      const response = await fetch("/api/panel", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({action: "poll", skipped: readSkipped()}),
        cache: "no-store"
      });
      const next = response.ok ? await response.json() : {};
      const shown = next.version && next.version !== skipped;
      if (shown) version.textContent = next.version;
      update.hidden = !shown;
    } catch (_) {
      update.hidden = true;
    } finally { polling = false; }
  }

  document.getElementById("skipUpdate").addEventListener("click", () => {
    skipped = version.textContent;
    try { localStorage.setItem(skippedKey, skipped); } catch (_) {}
    update.hidden = true;
  });
  window.addEventListener("storage", event => { if (event.key === skippedKey) poll(); });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") poll();
  });
  setInterval(poll, 5000);
  poll();
})();
