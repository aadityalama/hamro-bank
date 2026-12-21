/* Banking Concurrency Lab — Staff Chat client (Single Room Chat practical, Step 3).
 * Vanilla JS, no dependencies.
 *
 * Data sources (both already built in Steps 1 and 2):
 *   /ws/chat/            live events: connection.established, chat.message, error, pong
 *   /api/chat/history/   saved messages, newest page first, cursor = next_before
 *   Step 4 (same socket, opt-in with presence.subscribe): presence.state, presence.unavailable, typing
 *
 * Rules this file follows:
 *  - User content is rendered with textContent only, never parsed as HTML.
 *  - A message is shown only after the server confirms it (its broadcast, or the history API).
 *    No optimistic bubbles, no delivered or read receipts, no presence or fake activity.
 *  - Messages are stored by message_id, so a message seen twice (live and in history) is shown once.
 *  - Uncertain messages (connection lost before confirmation) are never resent automatically.
 *  - The session cookie is HttpOnly: the browser sends it; this script never reads it.
 */
(function (global) {
  "use strict";

  const CLOSE_NOT_ALLOWED = 4003;
  const BACKOFF_SECONDS = [1, 2, 4, 8, 16, 30]; // bounded: at most 6 automatic retries
  const MAX_LENGTH = 1000;
  const PAGE_SIZE = 50;
  const NEAR_BOTTOM_PX = 80;
  const RECONCILE_MAX_PAGES = 5;         // pages fetched to close a gap after a reconnect
  const PENDING_TIMEOUT_MS = 10000;      // no confirmation by then: check the history
  const FIRST_CONNECT_GRACE_MS = 4000;   // load history anyway if the socket is slow
  const GROUP_WINDOW_MS = 5 * 60 * 1000; // consecutive messages from one sender are grouped
  const TYPING_REFRESH_MS = 3000;        // while typing, re-send typing.start at most this often
  const TYPING_IDLE_MS = 4000;           // no keystroke for this long: send typing.stop
  const TYPING_EXPIRE_MS = 6000;         // others' indicator disappears if not refreshed (lost stop)
  // Same rule as the server: control characters other than newline and tab are rejected.
  const DISALLOWED_CONTROL = /[\u0000-\u0008\u000B-\u001F\u007F-\u009F]/;

  /* ---------- Pure helpers (exported for tests) ---------- */

  function codePointLength(text) { return Array.from(text).length; }

  /** Sort key in microseconds from the server's ISO-8601 timestamp (keeps microsecond order). */
  function timeKey(iso) {
    const match = /^(.+T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$/.exec(String(iso || ""));
    if (!match) return 0;
    const ms = Date.parse(match[1] + (match[3] || "Z"));
    if (Number.isNaN(ms)) return 0;
    const micros = Number(((match[2] || "") + "000000").slice(0, 6));
    return ms * 1000 + micros;
  }

  function initials(name) {
    const parts = String(name || "?").split(/[\s._\-@]+/).filter(Boolean);
    if (!parts.length) return "?";
    // First and last part, so "chat-check-alpha" (CA) and "chat-check-bravo" (CB) stay distinguishable.
    const letters = parts.length > 1 ? Array.from(parts[0])[0] + Array.from(parts[parts.length - 1])[0] : Array.from(parts[0]).slice(0, 2).join("");
    return letters.toUpperCase();
  }

  function validateDraft(raw) {
    const text = String(raw || "").trim();
    const length = codePointLength(text);
    if (!length) return { ok: false, text, length, reason: "empty" };
    if (length > MAX_LENGTH) return { ok: false, text, length, reason: `Message too long: ${length} / ${MAX_LENGTH} characters.` };
    if (DISALLOWED_CONTROL.test(text)) return { ok: false, text, length, reason: "Message contains unsupported control characters." };
    return { ok: true, text, length, reason: "" };
  }

  /** ws: on http pages, wss: on https pages, same host as the page (the session cookie goes along). */
  function buildSocketUrl(location, path) {
    if (/^wss?:\/\//.test(path)) return path;
    const protocol = location.protocol === "https:" ? "wss:" : "ws:";
    return `${protocol}//${location.host}${path}`;
  }

  function isValidMessage(m) {
    return m && typeof m === "object" && typeof m.message_id === "string" && m.message_id &&
      typeof m.sender === "string" && typeof m.message === "string" && typeof m.timestamp === "string";
  }

  /* ---------- Chat controller ---------- */

  function create(options) {
    const root = options.root;
    const doc = root.ownerDocument;
    const win = doc.defaultView;
    const WebSocketImpl = options.WebSocketImpl || win.WebSocket;
    const fetchImpl = options.fetchImpl || win.fetch.bind(win);
    const setTimer = options.setTimeout || win.setTimeout.bind(win);
    const clearTimer = options.clearTimeout || win.clearTimeout.bind(win);
    const now = options.now || (() => new Date());
    const username = options.username || "";
    const historyUrl = options.historyUrl;
    const loginUrl = options.loginUrl || "/login/";

    const el = (name) => root.querySelector(`[data-chat-${name}]`);
    const ui = {
      status: el("status"), statusLabel: el("status-label"), reconnect: el("reconnect"), notice: el("notice"),
      scroll: el("scroll"), list: el("list"), state: el("state"), older: el("older"), beginning: el("beginning"),
      jump: el("jump"), jumpLabel: el("jump-label"), form: el("form"), input: el("input"), send: el("send"),
      counter: el("counter"), composerStatus: el("composer-status"),
      typing: el("typing"), members: el("members"), membersList: el("members-list"), membersNote: el("members-note"),
      onlineCount: el("online-count"), onlineToggle: el("online-toggle"), onlineToggleLabel: el("online-toggle-label"),
    };

    // Messages by id, plus an insertion counter used only to break exact timestamp ties.
    const messages = new Map();
    let sequence = 0;

    let socket = null;
    let attempt = 0;
    let stopped = false;           // logout, 4003, 401/403 or destroy: never reconnect
    let retryTimer = null;
    let graceTimer = null;
    let pendingTimer = null;
    let connectedOnce = false;
    let wasConnected = false;      // a connection.established was received on the current socket
    let initialLoaded = false;
    let initialLoading = false;
    let initialStartedLive = false; // the first history request began while subscribed to live events
    let reconcileAfterLoad = false;
    let syncing = false;           // history requests in flight: live events are buffered
    const buffer = [];
    let olderCursor = null;
    let hasOlder = false;
    let loadingOlder = false;
    let unseen = 0;
    let pending = null;            // { text, knownIds, uncertain, verifying }
    let pingSentAt = null;
    let lastPongMs = null;
    let destroyed = false;
    const listeners = [];
    // Step 4: presence and typing
    let presence = null;           // latest snapshot: { version, online_count, members }
    let presenceVersion = -1;
    let presenceNote = "Online status appears when the live chat is connected.";
    const typers = new Map();      // username -> expiry timer id
    let typingActive = false;
    let typingSentAt = 0;
    let typingIdleTimer = null;

    function on(target, type, handler, opts) {
      target.addEventListener(type, handler, opts);
      listeners.push(() => target.removeEventListener(type, handler, opts));
    }

    /* ----- status, notices, states ----- */

    function setStatus(state, label) {
      if (ui.status) ui.status.dataset.state = state;
      if (ui.statusLabel) ui.statusLabel.textContent = label;
    }

    /** Show a notice. parts: strings, or {link, href} / {button, onClick} objects. */
    function notice(tone, ...parts) {
      if (!ui.notice) return;
      ui.notice.replaceChildren();
      if (!tone) { ui.notice.hidden = true; delete ui.notice.dataset.tone; return; }
      ui.notice.dataset.tone = tone;
      for (const part of parts) {
        if (typeof part === "string") {
          const span = doc.createElement("span");
          span.textContent = part;
          ui.notice.appendChild(span);
        } else if (part && part.link) {
          const a = doc.createElement("a");
          a.href = part.href;
          a.textContent = part.link;
          ui.notice.appendChild(a);
        } else if (part && part.button) {
          const b = doc.createElement("button");
          b.type = "button";
          b.className = "btn btn-secondary btn-sm";
          b.textContent = part.button;
          b.addEventListener("click", part.onClick);
          ui.notice.appendChild(b);
        }
      }
      ui.notice.hidden = false;
    }

    function composerStatus(tone, text) {
      if (!ui.composerStatus) return;
      ui.composerStatus.textContent = text || "";
      if (tone) ui.composerStatus.dataset.tone = tone; else delete ui.composerStatus.dataset.tone;
    }

    function showState(kind, title, detail, action) {
      if (!ui.state) return;
      ui.state.replaceChildren();
      if (!kind) { ui.state.hidden = true; return; }
      const box = doc.createElement("div");
      box.className = "empty-state compact";
      box.dataset.kind = kind;
      if (kind === "loading") {
        const spin = doc.createElement("span");
        spin.className = "chat-spinner";
        spin.setAttribute("aria-hidden", "true");
        box.appendChild(spin);
      }
      const heading = doc.createElement(kind === "loading" ? "p" : "h3");
      heading.textContent = title;
      if (kind === "loading") heading.className = "muted";
      box.appendChild(heading);
      if (detail) {
        const p = doc.createElement("p");
        p.className = "muted small";
        p.textContent = detail;
        box.appendChild(p);
      }
      if (action) {
        const b = doc.createElement("button");
        b.type = "button";
        b.className = "btn btn-secondary btn-sm";
        b.textContent = action.label;
        b.addEventListener("click", action.onClick);
        box.appendChild(b);
      }
      ui.state.appendChild(box);
      ui.state.hidden = false;
    }

    function refreshEmptyState() {
      if (!initialLoaded) return;
      if (messages.size) showState(null);
      else showState("empty", "No messages yet", "Messages sent by staff in the General Room will appear here.");
    }

    /* ----- message store and rendering ----- */

    function sortedMessages() {
      return Array.from(messages.values()).sort((a, b) => (a.key - b.key) || (a.seq - b.seq));
    }

    /** Merge server-confirmed messages. Returns the list of newly added ones. */
    function merge(list) {
      const added = [];
      for (const raw of list) {
        if (!isValidMessage(raw) || messages.has(raw.message_id)) continue; // dedupe by message_id
        const record = {
          id: raw.message_id, sender: raw.sender, text: raw.message, timestamp: raw.timestamp,
          key: timeKey(raw.timestamp), seq: sequence++,
        };
        messages.set(record.id, record);
        added.push(record);
      }
      return added;
    }

    function dayLabel(date) {
      const today = now();
      const startOf = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
      const diffDays = Math.round((startOf(today) - startOf(date)) / 86400000);
      if (diffDays === 0) return "Today";
      if (diffDays === 1) return "Yesterday";
      return date.toLocaleDateString(undefined, { weekday: "short", year: "numeric", month: "short", day: "numeric" });
    }

    function sameDay(a, b) {
      return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
    }

    function buildMessage(record, continued) {
      const date = new Date(record.key / 1000);
      const own = record.sender === username;
      const item = doc.createElement("li");
      item.className = "chat-msg" + (own ? " is-own" : "") + (continued ? " is-cont" : "");
      item.dataset.messageId = record.id;

      const avatar = doc.createElement("span");
      avatar.className = "avatar";
      avatar.setAttribute("aria-hidden", "true");
      avatar.textContent = initials(record.sender);

      const wrap = doc.createElement("div");
      wrap.className = "chat-bubble-wrap";
      const meta = doc.createElement("p");
      meta.className = "chat-meta";
      const name = doc.createElement("strong");
      name.textContent = own ? `${record.sender} (you)` : record.sender;
      const time = doc.createElement("time");
      time.dateTime = record.timestamp;
      time.title = date.toLocaleString();
      time.textContent = date.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
      meta.append(name, time);

      const bubble = doc.createElement("p");
      bubble.className = "chat-bubble";
      bubble.textContent = record.text; // safe: never parsed as HTML
      if (continued) {
        // Grouped messages hide the visible meta line; keep sender and time for screen readers.
        const sr = doc.createElement("span");
        sr.className = "sr-only";
        sr.textContent = `${record.sender}, ${time.textContent}: `;
        bubble.prepend(sr);
      }

      wrap.append(meta, bubble);
      item.append(avatar, wrap);
      return item;
    }

    function distanceFromBottom() {
      const s = ui.scroll;
      return s.scrollHeight - s.scrollTop - s.clientHeight;
    }

    function isNearBottom() { return distanceFromBottom() <= NEAR_BOTTOM_PX; }

    function scrollToBottom() {
      ui.scroll.scrollTop = ui.scroll.scrollHeight;
      unseen = 0;
      updateJump();
    }

    function updateJump() {
      if (!ui.jump) return;
      ui.jump.hidden = unseen === 0;
      if (ui.jumpLabel) ui.jumpLabel.textContent = unseen === 1 ? "1 new message" : `${unseen} new messages`;
    }

    function renderList() {
      const fragment = doc.createDocumentFragment();
      let previous = null;
      for (const record of sortedMessages()) {
        const date = new Date(record.key / 1000);
        const prevDate = previous ? new Date(previous.key / 1000) : null;
        if (!prevDate || !sameDay(prevDate, date)) {
          const sep = doc.createElement("li");
          sep.className = "chat-date";
          sep.setAttribute("role", "separator");
          sep.textContent = dayLabel(date);
          fragment.appendChild(sep);
          previous = null;
        }
        const continued = !!previous && previous.sender === record.sender && (record.key - previous.key) / 1000 < GROUP_WINDOW_MS;
        fragment.appendChild(buildMessage(record, continued));
        previous = record;
      }
      ui.list.replaceChildren(fragment);
      refreshEmptyState();
      updateOlderControls();
    }

    /** Render after new messages arrived at the bottom. */
    function renderAppended(added) {
      if (!added.length) return;
      const stick = isNearBottom();
      renderList();
      const ownArrived = added.some((m) => m.sender === username);
      if (stick || ownArrived) {
        scrollToBottom();
      } else {
        unseen += added.length;
        updateJump();
      }
    }

    function updateOlderControls() {
      if (ui.older) {
        ui.older.hidden = !initialLoaded || !hasOlder;
        ui.older.disabled = loadingOlder;
        ui.older.textContent = loadingOlder ? "Loading older messages…" : "Load older messages";
      }
      if (ui.beginning) ui.beginning.hidden = !initialLoaded || hasOlder || messages.size === 0;
    }

    function playChatSound(id) {
      const sounds = options.sounds || (global.BankSounds && global.BankSounds.instance);
      if (sounds) sounds.notify("chat", id);
    }

    /* ----- presence and typing (Step 4) ----- */

    function renderPresence() {
      const live = !!presence;
      const label = live ? `${presence.online_count} online` : "Status paused";
      if (ui.onlineCount) ui.onlineCount.textContent = live ? `${presence.online_count} online` : "—";
      if (ui.onlineToggleLabel) ui.onlineToggleLabel.textContent = label;
      if (ui.onlineToggle) ui.onlineToggle.dataset.state = live ? "live" : "paused";
      if (ui.membersNote) {
        ui.membersNote.textContent = live ? "" : presenceNote;
        ui.membersNote.hidden = live;
      }
      if (!ui.membersList) return;
      if (!live) { ui.membersList.replaceChildren(); return; }
      const sorted = presence.members.slice().sort((a, b) =>
        (Number(b.online) - Number(a.online)) || (a.name || a.username).localeCompare(b.name || b.username));
      const fragment = doc.createDocumentFragment();
      for (const member of sorted) {
        const item = doc.createElement("li");
        item.className = "chat-member" + (member.online ? " is-online" : " is-offline");
        item.dataset.username = member.username;
        const avatar = doc.createElement("span");
        avatar.className = "avatar";
        avatar.setAttribute("aria-hidden", "true");
        avatar.textContent = initials(member.username);
        const dot = doc.createElement("span");
        dot.className = "presence-dot";
        avatar.appendChild(dot);
        const text = doc.createElement("span");
        text.className = "chat-member-text";
        const name = doc.createElement("strong");
        name.textContent = (member.name || member.username) + (member.username === username ? " (you)" : "");
        text.appendChild(name);
        if (member.name) {
          const handle = doc.createElement("small");
          handle.textContent = member.username;
          text.appendChild(handle);
        }
        const status = doc.createElement("span");
        status.className = "chat-member-status";
        status.textContent = member.online ? "Online" : "Offline";
        item.append(avatar, text, status);
        fragment.appendChild(item);
      }
      ui.membersList.replaceChildren(fragment);
    }

    function applyPresence(message) {
      if (typeof message.version !== "number" || !Array.isArray(message.members)) return;
      if (message.version < presenceVersion) return; // an older snapshot arrived late: ignore it
      presenceVersion = message.version;
      const members = message.members.filter((m) => m && typeof m.username === "string")
        .map((m) => ({ username: m.username, name: typeof m.name === "string" ? m.name : "", online: m.online === true }));
      presence = { version: message.version, online_count: members.filter((m) => m.online).length, members };
      // Someone who went offline cannot still be typing.
      for (const member of members) if (!member.online) clearTyper(member.username);
      renderPresence();
      renderTyping();
    }

    function pausePresence(note) {
      presence = null;
      presenceVersion = -1;
      presenceNote = note;
      for (const name of Array.from(typers.keys())) clearTyper(name);
      renderPresence();
      renderTyping();
    }

    function clearTyper(name) {
      if (!typers.has(name)) return;
      clearTimer(typers.get(name));
      typers.delete(name);
    }

    function onTyping(message) {
      const name = message.username;
      if (typeof name !== "string" || !name || name === username) return; // never show yourself
      clearTyper(name);
      if (message.typing === true) {
        typers.set(name, setTimer(() => { typers.delete(name); renderTyping(); }, TYPING_EXPIRE_MS));
      }
      renderTyping();
    }

    function renderTyping() {
      if (!ui.typing) return;
      const names = Array.from(typers.keys()).sort();
      let text = "";
      if (names.length === 1) text = `${names[0]} is typing…`;
      else if (names.length === 2) text = `${names[0]} and ${names[1]} are typing…`;
      else if (names.length > 2) text = "Several people are typing…";
      ui.typing.textContent = text;
      ui.typing.hidden = !text;
    }

    function sendFrame(frame) {
      if (!connectionOpen()) return false;
      try { socket.send(JSON.stringify(frame)); return true; } catch (error) { return false; }
    }

    /** Called on every keystroke in the composer. Sends typing.start (throttled) and schedules typing.stop. */
    function noteTyping() {
      if (!connectionOpen() || !presence) return;
      if (!validateDraft(ui.input.value).length) { stopTyping(); return; }
      const t = now().getTime();
      if (!typingActive || t - typingSentAt >= TYPING_REFRESH_MS) {
        if (sendFrame({ type: "typing.start" })) { typingActive = true; typingSentAt = t; }
      }
      clearTimer(typingIdleTimer);
      typingIdleTimer = setTimer(stopTyping, TYPING_IDLE_MS);
    }

    function stopTyping() {
      clearTimer(typingIdleTimer);
      if (!typingActive) return;
      typingActive = false;
      sendFrame({ type: "typing.stop" });
    }

    function setMembersOpen(open, returnFocus) {
      if (!ui.members || !ui.onlineToggle) return;
      ui.members.classList.toggle("is-open", open);
      ui.onlineToggle.setAttribute("aria-expanded", String(open));
      if (!open && returnFocus) ui.onlineToggle.focus();
    }

    /* ----- history API ----- */

    class HistoryError extends Error {
      constructor(status, message) { super(message); this.status = status; }
    }

    async function fetchHistory(before, limit) {
      const params = new URLSearchParams({ limit: String(limit || PAGE_SIZE) });
      if (before) params.set("before", before);
      let response;
      try {
        response = await fetchImpl(`${historyUrl}?${params}`, {
          credentials: "same-origin", cache: "no-store", headers: { Accept: "application/json" },
        });
      } catch (error) {
        throw new HistoryError(0, "Network error while loading the chat history.");
      }
      if (response.status === 401) { sessionEnded(); throw new HistoryError(401, "Session ended."); }
      if (response.status === 403) { notAllowed(); throw new HistoryError(403, "Staff only."); }
      if (!response.ok) throw new HistoryError(response.status, `The chat history could not be loaded (HTTP ${response.status}).`);
      let data;
      try { data = await response.json(); } catch (error) { throw new HistoryError(response.status, "The chat history response was not valid JSON."); }
      if (!data || !Array.isArray(data.messages)) throw new HistoryError(response.status, "Unexpected chat history response.");
      return data;
    }

    function flushBuffer() {
      const events = buffer.splice(0, buffer.length);
      const added = merge(events);
      for (const record of added) checkPendingConfirmation(record);
      return added;
    }

    async function loadInitial() {
      if (initialLoaded || initialLoading || stopped) return;
      initialLoading = true;
      initialStartedLive = wasConnected;
      syncing = true;
      clearTimer(graceTimer);
      showState("loading", "Loading messages…");
      try {
        const data = await fetchHistory(null, PAGE_SIZE);
        if (destroyed) return;
        merge(data.messages);
        olderCursor = data.next_before || null;
        hasOlder = !!(data.has_more && olderCursor);
        initialLoaded = true;
        syncing = false;
        flushBuffer();
        renderList();
        scrollToBottom();
        if (pending) resolvePending();
        if (reconcileAfterLoad) { reconcileAfterLoad = false; reconcile(); }
      } catch (error) {
        syncing = false;
        reconcileAfterLoad = false;
        if (error.status === 401 || error.status === 403) return;
        showState("error", "Messages could not be loaded", error.message, { label: "Try again", onClick: () => loadInitial() });
      } finally {
        initialLoading = false;
      }
    }

    /** The first message whose text is visible in the scroll area, with its bubble's position. */
    function visibleAnchor() {
      const top = ui.scroll.getBoundingClientRect().top;
      for (const item of ui.list.querySelectorAll(".chat-msg")) {
        const rect = item.querySelector(".chat-bubble").getBoundingClientRect();
        if (rect.bottom > top) return { id: item.dataset.messageId, top: rect.top };
      }
      return null;
    }

    async function loadOlder() {
      if (!hasOlder || !olderCursor || loadingOlder) return;
      loadingOlder = true;
      updateOlderControls();
      const s = ui.scroll;
      try {
        const data = await fetchHistory(olderCursor, PAGE_SIZE);
        if (destroyed) return;
        // Keep the message the reader is looking at in the same place. Anchor on its bubble (the text):
        // the message itself can change shape when it joins a group with the older messages above it.
        const anchor = visibleAnchor();
        merge(data.messages);
        olderCursor = data.next_before || null;
        hasOlder = !!(data.has_more && olderCursor);
        loadingOlder = false;
        renderList();
        if (anchor) {
          const bubble = ui.list.querySelector(`[data-message-id="${CSS.escape(anchor.id)}"] .chat-bubble`);
          if (bubble) s.scrollTop += bubble.getBoundingClientRect().top - anchor.top;
        }
      } catch (error) {
        loadingOlder = false;
        updateOlderControls();
        if (error.status !== 401 && error.status !== 403) notice("error", "Older messages could not be loaded. ", error.message);
      }
    }

    /**
     * After a reconnect: fetch the newest pages until they overlap what is already shown,
     * so messages sent while this browser was offline appear exactly once.
     */
    async function reconcile() {
      if (!initialLoaded) return loadInitial();
      if (syncing) return;
      syncing = true;
      try {
        const collected = [];
        let before = null;
        let overlap = messages.size === 0;
        let lastPage = null;
        for (let page = 0; page < RECONCILE_MAX_PAGES; page += 1) {
          const data = await fetchHistory(before, PAGE_SIZE);
          if (destroyed) return;
          lastPage = data;
          collected.push(...data.messages);
          if (data.messages.some((m) => messages.has(m.message_id))) { overlap = true; break; }
          if (!data.has_more || !data.next_before) { overlap = true; break; }
          before = data.next_before;
        }
        if (!overlap) {
          // Too many missed messages to stitch together: show the newest ones as a fresh view.
          messages.clear();
          olderCursor = lastPage ? lastPage.next_before : null;
          hasOlder = !!olderCursor;
          notice("info", "Many messages arrived while you were offline. The latest ones are shown; use “Load older messages” to see the rest.");
        }
        const added = merge(collected);
        syncing = false;
        added.push(...flushBuffer());
        if (!overlap) { renderList(); scrollToBottom(); } else renderAppended(added);
        if (pending) resolvePending();
      } catch (error) {
        syncing = false;
        renderAppended(flushBuffer());
        if (error.status !== 401 && error.status !== 403) {
          notice("warning", "Reconnected, but missed messages could not be checked. ",
            { button: "Check again", onClick: () => { notice(null); reconcile(); } });
        }
      }
    }

    /* ----- WebSocket ----- */

    function socketUrl() { return buildSocketUrl(win.location, options.wsPath || "/ws/chat/"); }

    function connect() {
      if (stopped || destroyed) return;
      clearTimer(retryTimer);
      if (ui.reconnect) ui.reconnect.hidden = true;
      setStatus("connecting", attempt ? `Reconnecting (${attempt}/${BACKOFF_SECONDS.length})…` : "Connecting…");
      updateComposer();

      let opened = false;
      wasConnected = false;
      const ws = new WebSocketImpl(socketUrl());
      socket = ws;
      ws.addEventListener("open", () => { opened = true; });
      ws.addEventListener("message", (event) => {
        if (socket !== ws) return;
        let message;
        try { message = JSON.parse(event.data); } catch (error) { return; }
        if (message && typeof message === "object") handleMessage(message);
      });
      ws.addEventListener("close", (event) => {
        if (socket !== ws) return;
        socket = null;
        wasConnected = false;
        typingActive = false;
        clearTimer(typingIdleTimer);
        pausePresence("Reconnecting… online status is paused until the live chat is back.");
        markPendingUncertain();
        updateComposer();
        if (stopped) { setStatus("disconnected", "Disconnected"); return; }
        if (event.code === CLOSE_NOT_ALLOWED) { sessionEnded(); return; }
        if (!initialLoaded && !initialLoading) loadInitial(); // show saved messages while offline
        if (opened) attempt = 0; // a working connection dropped: restart the backoff
        else if (initialLoaded) probeSession(); // handshake refused? (signed out in another tab)
        scheduleReconnect();
      });
    }

    async function probeSession() {
      try { await fetchHistory(null, 1); } catch (error) { /* 401/403 stop the client; others: keep retrying */ }
    }

    function scheduleReconnect() {
      if (stopped) return;
      if (attempt >= BACKOFF_SECONDS.length) {
        setStatus("disconnected", "Disconnected");
        if (ui.reconnect) ui.reconnect.hidden = false;
        notice("error", "Live chat is disconnected. Saved messages are still shown. ",
          { button: "Reconnect", onClick: manualReconnect });
        return;
      }
      const delay = BACKOFF_SECONDS[attempt] * 1000;
      attempt += 1;
      setStatus("connecting", `Reconnecting in ${delay / 1000}s…`);
      retryTimer = setTimer(connect, delay);
    }

    function manualReconnect() {
      if (stopped) return;
      notice(null);
      attempt = 0;
      connect();
    }

    function handleMessage(message) {
      switch (message.type) {
        case "connection.established": {
          attempt = 0;
          wasConnected = true;
          const reconnecting = connectedOnce;
          connectedOnce = true;
          setStatus("connected", "Live chat connected"); // the topbar pill is the separate banking socket
          presenceVersion = -1;
          sendFrame({ type: "presence.subscribe" }); // opt in to presence and typing events
          if (ui.notice && ui.notice.dataset.tone === "error") notice(null);
          updateComposer();
          // History loaded before this subscription may have missed a broadcast: reconcile.
          if (!initialLoaded && !initialLoading) loadInitial();
          else if (initialLoading) { if (!initialStartedLive) reconcileAfterLoad = true; }
          else if (reconnecting || !initialStartedLive) { initialStartedLive = true; reconcile(); }
          break;
        }
        case "chat.message": {
          if (!isValidMessage(message)) break;
          // Sound: live events only (never history or reconciliation), never your own, once per message_id.
          if (message.sender !== username && !messages.has(message.message_id)) playChatSound(message.message_id);
          clearTyper(message.sender); // their message arrived: they are no longer typing
          renderTyping();
          if (syncing || !initialLoaded) { buffer.push(message); break; } // merged after history loads
          const added = merge([message]);
          for (const record of added) checkPendingConfirmation(record);
          renderAppended(added);
          break;
        }
        case "error":
          handleServerError(message);
          break;
        case "presence.state":
          applyPresence(message);
          break;
        case "presence.unavailable":
          pausePresence("Online status is temporarily unavailable.");
          break;
        case "typing":
          onTyping(message);
          break;
        case "pong":
          if (pingSentAt !== null) { lastPongMs = Date.now() - pingSentAt; pingSentAt = null; }
          break;
        default:
          break; // unknown event types are ignored
      }
    }

    function handleServerError(message) {
      const text = typeof message.message === "string" ? message.message : "The server reported an error.";
      if (typeof message.message_id === "string" && message.message_id) {
        // Saved in the database, but the live broadcast failed: confirm it through the history API.
        verifySavedMessage(message.message_id);
        return;
      }
      if (pending && !pending.uncertain) {
        // The server refused or could not save the message: nothing was stored. Keep the text.
        clearPending();
        composerStatus("error", `${text} Your text is still in the box.`);
        return;
      }
      composerStatus("error", text);
    }

    async function verifySavedMessage(messageId) {
      composerStatus("warning", "Saved, but live delivery failed. Checking the chat history…");
      let before = null;
      for (let page = 0; page < RECONCILE_MAX_PAGES; page += 1) {
        let data;
        try { data = await fetchHistory(before, PAGE_SIZE); } catch (error) {
          if (error.status !== 401 && error.status !== 403) {
            composerStatus("warning", "The server saved a message but live delivery failed, and the history could not be checked. Refresh to see it.");
          }
          return;
        }
        const found = data.messages.find((m) => m.message_id === messageId);
        if (found) {
          const added = merge([found]);
          for (const record of added) checkPendingConfirmation(record);
          if (!added.length && pending && !pending.uncertain) {
            const existing = messages.get(messageId);
            if (existing) checkPendingConfirmation(existing, true);
          }
          renderAppended(added);
          composerStatus("warning", "Message saved. Live delivery to other staff failed; they will see it in the history.");
          return;
        }
        if (!data.has_more || !data.next_before) break;
        before = data.next_before;
      }
      composerStatus("warning", "The server reported a saved message that was not found in the history.");
    }

    /* ----- sending ----- */

    function connectionOpen() {
      return !!socket && wasConnected && socket.readyState === (WebSocketImpl.OPEN ?? 1);
    }

    function updateComposer() {
      if (!ui.input) return;
      const draft = validateDraft(ui.input.value);
      if (ui.counter) {
        ui.counter.textContent = `${draft.length} / ${MAX_LENGTH}`;
        ui.counter.dataset.over = String(draft.length > MAX_LENGTH);
      }
      ui.input.setAttribute("aria-invalid", String(draft.length > MAX_LENGTH));
      const busy = !!pending && !pending.uncertain;
      ui.input.readOnly = busy || stopped;
      if (ui.send) {
        ui.send.disabled = !draft.ok || busy || stopped || !connectionOpen();
        ui.send.setAttribute("aria-busy", String(busy));
      }
      autoGrow();
    }

    function autoGrow() {
      const input = ui.input;
      input.style.height = "auto";
      input.style.height = `${Math.min(input.scrollHeight + 2, 160)}px`;
    }

    function send() {
      if (stopped) return;
      if (pending && !pending.uncertain) return; // one message at a time: no repeated submissions
      const draft = validateDraft(ui.input.value);
      if (!draft.ok) {
        if (draft.reason !== "empty") composerStatus("error", draft.reason);
        updateComposer();
        return;
      }
      if (!connectionOpen()) {
        composerStatus("error", "Not connected. Your message was not sent; it is still in the box.");
        updateComposer();
        return;
      }
      typingActive = false; // the server ends "typing" itself when the message is saved
      clearTimer(typingIdleTimer);
      pending = { text: draft.text, knownIds: new Set(messages.keys()), uncertain: false, verifying: false };
      try {
        socket.send(JSON.stringify({ type: "chat.message", message: draft.text }));
      } catch (error) {
        clearPending();
        composerStatus("error", "Could not send. Your text is still in the box.");
        updateComposer();
        return;
      }
      composerStatus(null, "Sending…");
      pendingTimer = setTimer(() => {
        if (pending && !pending.uncertain) {
          pending.uncertain = true;
          composerStatus("warning", "No confirmation from the server yet. Checking the chat history (not resending)…");
          updateComposer();
          resolvePending();
        }
      }, PENDING_TIMEOUT_MS);
      updateComposer();
    }

    function clearPending() {
      pending = null;
      clearTimer(pendingTimer);
      updateComposer();
    }

    /** Is this newly confirmed message the one we are waiting for? */
    function checkPendingConfirmation(record, force) {
      if (!pending || record.sender !== username || record.text !== pending.text) return false;
      if (!force && pending.knownIds.has(record.id)) return false;
      const wasUncertain = pending.uncertain;
      const sentText = pending.text;
      clearPending();
      if (validateDraft(ui.input.value).text === sentText) {
        ui.input.value = "";
        updateComposer();
      }
      composerStatus(null, wasUncertain ? "Your earlier message was saved (confirmed from the chat history)." : "");
      return true;
    }

    function markPendingUncertain() {
      if (!pending || pending.uncertain) return;
      pending.uncertain = true;
      clearTimer(pendingTimer);
      composerStatus("warning",
        "Connection lost before the server confirmed your message. It was not resent; the history will be checked after reconnecting.");
    }

    /** Settle an uncertain message using the history API. Never resends. */
    async function resolvePending() {
      if (!pending || !pending.uncertain || pending.verifying) return;
      pending.verifying = true;
      const target = pending;
      try {
        const data = await fetchHistory(null, PAGE_SIZE);
        if (pending !== target) return;
        const added = merge(data.messages);
        renderAppended(added);
        const match = data.messages.find((m) => m.sender === username && m.message === target.text && !target.knownIds.has(m.message_id));
        if (match) { checkPendingConfirmation(messages.get(match.message_id)); return; }
        // Not among the newest saved messages, so the server did not store it.
        clearPending();
        composerStatus("error", "Your message was not found in the chat history, so it was not saved. It is still in the box: press Send to try again.");
      } catch (error) {
        if (pending === target) {
          target.verifying = false;
          if (error.status !== 401 && error.status !== 403) {
            composerStatus("warning", "Could not confirm whether your message was saved. It was not resent; check the history before sending again.");
            clearPending();
          }
        }
      }
    }

    /* ----- authorization outcomes ----- */

    function stopEverything() {
      stopped = true;
      clearTimer(retryTimer);
      clearTimer(graceTimer);
      clearTimer(pendingTimer);
      clearTimer(typingIdleTimer);
      typingActive = false;
      pausePresence("Online status is not available: the live chat is stopped.");
      if (ui.reconnect) ui.reconnect.hidden = true;
      if (socket) { const ws = socket; socket = null; try { ws.close(1000); } catch (error) { /* already closed */ } }
      updateComposer();
    }

    function sessionEnded() {
      stopEverything();
      setStatus("disconnected", "Session ended");
      notice("error", "Your session has ended, so the chat was disconnected. Any unsent text is kept in the box. ",
        { link: "Sign in again", href: loginUrl });
      if (!initialLoaded) showState("error", "Session ended", "Sign in again to read and send messages.");
    }

    function notAllowed() {
      stopEverything();
      setStatus("disconnected", "Not allowed");
      notice("error", "Staff Chat is available to active staff users only.");
      if (!initialLoaded) showState("error", "Access denied", "Staff Chat is available to active staff users only.");
    }

    /* ----- events ----- */

    on(ui.form, "submit", (event) => { event.preventDefault(); send(); });
    on(ui.input, "keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault();
        send();
      }
    });
    on(ui.input, "input", () => {
      if (ui.composerStatus && ui.composerStatus.dataset.tone === "error") composerStatus(null, "");
      updateComposer();
      noteTyping();
    });
    on(ui.input, "blur", stopTyping);
    if (ui.onlineToggle) {
      on(ui.onlineToggle, "click", () => setMembersOpen(!ui.members.classList.contains("is-open"), false));
      on(doc, "keydown", (event) => {
        if (event.key === "Escape" && ui.members && ui.members.classList.contains("is-open")) setMembersOpen(false, true);
      });
      on(doc, "click", (event) => {
        if (ui.members && ui.members.classList.contains("is-open") && !ui.members.contains(event.target) &&
            !ui.onlineToggle.contains(event.target)) setMembersOpen(false, false);
      });
    }
    on(ui.scroll, "scroll", () => { if (unseen && isNearBottom()) { unseen = 0; updateJump(); } });
    if (ui.jump) on(ui.jump, "click", () => { scrollToBottom(); ui.scroll.focus({ preventScroll: true }); });
    if (ui.older) on(ui.older, "click", loadOlder);
    if (ui.reconnect) on(ui.reconnect, "click", manualReconnect);
    doc.querySelectorAll("[data-logout-form]").forEach((form) => on(form, "submit", () => {
      stopEverything();
      setStatus("disconnected", "Signed out");
    }));
    on(win, "pagehide", () => { stopped = true; clearTimer(retryTimer); if (socket) socket.close(1000); });

    /* ----- start: connect first, so no broadcast is missed while history loads ----- */
    showState("loading", "Loading messages…");
    updateComposer();
    renderPresence();
    renderTyping();
    connect();
    graceTimer = setTimer(() => { if (!initialLoaded) loadInitial(); }, FIRST_CONNECT_GRACE_MS);

    return {
      destroy() {
        destroyed = true;
        stopEverything();
        listeners.forEach((off) => off());
      },
      ping() {
        if (!connectionOpen()) return false;
        pingSentAt = Date.now();
        socket.send(JSON.stringify({ type: "ping" }));
        return true;
      },
      // Read-only views for tests and classroom debugging (no secrets are exposed).
      debug: {
        messageIds: () => sortedMessages().map((m) => m.id),
        socket: () => socket,
        state: () => ({ stopped, attempt, initialLoaded, syncing, hasOlder, olderCursor, unseen,
          buffered: buffer.length, pending: pending ? { text: pending.text, uncertain: pending.uncertain } : null, lastPongMs,
          presence: presence ? { version: presence.version, online_count: presence.online_count,
            online: presence.members.filter((m) => m.online).map((m) => m.username) } : null,
          typing: Array.from(typers.keys()), typingActive }),
      },
    };
  }

  global.BankChat = { create, buildSocketUrl, codePointLength, timeKey, initials, validateDraft, MAX_LENGTH, BACKOFF_SECONDS };

  /* ---------- Auto start on the /chat/ page ---------- */
  function boot() {
    const root = global.document && global.document.querySelector("[data-chat-root]");
    if (!root || root.hasAttribute("data-chat-manual")) return;
    global.BankChat.instance = create({
      root,
      wsPath: root.dataset.chatWsPath,
      historyUrl: root.dataset.chatHistoryUrl,
      username: root.dataset.chatUsername,
      loginUrl: root.dataset.chatLoginUrl,
    });
  }
  if (global.document) {
    if (global.document.readyState === "loading") global.document.addEventListener("DOMContentLoaded", boot);
    else boot();
  }
})(window);
