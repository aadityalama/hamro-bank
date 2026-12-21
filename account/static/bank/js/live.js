/* Banking Concurrency Lab — live notifications and dashboard synchronization (Step 14E). Vanilla JS.
 *
 * app.js owns the ONE banking WebSocket of the page and hands every message to BankLive.receive().
 * This file decides what a message means for the page:
 *
 *   - Validation: only well-formed banking.*.success events with success === true are accepted
 *     (anything else is ignored: no toast, no counter, no sound). The server only publishes after
 *     COMMIT, never for failures, rollbacks or idempotent replays.
 *   - Deduplication by event_id AND by transaction reference (one committed transaction can never
 *     produce a second success notification).
 *   - Session-scoped, bounded storage: the feed lives in sessionStorage of THIS tab (cleared when the
 *     tab closes or on logout), at most MAX_ITEMS events, only masked fields (no names, balances,
 *     full account numbers, cookies or tokens - the events never contain them).
 *   - Authoritative refresh: after an event or a (re)connect the page re-reads its figures from
 *     GET /api/dashboard/live/ (or re-fetches its own URL for Transaction History) and REPLACES what
 *     it shows. Event amounts are never added to or subtracted from balances.
 *     Rapid refresh requests are coalesced (one request in flight, at most one queued) and an older
 *     response can never overwrite a newer one.
 *   - Safe rendering: textContent and createElement only, never innerHTML.
 */
(function (global) {
  "use strict";

  const STORE_KEY = "bankLab.live.v1";
  const MAX_ITEMS = 50;          // notifications kept in the tab's feed
  const MAX_SEEN = 400;          // remembered event ids / references (duplicate protection)
  const BELL_ITEMS = 5;
  const OVERVIEW_ITEMS = 5;
  const TOAST_MS = 7000;
  const MAX_TOASTS = 3;
  const REFRESH_DELAY_MS = 250;  // events arriving within this window share one refresh
  const FETCH_TIMEOUT_MS = 10000;

  const KINDS = {
    "banking.deposit.success": "deposit",
    "banking.withdrawal.success": "withdrawal",
    "banking.transfer.success": "transfer",
  };
  const META = {
    deposit: { title: "Deposit successful", label: "Deposit", icon: "deposit" },
    withdrawal: { title: "Withdrawal successful", label: "Withdrawal", icon: "withdraw" },
    transfer: { title: "Transfer successful", label: "Transfer", icon: "transfer" },
  };
  const EVENT_ID = /^[A-Za-z0-9-]{8,64}$/;
  const AMOUNT = /^\d{1,10}(\.\d{1,2})?$/;
  const REFERENCE = /^TXN-\d{6,12}$/;
  const MASKED = /^\*{4}[A-Za-z0-9-]{0,4}$/;

  /* ---------- validation and formatting ---------- */

  function validTimestamp(value) {
    return typeof value === "string" && value.length <= 40 && !Number.isNaN(Date.parse(value));
  }

  /** A clean copy of a banking success event, or null if anything about it is wrong. */
  function sanitize(event) {
    if (!event || typeof event !== "object" || Array.isArray(event)) return null;
    const kind = KINDS[event.type];
    if (!kind || event.success !== true) return null;
    if (typeof event.operation !== "string" || event.operation !== kind.toUpperCase()) return null;
    if (typeof event.event_id !== "string" || !EVENT_ID.test(event.event_id)) return null;
    if (typeof event.amount !== "string" || !AMOUNT.test(event.amount) || !/[1-9]/.test(event.amount)) return null;
    if (typeof event.reference !== "string" || !REFERENCE.test(event.reference)) return null;
    if (!validTimestamp(event.timestamp)) return null;
    const clean = { event_id: event.event_id, kind, amount: event.amount, reference: event.reference, timestamp: event.timestamp };
    if (kind === "transfer") {
      if (typeof event.related_reference !== "string" || !REFERENCE.test(event.related_reference)) return null;
      if (typeof event.from_account !== "string" || !MASKED.test(event.from_account)) return null;
      if (typeof event.to_account !== "string" || !MASKED.test(event.to_account)) return null;
      clean.related_reference = event.related_reference;
      clean.from_account = event.from_account;
      clean.to_account = event.to_account;
    } else {
      if (typeof event.account !== "string" || !MASKED.test(event.account)) return null;
      clean.account = event.account;
    }
    return clean;
  }

  /** A stored item read back from sessionStorage: same rules, plus the read flag. */
  function restore(item) {
    if (!item || typeof item !== "object") return null;
    const type = Object.keys(KINDS).find((key) => KINDS[key] === item.kind);
    const clean = sanitize({ ...item, type, operation: String(item.kind || "").toUpperCase(), success: true });
    if (!clean) return null;
    clean.read = item.read === true;
    return clean;
  }

  /** "9000.5" -> "9,000.50" without floating-point arithmetic. */
  function formatAmount(text) {
    const [whole, fraction = ""] = String(text).split(".");
    const digits = whole.replace(/^0+(?=\d)/, "");
    return `${digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",")}.${(fraction + "00").slice(0, 2)}`;
  }

  const DATE_FORMAT = new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC", day: "numeric", month: "short", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  const TIME_FORMAT = new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });

  function formatTimestamp(iso) { return `${DATE_FORMAT.format(new Date(iso))} UTC`; }
  function formatTime(iso) { return `${TIME_FORMAT.format(new Date(iso))} UTC`; }

  function accountsText(item) {
    return item.kind === "transfer" ? `From ${item.from_account} to ${item.to_account}` : `Account ${item.account}`;
  }

  function plural(count, unit) { return `${count} ${unit}${count === 1 ? "" : "s"}`; }

  /* ---------- the session store ---------- */

  function emptyState(owner) {
    return { owner, items: [], seen: [], counts: { total: 0, deposit: 0, withdrawal: 0, transfer: 0 } };
  }

  function createStore(storage, owner) {
    let state = load();
    const listeners = new Set();

    function load() {
      let raw = null;
      try { raw = JSON.parse(storage && storage.getItem(STORE_KEY)); } catch (error) { raw = null; }
      if (!raw || typeof raw !== "object" || raw.owner !== owner) return emptyState(owner); // other user: never shown
      const fresh = emptyState(owner);
      fresh.items = (Array.isArray(raw.items) ? raw.items : []).map(restore).filter(Boolean).slice(0, MAX_ITEMS);
      fresh.seen = (Array.isArray(raw.seen) ? raw.seen : []).filter((k) => typeof k === "string" && k.length <= 80).slice(-MAX_SEEN);
      const counts = raw.counts && typeof raw.counts === "object" ? raw.counts : {};
      Object.keys(fresh.counts).forEach((key) => {
        const n = counts[key];
        fresh.counts[key] = Number.isInteger(n) && n >= 0 ? n : 0;
      });
      return fresh;
    }

    function save() {
      try { if (storage) storage.setItem(STORE_KEY, JSON.stringify(state)); } catch (error) { /* full or blocked: keep in memory */ }
    }

    function changed() {
      save();
      listeners.forEach((fn) => { try { fn(); } catch (error) { /* one broken view must not stop the others */ } });
    }

    function remember(key) {
      state.seen.push(key);
      if (state.seen.length > MAX_SEEN) state.seen.splice(0, state.seen.length - MAX_SEEN);
    }

    return {
      /** Adds a clean event. False if it was already received (same event_id or same reference). */
      add(clean) {
        const idKey = `id:${clean.event_id}`, refKey = `ref:${clean.reference}`;
        if (state.seen.includes(idKey) || state.seen.includes(refKey)) return false;
        remember(idKey);
        remember(refKey);
        state.items.unshift({ ...clean, read: false });
        if (state.items.length > MAX_ITEMS) state.items.length = MAX_ITEMS;
        state.counts.total += 1;
        state.counts[clean.kind] += 1;
        changed();
        return true;
      },
      markRead(eventId) {
        const item = state.items.find((i) => i.event_id === eventId);
        if (!item || item.read) return false;
        item.read = true;
        changed();
        return true;
      },
      markAllRead() {
        if (!state.items.some((i) => !i.read)) return false;
        state.items.forEach((i) => { i.read = true; });
        changed();
        return true;
      },
      /** Empties the feed and the counters. Duplicate protection is kept, so nothing reappears. */
      clear() {
        state = { ...emptyState(owner), seen: state.seen };
        changed();
      },
      /** Logout / session end: forget everything stored for this tab. */
      destroy() {
        state = emptyState(owner);
        try { if (storage) storage.removeItem(STORE_KEY); } catch (error) { /* ignore */ }
        listeners.forEach((fn) => { try { fn(); } catch (error) { /* ignore */ } });
      },
      items: () => state.items.map((i) => ({ ...i })),
      counts: () => ({ ...state.counts, unread: state.items.filter((i) => !i.read).length }),
      subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    };
  }

  /* ---------- small DOM helpers ---------- */

  const SVG_NS = "http://www.w3.org/2000/svg";

  function icon(doc, name, extraClass) {
    const svg = doc.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", `icon${extraClass ? ` ${extraClass}` : ""}`);
    svg.setAttribute("aria-hidden", "true");
    const use = doc.createElementNS(SVG_NS, "use");
    use.setAttribute("href", `#i-${name}`);
    svg.appendChild(use);
    return svg;
  }

  function el(doc, tag, className, text) {
    const node = doc.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function timeEl(doc, iso, text) {
    const node = el(doc, "time", "", text);
    node.dateTime = iso;
    return node;
  }

  /* ---------- the instance ---------- */

  function create(options) {
    const opts = options || {};
    const win = opts.win || global;
    const doc = opts.doc || win.document;
    const body = doc.body;
    const storage = opts.storage !== undefined ? opts.storage : safeSessionStorage(win);
    const fetchImpl = opts.fetch || (win.fetch ? win.fetch.bind(win) : null);
    const toastMs = opts.toastMs || TOAST_MS;
    const refreshDelay = opts.refreshDelay !== undefined ? opts.refreshDelay : REFRESH_DELAY_MS;
    const liveUrl = body.dataset.liveUrl || "";
    const txnUrl = body.dataset.liveTxnUrl || "";
    const store = createStore(storage, String(body.dataset.liveOwner || ""));

    function detailUrl(reference) {
      const pk = parseInt(reference.slice(4), 10);
      return txnUrl ? txnUrl.replace(/0\/$/, `${pk}/`) : "#";
    }

    /* ----- shared pieces of a notification ----- */

    function notificationIcon(kind, className) {
      const badge = el(doc, "span", `${className} is-${kind}`);
      badge.setAttribute("aria-hidden", "true");
      badge.appendChild(icon(doc, META[kind].icon));
      return badge;
    }

    /* ----- toasts ----- */

    const toastRegion = doc.querySelector("[data-toast-region]");

    function showToast(item) {
      if (!toastRegion) return;
      const toast = el(doc, "div", `toast is-${item.kind}`);
      toast.dataset.toastEvent = item.event_id;
      toast.appendChild(notificationIcon(item.kind, "toast-icon"));
      const text = el(doc, "div", "toast-body");
      const head = el(doc, "p", "toast-head");
      head.append(el(doc, "strong", "toast-title", META[item.kind].title), el(doc, "span", "toast-amount", formatAmount(item.amount)));
      const meta = el(doc, "p", "toast-meta", accountsText(item));
      const ref = el(doc, "p", "toast-meta");
      ref.append(el(doc, "span", "mono", item.reference), doc.createTextNode(" · "), timeEl(doc, item.timestamp, formatTime(item.timestamp)));
      text.append(head, meta, ref);
      const close = el(doc, "button", "toast-close");
      close.type = "button";
      close.setAttribute("aria-label", `Dismiss ${META[item.kind].label.toLowerCase()} notification ${item.reference}`);
      close.appendChild(icon(doc, "close", "icon-sm"));
      toast.append(text, close);

      let timer = null;
      const dismiss = () => { clearTimeout(timer); toast.remove(); };
      const arm = () => { clearTimeout(timer); timer = setTimeout(dismiss, toastMs); };
      close.addEventListener("click", dismiss);
      // Pause while the pointer or keyboard focus is on the toast, so it can be read.
      toast.addEventListener("pointerenter", () => clearTimeout(timer));
      toast.addEventListener("pointerleave", arm);
      toast.addEventListener("focusin", () => clearTimeout(timer));
      toast.addEventListener("focusout", (event) => { if (!toast.contains(event.relatedTarget)) arm(); });

      toastRegion.prepend(toast);
      while (toastRegion.children.length > MAX_TOASTS) toastRegion.lastElementChild.remove();
      arm();
    }

    /* ----- the bell in the top bar ----- */

    const bellRoot = doc.querySelector("[data-bell-root]");
    const bell = bellRoot && {
      toggle: bellRoot.querySelector("[data-bell-toggle]"),
      badge: bellRoot.querySelector("[data-bell-badge]"),
      panel: bellRoot.querySelector("[data-bell-panel]"),
      list: bellRoot.querySelector("[data-bell-list]"),
      empty: bellRoot.querySelector("[data-bell-empty]"),
      summary: bellRoot.querySelector("[data-bell-summary]"),
      markAll: bellRoot.querySelector("[data-bell-mark-all]"),
    };

    function bellItem(item) {
      const li = el(doc, "li", `bell-item${item.read ? "" : " is-unread"}`);
      const link = el(doc, "a", "bell-link");
      link.href = detailUrl(item.reference);
      link.dataset.eventId = item.event_id;
      link.appendChild(notificationIcon(item.kind, "notif-icon notif-icon-sm"));
      const text = el(doc, "span", "bell-text");
      const top = el(doc, "span", "bell-line");
      top.append(el(doc, "strong", "", META[item.kind].label), el(doc, "span", "bell-amount", formatAmount(item.amount)));
      const meta = el(doc, "span", "muted small bell-meta", `${item.reference} · ${formatTime(item.timestamp)}`);
      text.append(top, meta);
      link.appendChild(text);
      if (!item.read) link.appendChild(el(doc, "span", "sr-only", " (unread)"));
      link.addEventListener("click", () => store.markRead(item.event_id));
      li.appendChild(link);
      return li;
    }

    function renderBell() {
      if (!bell) return;
      const counts = store.counts();
      const items = store.items();
      bell.badge.hidden = counts.unread === 0;
      bell.badge.textContent = counts.unread > 9 ? "9+" : String(counts.unread);
      bell.toggle.setAttribute("aria-label", counts.unread ? `Notifications, ${counts.unread} unread` : "Notifications, none unread");
      bell.summary.textContent = counts.unread ? `${counts.unread} unread` : "None unread";
      bell.list.replaceChildren(...items.slice(0, BELL_ITEMS).map(bellItem));
      bell.list.hidden = items.length === 0;
      bell.empty.hidden = items.length > 0;
      bell.markAll.disabled = counts.unread === 0;
    }

    function setBellOpen(open, returnFocus) {
      if (!bell) return;
      bell.panel.hidden = !open;
      bell.toggle.setAttribute("aria-expanded", String(open));
      if (!open && returnFocus) bell.toggle.focus();
    }

    if (bell) {
      bell.toggle.addEventListener("click", () => setBellOpen(bell.panel.hidden, false));
      bell.markAll.addEventListener("click", () => store.markAllRead());
      doc.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && !bell.panel.hidden) setBellOpen(false, true);
      });
      doc.addEventListener("click", (event) => {
        if (!bell.panel.hidden && !bellRoot.contains(event.target)) setBellOpen(false, false);
      });
      bellRoot.addEventListener("focusout", (event) => {
        if (!bell.panel.hidden && event.relatedTarget && !bellRoot.contains(event.relatedTarget)) setBellOpen(false, false);
      });
    }

    /* ----- the Live Notifications page ----- */

    const feedList = doc.querySelector("[data-feed-list]");
    let feedFilter = "all";

    function feedItem(item) {
      const li = el(doc, "li", `notif-item is-${item.kind}${item.read ? "" : " is-unread"}`);
      li.dataset.eventId = item.event_id;
      li.tabIndex = -1;
      li.appendChild(notificationIcon(item.kind, "notif-icon"));
      const main = el(doc, "div", "notif-main");
      const head = el(doc, "p", "notif-head");
      head.appendChild(el(doc, "strong", "", META[item.kind].title));
      if (!item.read) head.appendChild(el(doc, "span", "unread-pill", "Unread"));
      const amount = el(doc, "p", `notif-amount is-${item.kind}`, formatAmount(item.amount));
      const meta = el(doc, "p", "muted small notif-meta");
      const link = el(doc, "a", "link-plain mono", item.reference);
      link.href = detailUrl(item.reference);
      link.addEventListener("click", () => store.markRead(item.event_id));
      meta.append(doc.createTextNode(`${accountsText(item)} · `), link);
      if (item.related_reference) meta.appendChild(doc.createTextNode(` (receiver ${item.related_reference})`));
      main.append(head, amount, meta, timeEl(doc, item.timestamp, formatTimestamp(item.timestamp)));
      li.appendChild(main);
      if (!item.read) {
        const button = el(doc, "button", "btn btn-ghost btn-sm notif-read", "Mark as read");
        button.type = "button";
        button.setAttribute("aria-label", `Mark ${item.reference} as read`);
        button.addEventListener("click", () => {
          store.markRead(item.event_id);
          const again = feedList.querySelector(`[data-event-id="${item.event_id}"]`); // the list was re-rendered
          if (again) again.focus();
        });
        li.appendChild(button);
      }
      return li;
    }

    function renderFeed() {
      if (!feedList) return;
      const items = store.items();
      const counts = store.counts();
      doc.querySelectorAll("[data-live-count]").forEach((node) => {
        node.textContent = String(counts[node.dataset.liveCount] || 0);
      });
      const perKind = { all: items.length, deposit: 0, withdrawal: 0, transfer: 0 };
      items.forEach((i) => { perKind[i.kind] += 1; });
      doc.querySelectorAll("[data-filter-count]").forEach((node) => { node.textContent = String(perKind[node.dataset.filterCount]); });
      doc.querySelectorAll("[data-feed-filter]").forEach((button) => {
        button.setAttribute("aria-pressed", String(button.dataset.feedFilter === feedFilter));
      });
      const shown = items.filter((i) => feedFilter === "all" || i.kind === feedFilter);
      feedList.replaceChildren(...shown.map(feedItem));
      feedList.hidden = shown.length === 0;
      const empty = doc.querySelector("[data-feed-empty]");
      const filteredEmpty = doc.querySelector("[data-feed-filtered-empty]");
      if (empty) empty.hidden = items.length > 0;
      if (filteredEmpty) filteredEmpty.hidden = !(items.length > 0 && shown.length === 0);
      const name = doc.querySelector("[data-feed-filter-name]");
      if (name) name.textContent = feedFilter === "all" ? "matching" : META[feedFilter].label.toLowerCase();
      const markAll = doc.querySelector("[data-feed-mark-all]");
      const clear = doc.querySelector("[data-feed-clear]");
      if (markAll) markAll.disabled = counts.unread === 0;
      if (clear) clear.disabled = items.length === 0;
      const limit = doc.querySelector("[data-feed-limit]");
      if (limit) limit.textContent = String(MAX_ITEMS);
    }

    if (feedList) {
      doc.querySelectorAll("[data-feed-filter]").forEach((button) => {
        button.addEventListener("click", () => { feedFilter = button.dataset.feedFilter; renderFeed(); });
      });
      const markAll = doc.querySelector("[data-feed-mark-all]");
      if (markAll) markAll.addEventListener("click", () => store.markAllRead());
      const clear = doc.querySelector("[data-feed-clear]");
      const dialog = doc.querySelector("[data-clear-dialog]");
      const heading = doc.getElementById("feed-title");
      const afterClear = () => { if (heading) { heading.tabIndex = -1; heading.focus(); } };
      if (clear) {
        clear.addEventListener("click", () => {
          const count = store.items().length;
          if (!count) return;
          if (dialog && typeof dialog.showModal === "function") {
            const counter = dialog.querySelector("[data-clear-count]");
            if (counter) counter.textContent = String(count);
            dialog.returnValue = "";
            dialog.showModal();
          } else if (win.confirm(`Clear ${count} notification(s) from this tab's feed? Stored transactions are not affected.`)) {
            store.clear();
            afterClear();
          }
        });
      }
      const confirm = dialog && dialog.querySelector("[data-clear-confirm]");
      if (confirm) {
        // Clear right here (not in the dialog's queued "close" event): close first, so the dialog's own
        // focus restoration happens before focus moves to the feed heading. Cancel / Escape just close it
        // and the browser returns focus to the Clear button.
        confirm.addEventListener("click", (event) => {
          event.preventDefault();
          dialog.close("clear");
          store.clear();
          afterClear();
        });
      }
    }

    /* ----- the overview's "Recent live notifications" card ----- */

    const overviewList = doc.querySelector("[data-live-list]");
    const overviewEmpty = doc.querySelector("[data-live-empty]");

    function renderOverviewList() {
      if (!overviewList) return;
      const items = store.items().slice(0, OVERVIEW_ITEMS);
      overviewList.replaceChildren(...items.map((item) => {
        const li = el(doc, "li", `live-item is-${item.kind}`);
        li.appendChild(notificationIcon(item.kind, "notif-icon notif-icon-sm"));
        const text = el(doc, "div", "live-item-text");
        const title = el(doc, "p");
        title.appendChild(el(doc, "strong", "", `${META[item.kind].label} · ${formatAmount(item.amount)}`));
        text.append(title, el(doc, "p", "muted", `${accountsText(item)} (${item.reference})`),
          timeEl(doc, item.timestamp, formatTime(item.timestamp)));
        li.appendChild(text);
        return li;
      }));
      if (overviewEmpty) overviewEmpty.hidden = items.length > 0;
    }

    /* ----- connection state on the notifications page ----- */

    const statusCard = doc.querySelector("[data-live-status]");
    let everConnected = false;
    let sessionEnded = false;

    function connection(state) {
      if (state === "connected") everConnected = true;
      if (!statusCard) return;
      let shown = state;
      let text;
      if (sessionEnded) {
        shown = "ended";
        text = "Your session has ended. Sign in again to receive live notifications.";
      } else if (state === "connected") {
        text = "Connected. Successful deposits, withdrawals and transfers appear here the moment they are committed.";
      } else if (state === "connecting" && everConnected) {
        shown = "reconnecting";
        text = "Connection lost — reconnecting automatically. Events sent meanwhile are not replayed here; dashboard figures are re-read from PostgreSQL after reconnecting.";
      } else if (state === "connecting") {
        text = "Connecting to the staff banking feed…";
      } else {
        text = "Disconnected. Live events are paused — use Reconnect now. Banking operations still work and are stored normally.";
      }
      statusCard.dataset.state = shown;
      const node = statusCard.querySelector("[data-live-status-text]");
      if (node) node.textContent = text;
    }

    /* ----- authoritative synchronization ----- */

    const sync = createSync();

    function createSync() {
      let timer = null;
      let inFlight = false;
      let queued = false;
      let stopped = false;
      let seq = 0;
      const applied = { json: 0, html: 0 };
      let appliedLatest = -1;
      const stats = { requests: 0, applied: 0, discarded: 0, runs: 0 };

      function wantsJson() {
        return Boolean(doc.querySelector("[data-live-text], [data-live-recent], [data-live-account-card], " + Object.keys(ALIASES).join(", "))
          || (win.BankForms && typeof win.BankForms.updateBalances === "function" && doc.querySelector("[data-op-form]")));
      }
      function wantsHtml() { return Boolean(doc.querySelector("[data-live-region]")); }

      function request() {
        if (stopped || !fetchImpl || (!wantsJson() && !wantsHtml())) return;
        if (timer) return;                                 // already scheduled: coalesce
        timer = setTimeout(() => { timer = null; run(); }, refreshDelay);
      }

      function timed(url, accept) {
        const controller = typeof AbortController === "function" ? new AbortController() : null;
        const timeout = setTimeout(() => controller && controller.abort(), FETCH_TIMEOUT_MS);
        stats.requests += 1;
        return Promise.resolve(fetchImpl(url, {
          credentials: "same-origin", cache: "no-store", redirect: "follow",
          headers: { Accept: accept, "X-Requested-With": "fetch" },
          signal: controller ? controller.signal : undefined,
        })).finally(() => clearTimeout(timeout));
      }

      function authLost(response) {
        return response.status === 401 || response.status === 403
          || (response.redirected && /\/login\//.test(String(response.url || "")));
      }

      async function refreshJson(mySeq) {
        const scope = doc.querySelector("[data-live-account-scope]");
        const url = scope ? `${liveUrl}?account=${encodeURIComponent(scope.dataset.liveAccountScope)}` : liveUrl;
        const response = await timed(url, "application/json");
        if (authLost(response)) throw Object.assign(new Error("auth"), { auth: true });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        const latest = Number.isInteger(data.latest_transaction_id) ? data.latest_transaction_id : 0;
        if (mySeq <= applied.json || latest < appliedLatest) { stats.discarded += 1; return; } // stale
        applied.json = mySeq;
        appliedLatest = latest;
        applySnapshot(data);
        stats.applied += 1;
      }

      async function refreshHtml(mySeq) {
        const url = `${win.location.pathname}${win.location.search}`;
        const response = await timed(url, "text/html");
        if (authLost(response)) throw Object.assign(new Error("auth"), { auth: true });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const text = await response.text();
        if (mySeq <= applied.html) { stats.discarded += 1; return; }
        applied.html = mySeq;
        swapRegions(new win.DOMParser().parseFromString(text, "text/html"));
        stats.applied += 1;
      }

      async function run() {
        if (stopped) return;
        if (inFlight) { queued = true; return; }
        inFlight = true;
        stats.runs += 1;
        const mySeq = ++seq;
        const jobs = [];
        if (wantsJson()) jobs.push(refreshJson(mySeq));
        if (wantsHtml()) jobs.push(refreshHtml(mySeq));
        const results = await Promise.allSettled(jobs);
        inFlight = false;
        if (results.some((r) => r.status === "rejected" && r.reason && r.reason.auth)) {
          stopped = true;
          onSessionEnded();
          return;
        }
        body.dataset.liveSync = results.every((r) => r.status === "fulfilled") ? "ok" : "error";
        if (queued) { queued = false; request(); }          // events arrived meanwhile: one more refresh
      }

      return { request, stats: () => ({ ...stats, inFlight, queued, seq }), stop() { stopped = true; clearTimeout(timer); } };
    }

    function pathValue(data, path) {
      return path.split(".").reduce((value, key) => (value && typeof value === "object" ? value[key] : undefined), data);
    }

    function txnRow(row, variant) {
      const li = el(doc, "li", "txn-row");
      const iconBox = el(doc, "span", `txn-icon is-${row.direction === "out" ? "out" : "in"}`);
      iconBox.setAttribute("aria-hidden", "true");
      iconBox.appendChild(icon(doc, row.type === "DEPOSIT" ? "deposit" : row.type === "WITHDRAWAL" ? "withdraw" : "transfer"));
      const main = el(doc, "span", "txn-main");
      main.appendChild(el(doc, "strong", "", row.type_label));
      const meta = el(doc, "span", "muted small");
      if (variant === "account") {
        const link = el(doc, "a", "link-plain", row.reference);
        link.href = row.url;
        meta.append(link, doc.createTextNode(" · "));
      } else {
        meta.appendChild(doc.createTextNode(`${row.reference} · ${row.account_number} · `));
      }
      meta.appendChild(timeEl(doc, row.created_at, row.created_label));
      main.appendChild(meta);
      const amount = el(doc, "span", `txn-amount is-${row.direction === "out" ? "out" : "in"}`,
        `${row.direction === "out" ? "−" : "+"}${row.amount}`);
      amount.appendChild(el(doc, "span", "muted small", `Balance ${row.balance_after}`));
      li.append(iconBox, main, amount);
      return li;
    }

    // Hooks that existed before Step 14E keep their markup; they map to snapshot fields here.
    const ALIASES = {
      "[data-summary=\"total-balance\"]": "summary.total_balance",
      "[data-accounts-total]": "summary.account_count",
      "[data-accounts-balance]": "summary.total_balance",
      "[data-account-balance]": "account.balance_display",
    };

    function emptyRecent(variant) {
      const empty = el(doc, "div", "empty-state");
      empty.dataset.liveRecentEmpty = "";
      empty.append(icon(doc, "inbox", "icon-lg"),
        el(doc, "h3", "", variant === "account" ? "No transactions on this account yet" : "No transactions yet"),
        el(doc, "p", "muted", "Deposits, withdrawals and transfers will appear here once they are committed."));
      return empty;
    }

    function applySnapshot(data) {
      if (!data || typeof data !== "object" || !data.summary) return;
      Object.entries(ALIASES).forEach(([selector, path]) => {
        const value = pathValue(data, path);
        if (value === undefined || value === null || typeof value === "object") return;
        doc.querySelectorAll(selector).forEach((node) => { node.textContent = String(value); });
      });
      doc.querySelectorAll("[data-live-text]").forEach((node) => {
        const value = pathValue(data, node.dataset.liveText);
        if (value === undefined || value === null || typeof value === "object") return;
        const text = node.dataset.liveUnit ? plural(Number(value), node.dataset.liveUnit) : String(value);
        node.textContent = `${node.dataset.livePrefix || ""}${text}${node.dataset.liveSuffix || ""}`;
      });
      const accounts = new Map((Array.isArray(data.accounts) ? data.accounts : []).map((a) => [String(a.id), a]));
      doc.querySelectorAll("[data-live-account-card]").forEach((card) => {
        const account = accounts.get(card.dataset.liveAccountCard);
        if (!account) return;
        card.querySelectorAll("[data-live-field]").forEach((node) => {
          const value = account[node.dataset.liveField];
          if (value !== undefined && value !== null) node.textContent = String(value);
        });
      });
      doc.querySelectorAll("[data-live-recent]").forEach((box) => {
        const variant = box.dataset.liveRecent;
        const rows = variant === "account" ? (data.account && data.account.recent) : data.recent;
        if (!Array.isArray(rows)) return;
        if (rows.length) {
          let list = box.querySelector("[data-live-recent-list]");
          if (!list) { list = el(doc, "ul", "txn-list"); list.dataset.liveRecentList = ""; }
          list.replaceChildren(...rows.map((row) => txnRow(row, variant)));
          box.replaceChildren(list);
        } else if (!box.querySelector("[data-live-recent-empty]")) {
          box.replaceChildren(emptyRecent(variant));
        }
      });
      const latest = doc.querySelector("[data-live-latest]");
      if (latest && data.account && Array.isArray(data.account.recent)) {
        const shown = data.account.recent.length, total = data.account.transaction_count;
        latest.hidden = total <= shown;
        latest.textContent = `Latest ${shown} of ${total}`;
      }
      if (win.BankForms && typeof win.BankForms.updateBalances === "function" && data.accounts) {
        win.BankForms.updateBalances(data.accounts);
      }
      body.dataset.liveSyncedAt = String(data.generated_at || "");
    }

    function focusKey(node) {
      if (!node) return null;
      if (node.getAttribute("href")) return `[href="${CSS.escape(node.getAttribute("href"))}"]`;
      if (node.id) return `#${CSS.escape(node.id)}`;
      return null;
    }

    function swapRegions(fresh) {
      doc.querySelectorAll("[data-live-region]").forEach((region) => {
        const name = region.dataset.liveRegion;
        const replacement = fresh.querySelector(`[data-live-region="${CSS.escape(name)}"]`);
        if (!replacement) return;
        const active = doc.activeElement;
        const keepFocus = active && region.contains(active) ? focusKey(active) : null;
        const imported = doc.importNode(replacement, true);
        region.replaceWith(imported);
        if (keepFocus) {
          const target = imported.querySelector(keepFocus);
          if (target) target.focus({ preventScroll: true });
        }
      });
    }

    /* ----- wiring ----- */

    function renderAll() { renderBell(); renderFeed(); renderOverviewList(); }
    store.subscribe(renderAll);
    renderAll();

    function onSessionEnded() {
      sessionEnded = true;
      sync.stop();
      store.destroy();
      connection("disconnected");
    }

    doc.querySelectorAll("[data-logout-form]").forEach((form) => {
      form.addEventListener("submit", () => { sync.stop(); store.destroy(); });
    });
    win.addEventListener("pageshow", (event) => { if (event.persisted) sync.request(); }); // back/forward cache

    return {
      /** A message from the banking socket. True only for a NEW valid success event (callers play the sound). */
      receive(message) {
        const clean = sanitize(message);
        if (!clean || !store.add(clean)) return false;
        showToast(clean);
        sync.request();
        return true;
      },
      /** The socket is (re)connected: events may have been missed, so re-read the authoritative data. */
      connected() { sync.request(); },
      connection,
      sessionEnded: onSessionEnded,
      store,
      refresh: () => sync.request(),
      debug: { sync: () => sync.stats(), setBellOpen },
    };
  }

  function safeSessionStorage(win) {
    try { return win.sessionStorage || null; } catch (error) { return null; }
  }

  global.BankLive = { create, sanitize, restore, formatAmount, formatTimestamp, formatTime, STORE_KEY, MAX_ITEMS, MAX_SEEN };

  if (global.document && global.document.body && global.document.body.dataset.liveUrl && !global.document.body.hasAttribute("data-live-manual")) {
    global.BankLive.instance = create();
  }
})(window);
