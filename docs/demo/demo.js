// Static simulator harness for docs/demo/index.html.
// Loads BEFORE app.js, intercepting /api/status and Date.now() so the real parent_web UI
// renders deterministic synthetic snapshots with zero backend.
(() => {
  const snapshots = window.STOPTIME_DEMO_SNAPSHOTS || [];
  if (!snapshots.length) return;

  const byId = new Map(snapshots.map((item) => [item.id, item]));
  const afternoonSequence = ["on_the_way_1", "on_the_way_2", "on_the_way_3", "almost_there", "arrived"];
  let active = byId.get("on_the_way_1") || snapshots[0];
  let playTimer = null;

  const realFetch = window.fetch ? window.fetch.bind(window) : null;
  Date.now = () => Date.parse(active.nowIso);

  window.fetch = async (input, init) => {
    const url = typeof input === "string" ? input : input?.url || "";
    if (url.endsWith("/api/status")) {
      return new Response(JSON.stringify(active.snapshot), {
        status: 200,
        headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
      });
    }
    if (url.endsWith("/api/session")) {
      return new Response(null, { status: 204 });
    }
    if (realFetch) return realFetch(input, init);
    return new Response(null, { status: 404 });
  };

  function setTheme(theme) {
    document.documentElement.dataset.theme = theme;
    const toggle = document.getElementById("demo-theme-toggle");
    if (toggle) {
      const dark = theme === "dark";
      toggle.setAttribute("aria-pressed", String(dark));
      toggle.textContent = dark ? "Dark mode" : "Light mode";
    }
  }

  function stopPlayback() {
    if (playTimer !== null) {
      clearInterval(playTimer);
      playTimer = null;
    }
    const playBtn = document.getElementById("demo-play");
    if (playBtn) {
      playBtn.setAttribute("aria-pressed", "false");
      playBtn.textContent = "Play trip";
    }
  }

  function syncControls() {
    document.querySelectorAll("[data-scenario-group]").forEach((button) => {
      const group = button.getAttribute("data-scenario-group");
      const matches =
        (group === "morning_planning" && active.id === "morning_planning") ||
        (group === "on_the_way" && active.scenario === "on_the_way") ||
        (group === "almost_there" && active.id === "almost_there") ||
        (group === "arrived" && active.id === "arrived");
      button.setAttribute("aria-pressed", String(matches));
    });
    document.querySelectorAll("[data-snapshot-id]").forEach((dot) => {
      dot.setAttribute("aria-pressed", String(dot.getAttribute("data-snapshot-id") === active.id));
    });
    const caption = document.getElementById("demo-stage-caption");
    if (caption) caption.textContent = active.label;
  }

  function selectSnapshot(id, { keepPlaying = false } = {}) {
    const next = byId.get(id);
    if (!next) return;
    if (!keepPlaying) stopPlayback();
    active = next;
    syncControls();
    // Triggers app.js's existing visibilitychange listener to re-fetch /api/status and render().
    document.dispatchEvent(new Event("visibilitychange"));
  }

  function togglePlayback() {
    if (playTimer !== null) {
      stopPlayback();
      return;
    }
    const playBtn = document.getElementById("demo-play");
    if (playBtn) {
      playBtn.setAttribute("aria-pressed", "true");
      playBtn.textContent = "Pause";
    }
    let idx = afternoonSequence.indexOf(active.id);
    if (idx === -1 || idx === afternoonSequence.length - 1) idx = 0;
    selectSnapshot(afternoonSequence[idx], { keepPlaying: true });
    playTimer = setInterval(() => {
      idx = (idx + 1) % afternoonSequence.length;
      selectSnapshot(afternoonSequence[idx], { keepPlaying: true });
    }, 1800);
  }

  const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  setTheme(prefersDark ? "dark" : "light");

  document.addEventListener("DOMContentLoaded", () => {
    setTheme(document.documentElement.dataset.theme || "light");
    syncControls();

    document.querySelectorAll("[data-scenario-group]").forEach((button) => {
      button.addEventListener("click", () => {
        const group = button.getAttribute("data-scenario-group");
        if (group === "on_the_way") selectSnapshot("on_the_way_1");
        else selectSnapshot(group);
      });
    });

    document.querySelectorAll("[data-snapshot-id]").forEach((dot) => {
      dot.addEventListener("click", () => {
        selectSnapshot(dot.getAttribute("data-snapshot-id"));
      });
    });

    const playBtn = document.getElementById("demo-play");
    if (playBtn) playBtn.addEventListener("click", togglePlayback);

    const themeToggle = document.getElementById("demo-theme-toggle");
    if (themeToggle) {
      themeToggle.addEventListener("click", () => {
        const current = document.documentElement.dataset.theme === "dark" ? "dark" : "light";
        setTheme(current === "dark" ? "light" : "dark");
      });
    }

    // In the static preview, let the Alerts panel open read-only without calling backend push APIs.
    const alertsToggle = document.getElementById("alerts-toggle");
    const alertsSettings = document.getElementById("alerts-settings");
    if (alertsToggle && alertsSettings) {
      alertsToggle.addEventListener("click", () => {
        const opening = alertsSettings.hidden;
        alertsSettings.hidden = !opening;
        alertsToggle.setAttribute("aria-expanded", String(opening));
      });
    }

    const signout = document.getElementById("signout");
    if (signout) {
      signout.disabled = true;
      signout.title = "Disabled in the static preview";
    }
  });
})();
