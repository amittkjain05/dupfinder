// SPDX-License-Identifier: Apache-2.0
// Keeps the "busy" state in sync: while a scan or delete runs, every button marked
// data-mutate is disabled so a second scan can't be started from the UI.
(function () {
  "use strict";
  const body = document.body;
  let wasBusy = body.dataset.busy === "true";

  // Pause / Resume / Stop for the running scan (shown in the busy banner).
  let current = null;
  function showControls(activity) {
    current = activity;
    const box = document.getElementById("scan-controls");
    if (!box) return;
    const scanId = activity && activity.scan_id;
    box.hidden = !scanId;
    if (!scanId) return;
    const paused = !!activity.paused;
    document.getElementById("btn-pause").hidden = paused;
    document.getElementById("btn-resume").hidden = !paused;
    box.querySelectorAll("button").forEach((b) => (b.disabled = !!activity.stopping));
    const spin = document.querySelector("#busy-banner .spinner");
    if (spin) spin.hidden = paused;
  }

  async function control(action) {
    if (!current || !current.scan_id) return;
    if (action === "stop" && !window.confirm(
      "Stop this scan? Nothing found so far is saved; scanning again later is quick for files already seen.")) return;
    document.querySelectorAll("#scan-controls button").forEach((b) => (b.disabled = true));
    try {
      const resp = await fetch(`/ui/scans/${current.scan_id}/control`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action }),
      });
      if (resp.ok) {
        const s = await resp.json();
        setBusy(s.busy, s.activity ? s.activity.message : "", s.activity);
      }
    } finally {
      document.querySelectorAll("#scan-controls button").forEach((b) => (b.disabled = false));
    }
  }
  ["pause", "resume", "stop"].forEach((a) => {
    const b = document.getElementById("btn-" + a);
    if (b) b.addEventListener("click", () => control(a));
  });

  function setBusy(busy, message, activity) {
    showControls(busy ? activity : null);
    body.dataset.busy = busy ? "true" : "false";
    document.querySelectorAll("[data-mutate]").forEach((el) => {
      el.disabled = busy;
      el.title = busy ? "Wait until the current scan/delete has finished" : "";
    });
    // Pages with their own controls (e.g. the folder picker) listen for this.
    document.dispatchEvent(new CustomEvent("dupfinder:busy", { detail: { busy } }));
    const banner = document.getElementById("busy-banner");
    if (banner) {
      banner.hidden = !busy;
      document.getElementById("busy-text").textContent = message || "";
    }
  }

  async function poll() {
    try {
      const resp = await fetch("/api/status", { cache: "no-store" });
      if (resp.ok) {
        const s = await resp.json();
        setBusy(s.busy, s.activity ? s.activity.message : "", s.activity);
        const agent = document.getElementById("agent-state");
        if (agent) {
          agent.className = "agent " + (s.agent_online ? "ok" : "off");
          agent.textContent = s.agent_online ? "Agent running" : "Agent not running";
        }
        // Work just finished: reload to show fresh results (unless the user is mid-edit).
        if (wasBusy && !s.busy && !body.dataset.dirty) {
          window.location.reload();
          return;
        }
        wasBusy = s.busy;
      }
    } catch (e) {
      /* server restarting; try again */
    }
    setTimeout(poll, 2000);
  }

  // Ask before destructive form posts.
  document.querySelectorAll("form[data-confirm]").forEach((form) => {
    form.addEventListener("submit", (ev) => {
      if (!window.confirm(form.dataset.confirm)) ev.preventDefault();
    });
  });

  setBusy(wasBusy, document.getElementById("busy-text")?.textContent, null);
  poll();
  window.DupFinder = { setBusy };
})();
