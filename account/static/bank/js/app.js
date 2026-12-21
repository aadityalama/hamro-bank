/* Banking Concurrency Lab — dashboard script (Step 14A/14B). Vanilla JS, no dependencies.
 *
 * Security notes:
 *  - The session cookie is HttpOnly: this script never reads or sends it. The browser
 *    attaches it to the WebSocket handshake automatically (same origin).
 *  - Incoming messages are rendered with textContent only (never innerHTML).
 *  - Live notifications live in memory only; they are NOT a permanent history.
 */
(function () {
  "use strict";

  /* ---------- Mobile navigation drawer ---------- */
  const sidebar = document.getElementById("sidebar");
  const scrim = document.querySelector(".scrim");
  const openButton = document.querySelector("[data-nav-open]");

  function setDrawer(open) {
    if (!sidebar) return;
    sidebar.classList.toggle("is-open", open);
    if (scrim) scrim.hidden = !open;
    if (openButton) openButton.setAttribute("aria-expanded", String(open));
  }
  if (openButton) openButton.addEventListener("click", () => setDrawer(true));
  document.querySelectorAll("[data-nav-close]").forEach((el) => el.addEventListener("click", () => setDrawer(false)));
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") setDrawer(false); });

  /* ---------- Login: prevent double submission ---------- */
  const loginForm = document.querySelector("[data-login-form]");
  if (loginForm) {
    loginForm.addEventListener("submit", () => {
      const button = loginForm.querySelector("[data-submit]");
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
      button.querySelector("[data-submit-label]").textContent = "Signing in…";
    });
  }

  /* ---------- WebSocket notification client ---------- */
  const wsPath = document.body.dataset.wsPath;
  if (!wsPath) {
    // Login and error pages do not connect. Reaching the login page (after logout or an expired
    // session) also forgets this tab's live notification feed (Step 14E, live.js).
    try { window.sessionStorage.removeItem("bankLab.live.v1"); } catch (error) { /* storage blocked */ }
    return;
  }

  const CLOSE_NOT_ALLOWED = 4003;
  const BACKOFF_SECONDS = [1, 2, 4, 8, 16, 30]; // bounded: at most 6 automatic retries
  const MAX_LIVE_ITEMS = 10;
  const seenEventIds = new Set();
  let socket = null;
  let attempt = 0;
  let stopped = false;        // true after logout or authorization rejection
  let retryTimer = null;
  let pingSentAt = null;

  const pingButton = document.querySelector("[data-ws-ping]");
  const retryButtons = document.querySelectorAll("[data-ws-retry]");
  const pingResult = document.querySelector("[data-ws-ping-result]");
  const liveList = document.querySelector("[data-live-list]");
  const liveEmpty = document.querySelector("[data-live-empty]");

  function setStatus(state, label) {
    document.querySelectorAll("[data-ws-status]").forEach((el) => {
      el.dataset.state = state;
      el.title = `Banking event connection: ${label}`;
      const text = el.querySelector("[data-ws-label]");
      if (text) text.textContent = label;
    });
    if (pingButton) pingButton.disabled = state !== "connected";
    if (live()) live().connection(state, label);
  }

  /** Step 14E: live.js (feed, bell, toasts, authoritative refresh). Absent on pages without it. */
  function live() { return window.BankLive && window.BankLive.instance; }
  function showRetry(show) { retryButtons.forEach((button) => { button.hidden = !show; }); }

  function socketUrl() {
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    return `${protocol}//${window.location.host}${wsPath}`;
  }

  function connect() {
    if (stopped) return;
    clearTimeout(retryTimer);
    showRetry(false);
    setStatus("connecting", attempt ? `Reconnecting (${attempt}/${BACKOFF_SECONDS.length})…` : "Connecting…");

    let opened = false;
    socket = new WebSocket(socketUrl());
    socket.addEventListener("open", () => { opened = true; });
    socket.addEventListener("message", (event) => {
      let message;
      try { message = JSON.parse(event.data); } catch (error) { return; }
      if (!message || typeof message !== "object" || Array.isArray(message)) return; // malformed: ignore
      handleMessage(message);
    });
    socket.addEventListener("close", (event) => {
      socket = null;
      if (stopped) { setStatus("disconnected", "Disconnected"); return; }
      if (event.code === CLOSE_NOT_ALLOWED) {
        // The server re-checked our session and refused it: do not keep retrying.
        stopped = true;
        if (live()) live().sessionEnded();
        setStatus("disconnected", "Session ended — sign in again");
        return;
      }
      if (opened) attempt = 0; // a working connection dropped: start the backoff again
      scheduleReconnect();
    });
  }

  function scheduleReconnect() {
    if (attempt >= BACKOFF_SECONDS.length) {
      setStatus("disconnected", "Disconnected");
      showRetry(true);
      return;
    }
    const delay = BACKOFF_SECONDS[attempt] * 1000;
    attempt += 1;
    setStatus("connecting", `Reconnecting in ${delay / 1000}s…`);
    retryTimer = setTimeout(connect, delay);
  }

  function handleMessage(message) {
    switch (message.type) {
      case "connection.established":
        attempt = 0;
        setStatus("connected", "Connected");
        // Events sent while this page was loading or disconnected are not replayed by the server:
        // re-read the authoritative figures instead (no toasts, no sounds for this catch-up).
        if (live()) live().connected();
        break;
      case "pong":
        if (pingResult && pingSentAt !== null) {
          pingResult.textContent = `Pong received in ${Math.round(performance.now() - pingSentAt)} ms`;
          pingSentAt = null;
        }
        break;
      case "banking.deposit.success":
      case "banking.withdrawal.success":
      case "banking.transfer.success":
        addLiveNotification(message);
        break;
      default:
        break; // errors and classroom test events are ignored on the overview
    }
  }

  const SOUND_FOR = {
    "banking.deposit.success": "deposit",
    "banking.withdrawal.success": "withdrawal",
    "banking.transfer.success": "transfer",
  };

  function sounds() { return window.BankSounds && window.BankSounds.instance; }

  function addLiveNotification(event) {
    if (live()) {
      // live.js validates, deduplicates (event_id and reference), stores, toasts and refreshes.
      // One sound only for an event it accepted as new.
      if (live().receive(event) && sounds() && SOUND_FOR[event.type]) sounds().notify(SOUND_FOR[event.type], event.event_id);
      return;
    }
    if (!event.event_id || seenEventIds.has(event.event_id)) return; // deduplicate by event_id
    seenEventIds.add(event.event_id);
    // Only committed successes are ever published (failed or rolled-back operations send nothing).
    if (sounds() && SOUND_FOR[event.type]) sounds().notify(SOUND_FOR[event.type], event.event_id);
    if (!liveList) return;

    const item = document.createElement("li");
    item.className = "live-item";
    const body = document.createElement("div");
    const title = document.createElement("p");
    const strong = document.createElement("strong");
    strong.textContent = `${event.operation || "Banking"} · ${event.amount || ""}`;
    title.appendChild(strong);
    const text = document.createElement("p");
    text.className = "muted";
    text.textContent = `${event.message || ""} (${event.reference || ""})`;
    const time = document.createElement("time");
    time.dateTime = event.timestamp || "";
    time.textContent = event.timestamp ? new Date(event.timestamp).toLocaleTimeString() : "";
    body.append(title, text, time);
    item.appendChild(body);

    liveList.prepend(item);
    while (liveList.children.length > MAX_LIVE_ITEMS) liveList.lastElementChild.remove();
    if (liveEmpty) liveEmpty.hidden = true;
  }

  if (pingButton) {
    pingButton.addEventListener("click", () => {
      if (!socket || socket.readyState !== WebSocket.OPEN) return;
      pingSentAt = performance.now();
      if (pingResult) pingResult.textContent = "Ping sent…";
      socket.send(JSON.stringify({ type: "ping" }));
    });
  }
  retryButtons.forEach((button) => button.addEventListener("click", () => { attempt = 0; connect(); }));

  // Logout: close the socket ourselves and never reconnect from this page.
  document.querySelectorAll("[data-logout-form]").forEach((form) => {
    form.addEventListener("submit", () => {
      stopped = true;
      clearTimeout(retryTimer);
      if (socket) socket.close(1000, "logout");
    });
  });
  window.addEventListener("pagehide", () => { stopped = true; if (socket) socket.close(1000); });

  connect();

  /* ---------- Chat sounds on other dashboard pages ---------- */
  // /chat/ plays its own sounds. Every other dashboard page opens a RECEIVE-ONLY chat socket
  // (?mode=notify: not counted as "online", cannot send) while chat sounds are switched on.
  const chatNotifyPath = document.body.dataset.chatNotifyPath;
  if (chatNotifyPath && sounds()) startChatNotifications(chatNotifyPath, sounds());

  function startChatNotifications(path, soundsApi) {
    let chatSocket = null;
    let chatAttempt = 0;
    let chatTimer = null;
    let chatStopped = false;
    let me = null;
    const wanted = () => { const p = soundsApi.prefs(); return p.enabled && p.chat && p.volume > 0; };

    function open() {
      clearTimeout(chatTimer);
      if (chatStopped || chatSocket || !wanted()) return;
      const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
      const ws = new WebSocket(`${protocol}//${window.location.host}${path}`);
      chatSocket = ws;
      let opened = false;
      ws.addEventListener("open", () => { opened = true; });
      ws.addEventListener("message", (event) => {
        let message;
        try { message = JSON.parse(event.data); } catch (error) { return; }
        if (!message || typeof message !== "object") return;
        if (message.type === "connection.established") { chatAttempt = 0; me = message.username; return; }
        // Live chat messages only; never your own. The server pushes no history on this socket.
        if (message.type === "chat.message" && typeof message.message_id === "string" && me && message.sender !== me) {
          soundsApi.notify("chat", message.message_id);
        }
      });
      ws.addEventListener("close", (event) => {
        if (chatSocket !== ws) return;
        chatSocket = null;
        if (chatStopped || !wanted()) return;
        if (event.code === CLOSE_NOT_ALLOWED) { chatStopped = true; return; }
        if (opened) chatAttempt = 0;
        if (chatAttempt >= BACKOFF_SECONDS.length) return; // give up quietly; a page reload starts again
        chatTimer = setTimeout(open, BACKOFF_SECONDS[chatAttempt++] * 1000);
      });
    }

    function close() {
      clearTimeout(chatTimer);
      const ws = chatSocket;
      chatSocket = null;
      if (ws) ws.close(1000);
    }

    soundsApi.onChange(() => { if (wanted()) open(); else close(); }); // follows the sound settings
    document.querySelectorAll("[data-logout-form]").forEach((form) => form.addEventListener("submit", () => { chatStopped = true; close(); }));
    window.addEventListener("pagehide", () => { chatStopped = true; close(); });
    open();
  }
})();
