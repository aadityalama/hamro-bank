/* Banking Concurrency Lab — notification sounds. Vanilla JS, Web Audio API, no files or libraries.
 *
 * - Tones are synthesised here (short sine/triangle notes with soft envelopes): original sounds,
 *   nothing copied from other products, nothing downloaded.
 * - Preferences live in localStorage ("bankLab.sound.prefs") and follow changes made in other tabs.
 * - Browsers may block audio until the user interacts with the page; the first click, tap or key
 *   press unlocks it. Before that, sounds are skipped (never queued and played late).
 * - One sound per event across tabs: every sound needs an id (chat message_id / banking event_id).
 *   A tab plays only if it is the first to claim that id in localStorage; the claim runs inside a
 *   Web Lock (navigator.locks) where supported, so two tabs cannot claim the same id at once.
 * - Callers decide WHAT deserves a sound (live, not own, not history); this file decides IF and WHERE.
 */
(function (global) {
  "use strict";

  const PREFS_KEY = "bankLab.sound.prefs";
  const PLAYED_KEY = "bankLab.sound.played";
  const PLAYED_TTL_MS = 10 * 60 * 1000;   // remember claimed ids for 10 minutes
  const PLAYED_MAX = 300;
  const DEFAULTS = Object.freeze({ enabled: true, volume: 0.6, chat: true, banking: true });
  const CATEGORY = { chat: "chat", deposit: "banking", withdrawal: "banking", transfer: "banking" };

  // Notes: [frequency Hz, start s, duration s, waveform]. Short (<= 0.45 s) and soft.
  const TONES = {
    chat: [[880.0, 0, 0.12, "sine"], [1318.5, 0.09, 0.22, "sine"]],                                   // rising two-note "ding"
    deposit: [[1046.5, 0, 0.14, "triangle"], [1318.5, 0.07, 0.14, "triangle"], [1568.0, 0.14, 0.26, "triangle"]], // bright up arpeggio
    withdrawal: [[784.0, 0, 0.14, "sine"], [587.3, 0.1, 0.24, "sine"]],                               // gentle step down
    transfer: [[880.0, 0, 0.1, "triangle"], [1174.7, 0.06, 0.1, "triangle"], [1760.0, 0.12, 0.2, "sine"]], // quick upward swoosh
  };

  function clampVolume(v) { const n = Number(v); return Number.isFinite(n) ? Math.min(1, Math.max(0, n)) : DEFAULTS.volume; }

  function cleanPrefs(raw) {
    const p = raw && typeof raw === "object" ? raw : {};
    return {
      enabled: typeof p.enabled === "boolean" ? p.enabled : DEFAULTS.enabled,
      volume: p.volume === undefined ? DEFAULTS.volume : clampVolume(p.volume),
      chat: typeof p.chat === "boolean" ? p.chat : DEFAULTS.chat,
      banking: typeof p.banking === "boolean" ? p.banking : DEFAULTS.banking,
    };
  }

  function create(options) {
    const opts = options || {};
    const win = opts.win || global;
    const storage = opts.storage !== undefined ? opts.storage : safeStorage(win);
    const locks = opts.locks !== undefined ? opts.locks : (win.navigator && win.navigator.locks) || null;
    const AudioContextImpl = opts.AudioContextImpl !== undefined ? opts.AudioContextImpl : (win.AudioContext || win.webkitAudioContext || null);
    const now = opts.now || (() => Date.now());

    let prefs = loadPrefs();
    let ctx = null;
    let master = null;
    let endsAt = 0;                  // audio clock time at which the last scheduled note stops
    const seen = new Set();          // ids handled in this tab (duplicate WebSocket events)
    const listeners = new Set();
    const played = [];               // debug log: [{ kind, id, test }]

    function loadPrefs() {
      try { return cleanPrefs(JSON.parse(storage && storage.getItem(PREFS_KEY))); } catch (error) { return cleanPrefs(null); }
    }

    function savePrefs() {
      try { if (storage) storage.setItem(PREFS_KEY, JSON.stringify(prefs)); } catch (error) { /* private mode: keep in memory */ }
    }

    function emit() { listeners.forEach((fn) => { try { fn(getPrefs()); } catch (error) { /* ignore */ } }); }

    function getPrefs() { return { ...prefs }; }

    function setPrefs(patch) {
      prefs = cleanPrefs({ ...prefs, ...patch });
      savePrefs();
      applyVolume();
      emit();
    }

    // Another tab changed the preferences.
    if (win.addEventListener) {
      win.addEventListener("storage", (event) => {
        if (event.key !== PREFS_KEY) return;
        prefs = loadPrefs();
        applyVolume();
        emit();
      });
    }

    /* ----- audio ----- */

    function ensureContext() {
      if (ctx || !AudioContextImpl) return ctx;
      try {
        ctx = new AudioContextImpl();
        master = ctx.createGain();
        master.connect(ctx.destination);
        applyVolume();
        if ("onstatechange" in ctx) ctx.onstatechange = () => emit(); // e.g. "suspended" -> "running"
      } catch (error) {
        ctx = null;
      }
      return ctx;
    }

    function applyVolume() {
      if (master) master.gain.value = prefs.volume * prefs.volume; // perceptual curve
    }

    /** Call from a user gesture. Resolves true when audio can play. */
    function unlock() {
      const c = ensureContext();
      if (!c) return Promise.resolve(false);
      if (c.state === "running") return Promise.resolve(true);
      try {
        return Promise.resolve(c.resume()).then(() => c.state === "running", () => false);
      } catch (error) {
        return Promise.resolve(false);
      }
    }

    function ready() { return !!ctx && ctx.state === "running"; }

    function playTone(kind) {
      if (!ready() || !TONES[kind]) return false;
      const t0 = ctx.currentTime + 0.01;
      for (const [freq, start, duration, wave] of TONES[kind]) {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = wave;
        osc.frequency.value = freq;
        const at = t0 + start;
        gain.gain.setValueAtTime(0.0001, at);
        gain.gain.exponentialRampToValueAtTime(0.28, at + 0.012);          // soft attack
        gain.gain.exponentialRampToValueAtTime(0.0001, at + duration);     // smooth decay
        osc.connect(gain);
        gain.connect(master);
        osc.start(at);
        osc.stop(at + duration + 0.02);
        endsAt = Math.max(endsAt, at + duration + 0.02);
      }
      return true;
    }

    /* ----- one sound per event across tabs ----- */

    function claimInStorage(id) {
      if (!storage) return true;
      try {
        const t = now();
        let map = {};
        try { map = JSON.parse(storage.getItem(PLAYED_KEY)) || {}; } catch (error) { map = {}; }
        const fresh = {};
        for (const [key, at] of Object.entries(map)) if (typeof at === "number" && t - at < PLAYED_TTL_MS) fresh[key] = at;
        if (fresh[id]) return false;                     // another tab already played it
        fresh[id] = t;
        const keys = Object.keys(fresh);
        if (keys.length > PLAYED_MAX) keys.sort((a, b) => fresh[a] - fresh[b]).slice(0, keys.length - PLAYED_MAX).forEach((k) => delete fresh[k]);
        storage.setItem(PLAYED_KEY, JSON.stringify(fresh));
        return true;
      } catch (error) {
        return true; // storage unavailable: play in this tab
      }
    }

    function claim(id) {
      if (locks && typeof locks.request === "function") {
        // The lock makes read-check-write atomic across tabs of this site.
        return locks.request(`bankLab-sound-${id}`, () => claimInStorage(id)).catch(() => claimInStorage(id));
      }
      return Promise.resolve(claimInStorage(id));
    }

    function allowed(kind) {
      const category = CATEGORY[kind];
      return !!category && prefs.enabled && prefs.volume > 0 && prefs[category];
    }

    /** Milliseconds until the sound playing in this page ends (0 = silent). */
    function remaining() { return ready() ? Math.max(0, (endsAt - ctx.currentTime) * 1000) : 0; }

    /**
     * A live event happened. Plays at most once per id across all tabs.
     * Resolves to true if this tab played the sound.
     */
    async function notify(kind, id) {
      if (!id || !allowed(kind)) return false;
      const key = `${CATEGORY[kind]}:${id}`;
      if (seen.has(key)) return false;               // duplicate event in this tab
      seen.add(key);
      if (seen.size > 1000) seen.delete(seen.values().next().value);
      if (!ready()) return false;                    // audio still locked here: leave it to an unlocked tab
      if (!(await claim(key))) return false;
      if (!allowed(kind) || !playTone(kind)) return false;
      played.push({ kind, id, test: false });
      return true;
    }

    /** Test button: a user gesture, so unlock first; plays at the current volume even when muted. */
    async function test(kind) {
      await unlock();
      const ok = playTone(kind || "chat");
      if (ok) played.push({ kind: kind || "chat", id: null, test: true });
      return ok;
    }

    // Create the context now: browsers that allow audio on this site start it straight away
    // (useful right after moving to another dashboard page); others keep it suspended until a gesture.
    if (opts.eager !== false) ensureContext();

    // Unlock on the first user interaction anywhere on the page.
    if (win.addEventListener) {
      const gesture = () => { unlock().then(() => emit()); };
      ["pointerdown", "keydown", "touchend"].forEach((type) => win.addEventListener(type, gesture, { capture: true, passive: true }));
    }

    return {
      notify, test, unlock, ready, allowed, remaining, prefs: getPrefs, setPrefs,
      onChange(fn) { listeners.add(fn); return () => listeners.delete(fn); },
      audioState: () => (ctx ? ctx.state : (AudioContextImpl ? "not-started" : "unsupported")),
      debug: { played: () => played.slice(), tones: () => JSON.parse(JSON.stringify(TONES)) },
    };
  }

  function safeStorage(win) {
    try { return win.localStorage || null; } catch (error) { return null; }
  }

  /* ---------- the compact settings control in the top bar ---------- */

  function bindControls(root, sounds) {
    const q = (name) => root.querySelector(`[data-sound-${name}]`);
    const toggle = q("toggle"), panel = q("panel"), enabled = q("enabled"), volume = q("volume"), volumeValue = q("volume-value"),
      chat = q("chat"), banking = q("banking"), status = q("status"), icon = q("icon");
    const doc = root.ownerDocument;

    function render() {
      const p = sounds.prefs();
      enabled.checked = p.enabled;
      volume.value = String(Math.round(p.volume * 100));
      volumeValue.textContent = `${Math.round(p.volume * 100)}%`;
      chat.checked = p.chat;
      banking.checked = p.banking;
      [volume, chat, banking].forEach((el) => { el.disabled = !p.enabled; });
      const muted = !p.enabled || p.volume === 0;
      toggle.dataset.muted = String(muted);
      toggle.setAttribute("aria-label", muted ? "Sound settings (muted)" : "Sound settings");
      toggle.title = muted ? "Sounds muted" : "Sound settings";
      if (icon) icon.setAttribute("href", muted ? "#i-volume-off" : "#i-volume");
      let text;
      const state = sounds.audioState();
      if (state === "unsupported") text = "This browser cannot play notification sounds.";
      else if (!p.enabled) text = "Muted. No notification sounds will play.";
      else if (p.volume === 0) text = "Volume is 0.";
      else if (!sounds.ready()) text = "Sounds start after your first click or key press on the page.";
      else text = "Sound on. One sound per event, even with several tabs open.";
      status.textContent = text;
    }

    function setOpen(open, returnFocus) {
      panel.hidden = !open;
      toggle.setAttribute("aria-expanded", String(open));
      if (open) render();
      if (!open && returnFocus) toggle.focus();
    }

    toggle.addEventListener("click", () => setOpen(panel.hidden, false));
    doc.addEventListener("keydown", (event) => { if (event.key === "Escape" && !panel.hidden) setOpen(false, true); });
    doc.addEventListener("click", (event) => { if (!panel.hidden && !root.contains(event.target)) setOpen(false, false); });
    enabled.addEventListener("change", () => sounds.setPrefs({ enabled: enabled.checked }));
    volume.addEventListener("input", () => sounds.setPrefs({ volume: Number(volume.value) / 100 }));
    chat.addEventListener("change", () => sounds.setPrefs({ chat: chat.checked }));
    banking.addEventListener("change", () => sounds.setPrefs({ banking: banking.checked }));
    root.querySelectorAll("[data-sound-test]").forEach((button) => {
      button.addEventListener("click", () => { sounds.test(button.dataset.soundTest).then(render); });
    });
    sounds.onChange(render);
    render();
  }

  global.BankSounds = { create, bindControls, cleanPrefs, TONES, PREFS_KEY, PLAYED_KEY, DEFAULTS };

  // One shared instance per page (dashboard pages only: they carry the settings control).
  if (global.document) {
    const root = global.document.querySelector("[data-sound-root]");
    if (root && !root.hasAttribute("data-sound-manual")) {
      global.BankSounds.instance = create();
      const start = () => bindControls(root, global.BankSounds.instance);
      if (global.document.readyState === "loading") global.document.addEventListener("DOMContentLoaded", start); else start();
    }
  }
})(window);
