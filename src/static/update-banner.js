(() => {
  const update = document.getElementById("updateBanner");
  const share = document.getElementById("shareBanner");
  const shareDataset = document.getElementById("shareDataset");
  const shareButtons = share.querySelectorAll("button");
  const feedback = document.getElementById("shareFeedback");
  const thanksDuration = 15000;
  const version = document.getElementById("updateVersion");
  const importPanel = document.getElementById("importPanel");
  const sources = document.getElementById("sourcesTableBody");
  const stoppedOverlay = document.getElementById("serverStoppedOverlay");
  const skippedKey = "moscow-burials.skippedVersion";
  let skipped = null;
  let current = null;
  let reported = null;
  let acknowledgement = null;
  let expiry = null;
  let feedbackTimer = null;
  let importExpiry = null;
  let importRetry = null;
  let busy = false;
  let revision = 0;
  let polling = false;
  let channel;
  try {
    channel = new BroadcastChannel("moscow-burials.panels");
    channel.onmessage = event => {
      if (event.data === "share_import") {
        revision++;
        hidePanelFeedback();
      } else {
        clear();
      }
      renderImportShare();
      poll();
    };
  } catch (_) {}

  function clear() {
    revision++;
    update.hidden = share.hidden = true;
    current = reported = null;
    clearTimeout(expiry);
  }

  async function request(action, token) {
    const message = {action};
    if (action === "poll") {
      try { skipped = localStorage.getItem(skippedKey) || skipped; } catch (_) {}
      message.skipped = skipped && skipped.length <= 30 ? skipped : null;
      message.imports = importPanel.classList.contains("open");
    } else {
      message.token = token;
    }
    const response = await fetch("/api/panel", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(message),
      cache: "no-store"
    });
    return response.ok ? response.json() : {};
  }

  function importRow(offer) {
    return Array.from(sources.rows).find(
      tr => tr.dataset.fileName === offer.file_name && tr.dataset.sha256 === offer.sha256
    );
  }

  function showImportThanks(offer) {
    hidePanelFeedback();
    const message = document.createElement("span");
    message.className = "import-thanks";
    message.setAttribute("role", "status");
    message.textContent = "Спасибо!";
    function placeMessage() {
      const row = importRow(offer);
      if (row) row.querySelector(".source-actions").appendChild(message);
    }
    placeMessage();
    document.addEventListener("sourcesloaded", placeMessage);
    setTimeout(() => {
      document.removeEventListener("sourcesloaded", placeMessage);
      hideFeedback(message);
    }, thanksDuration);
  }

  function renderImportShare(offer) {
    clearTimeout(importExpiry);
    const previous = sources.querySelector(".btn-share-import");
    const row = offer && importPanel.classList.contains("open") && importRow(offer);
    if (!row || !offer.token || offer.ttl <= 0) {
      if (previous) previous.remove();
      return;
    }
    importExpiry = setTimeout(() => renderImportShare(), offer.ttl * 1000);
    if (previous && previous.dataset.token === offer.token && row.contains(previous)) return;
    if (previous) previous.remove();
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn btn-outline btn-share-import";
    button.dataset.token = offer.token;
    button.textContent = "Поделиться";
    button.title = shareDataset.title;
    button.setAttribute("aria-label", `Поделиться файлом «${offer.file_name}» с автором программы`);
    button.addEventListener("click", async () => {
      if (busy || !button.isConnected) return;
      busy = true;
      revision++;
      button.disabled = true;
      try {
        const result = await request("share_import", offer.token);
        if (result.ok) {
          showImportThanks(offer);
          if (channel) channel.postMessage("share_import");
        }
      } catch (_) {
      } finally { renderImportShare(); busy = false; poll(); }
    });
    row.querySelector(".source-actions").appendChild(button);
  }

  function acknowledge() {
    if (!current || reported === current.token || document.visibilityState !== "visible") return;
    const token = current.token;
    const rect = (current.kind === "share" ? share : update).getBoundingClientRect();
    if (rect.height <= 0 || rect.bottom <= 0 || rect.top >= innerHeight) return;
    if (acknowledgement && acknowledgement.token === token) return acknowledgement.promise;
    const promise = request("shown", token).then(reply => {
      if (current && current.token === token) {
        if (reply.ok) reported = token;
        else clear();
      }
    }).catch(() => {
      if (current && current.token === token) clear();
    }).finally(() => {
      if (acknowledgement && acknowledgement.token === token) acknowledgement = null;
    });
    acknowledgement = {token, promise};
    return promise;
  }

  async function poll() {
    if (busy || polling || document.visibilityState !== "visible" || stoppedOverlay.classList.contains("active")) return;
    clearTimeout(importRetry);
    const generation = revision;
    polling = true;
    try {
      const next = await request("poll");
      if (generation !== revision || busy || document.visibilityState !== "visible") return;
      renderImportShare(next.import_share);
      if (next.imports_pending) importRetry = setTimeout(poll, 500);
      if (!next.token || !["update", "share"].includes(next.kind)) { clear(); return; }
      if (!current || current.token !== next.token) clear();
      current = next;
      update.hidden = next.kind !== "update";
      share.hidden = next.kind !== "share";
      if (!update.hidden) version.textContent = next.version;
      clearTimeout(expiry);
      if (!share.hidden) expiry = setTimeout(clear, next.ttl * 1000);
      requestAnimationFrame(() => requestAnimationFrame(acknowledge));
    } catch (_) {
      if (generation === revision) { clear(); renderImportShare(); }
    } finally { polling = false; }
  }

  async function hideFeedback(message, container = message) {
    if (!message.isConnected) return;
    try {
      if (container.animate && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
        const height = container.getBoundingClientRect().height;
        const marginTop = getComputedStyle(container).marginTop;
        await container.animate([
          { height: `${height}px`, marginTop, opacity: 1 },
          { height: "0px", marginTop: "0px", opacity: 0 }
        ], { duration: 450, easing: "ease-in-out" }).finished;
      }
    } catch (_) {
    } finally { message.remove(); }
  }

  function hidePanelFeedback() {
    if (feedbackTimer === null) return;
    clearTimeout(feedbackTimer);
    feedbackTimer = null;
    if (feedback.firstElementChild) hideFeedback(feedback.firstElementChild, feedback);
  }

  function showShareFeedback(action, panelHeight) {
    const agreed = action === "share";
    const message = document.createElement("span");
    message.style.minHeight = `${panelHeight}px`;
    message.textContent = agreed
      ? "Спасибо!"
      : "Если вы передумаете, то поделиться файлом можно будет из раздела Импорт";
    feedback.replaceChildren(message);
    feedbackTimer = setTimeout(hidePanelFeedback, agreed ? thanksDuration : 30000);
  }

  async function decide(action) {
    if (busy || !current) return;
    const shown = current;
    busy = true;
    revision++;
    try {
      await acknowledge();
      if (reported !== shown.token) return;
      clearTimeout(expiry);
      const panelHeight = share.getBoundingClientRect().height;
      if (shown.kind === "share") {
        shareButtons.forEach(button => { button.disabled = true; });
      } else {
        update.hidden = true;
      }
      const result = await request(action, shown.token);
      if (result.ok && shown.kind === "share") {
        showShareFeedback(action, panelHeight);
      } else if (result.ok && action === "skip") {
        skipped = shown.version;
        try { localStorage.setItem(skippedKey, skipped); } catch (_) {}
      }
      if (channel) channel.postMessage("refresh");
    } catch (_) {
    } finally {
      clear();
      shareButtons.forEach(button => { button.disabled = false; });
      busy = false;
      poll();
    }
  }

  document.getElementById("skipUpdate").addEventListener("click", () => decide("skip"));
  shareDataset.addEventListener("click", () => decide("share"));
  document.getElementById("declineDataset").addEventListener("click", () => decide("decline"));
  document.addEventListener("sourcesloaded", poll);
  window.addEventListener("storage", event => { if (event.key === skippedKey) poll(); });
  window.addEventListener("scroll", acknowledge, {passive: true});
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") poll();
    else { clear(); renderImportShare(); }
  });
  setInterval(poll, 5000);
  poll();
})();
