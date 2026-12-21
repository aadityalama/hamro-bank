/* Banking Concurrency Lab — deposit, withdrawal and transfer forms (Step 14C). Vanilla JS.
 *
 * What this script does: shows the selected account's holder and balance, previews the
 * result in the summary, and disables the confirm button while the form is submitting.
 *
 * What it does NOT do: decide anything. Balances here are a preview from page load.
 * The server re-validates the amount, re-reads balances under a row lock, rejects
 * insufficient funds, and uses a server-side idempotency key so a repeated submission
 * can never move money twice — with or without this script.
 *
 * All text is written with textContent (never innerHTML).
 */
(function () {
  "use strict";

  const AMOUNT_PATTERN = /^\d{1,10}(\.\d{1,2})?$/; // same shape the server accepts (max 9,999,999,999.99)

  /** "1234.5" -> 123450 (integer cents, no floating-point money maths). Returns null if invalid. */
  function toCents(text) {
    if (typeof text !== "string") return null;
    const value = text.trim();
    if (!AMOUNT_PATTERN.test(value)) return null;
    const [whole, fraction = ""] = value.split(".");
    return Number(whole) * 100 + Number((fraction + "00").slice(0, 2));
  }

  /** 123450 -> "1,234.50" (matches the server's |money filter). */
  function formatCents(cents) {
    const negative = cents < 0;
    const abs = Math.abs(cents);
    const whole = Math.floor(abs / 100).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return `${negative ? "−" : ""}${whole}.${String(abs % 100).padStart(2, "0")}`;
  }

  function loadAccounts(doc) {
    const node = doc.getElementById("op-accounts");
    if (!node) return new Map();
    try {
      const list = JSON.parse(node.textContent);
      return new Map(list.map((a) => [String(a.id), { ...a, cents: toCents(String(a.balance)) }]));
    } catch (error) {
      return new Map();
    }
  }

  // Every initialised form: its account map and a re-render function (Step 14E live balances).
  const forms = [];

  function setText(root, selector, text) {
    const el = root.querySelector(selector);
    if (el) el.textContent = text;
  }

  function initForm(form, doc) {
    const op = form.dataset.op;
    const accounts = loadAccounts(doc);
    const amountInput = form.querySelector("[data-amount]");
    const warning = form.querySelector("[data-sum-warning]");
    const selects = {};
    form.querySelectorAll("[data-account-select]").forEach((select) => { selects[select.name] = select; });

    const selected = (name) => (selects[name] ? accounts.get(selects[name].value) || null : null);

    function updatePanel(name) {
      const panel = form.querySelector(`[data-account-panel="${name}"]`);
      if (!panel) return;
      const account = selected(name);
      panel.querySelector("[data-panel-body]").hidden = !account;
      panel.querySelector("[data-panel-empty]").hidden = Boolean(account);
      if (!account) return;
      setText(panel, "[data-panel-name]", account.name);
      setText(panel, "[data-panel-number]", account.number);
      setText(panel, "[data-panel-balance]", account.cents === null ? String(account.balance) : formatCents(account.cents));
    }

    function warn(message) {
      if (!warning) return;
      warning.textContent = message || "";
      warning.hidden = !message;
    }

    function updateSummary() {
      const cents = amountInput ? toCents(amountInput.value) : null;
      const amountText = amountInput && amountInput.value.trim() === "" ? "—"
        : cents === null || cents === 0 ? "Invalid amount" : formatCents(cents);
      setText(form, '[data-sum="amount"]', amountText);
      const valid = cents !== null && cents > 0;
      let message = "";

      if (op === "transfer") {
        const from = selected("from_account");
        const to = selected("to_account");
        setText(form, '[data-sum="from"]', from ? from.number : "—");
        setText(form, '[data-sum="to"]', to ? to.number : "—");
        setText(form, '[data-sum="from-after"]', from && valid ? formatCents(from.cents - cents) : "—");
        setText(form, '[data-sum="to-after"]', to && valid ? formatCents(to.cents + cents) : "—");
        if (from && to && from.id === to.id) message = "Sender and receiver must be different accounts.";
        else if (from && valid && cents > from.cents) message = "This amount is more than the sender's available balance shown on this page. The server will reject it.";
      } else {
        const account = selected("account");
        setText(form, '[data-sum="account"]', account ? account.number : "—");
        setText(form, '[data-sum="current"]', account ? formatCents(account.cents) : "—");
        const after = account && valid ? account.cents + (op === "deposit" ? cents : -cents) : null;
        setText(form, '[data-sum="after"]', after === null ? "—" : formatCents(after));
        if (op === "withdrawal" && account && valid && cents > account.cents) {
          message = "This amount is more than the available balance shown on this page. The server will reject it.";
        }
      }
      warn(message);
    }

    // Once the user edits a field, its server error no longer describes the value: clear it.
    form.querySelectorAll("input, select").forEach((control) => {
      const clear = () => {
        if (control.getAttribute("aria-invalid") !== "true") return;
        control.removeAttribute("aria-invalid");
        const message = doc.getElementById(`${control.id}-error`);
        if (message) message.hidden = true;
      };
      control.addEventListener("input", clear);
      control.addEventListener("change", clear);
    });

    Object.keys(selects).forEach((name) => {
      selects[name].addEventListener("change", () => { updatePanel(name); updateSummary(); });
      updatePanel(name);
    });
    if (amountInput) amountInput.addEventListener("input", updateSummary);
    updateSummary();
    forms.push({ accounts, refresh() { Object.keys(selects).forEach(updatePanel); updateSummary(); } });

    // Submitting state. A convenience only: the server-side idempotency key is the real protection.
    let submitting = false;
    form.addEventListener("submit", (event) => {
      if (submitting) { event.preventDefault(); return; }
      submitting = true;
      if (soundsFor(op)) { event.preventDefault(); submitInPage(form); }
      const button = form.querySelector("[data-submit]");
      if (!button) return;
      button.setAttribute("aria-busy", "true");
      const label = button.querySelector("[data-submit-label]");
      if (label && label.dataset.busyLabel) label.textContent = label.dataset.busyLabel;
      // Disable after the browser has captured the form data for this submission.
      setTimeout(() => { button.disabled = true; }, 0);
    });
    // Back/forward cache: a restored page must be usable again.
    window.addEventListener("pageshow", (event) => {
      if (!event.persisted) return;
      submitting = false;
      const button = form.querySelector("[data-submit]");
      if (button) { button.disabled = false; button.removeAttribute("aria-busy"); }
    });

    const error = doc.querySelector("[data-form-error]");
    if (error) {
      const firstInvalid = form.querySelector('[aria-invalid="true"]');
      (firstInvalid || error).focus();
    }
  }

  /* ----- Step 14E.1: let the notification sound play in the tab that made the operation -----
   *
   * Browsers only allow sound in a page the user has clicked or typed in. A normal form POST throws
   * that page away (Firefox closes its WebSocket before the server even answers) and the receipt page
   * is a new page without a gesture, so the tab used for the operation could never play the sound.
   *
   * So, ONLY when this page can play it (audio unlocked, sounds switched on), the same form data is sent with fetch. The page stays alive,
   * the committed event arrives on its socket and takes the usual path (app.js -> live.js -> sounds.js,
   * one sound per event across tabs), and then the receipt opens. This code never plays anything itself.
   * Anything but a receipt (validation error, expired session, network failure) falls back to the normal
   * submit of the same form. That is safe: the signed form token is the idempotency key, so the server
   * runs one form at most once.
   */
  const UNLOCK_WAIT_MS = 400;  // the browser needs a moment (about 0.1 s) after the first click or key
  const EVENT_WAIT_MS = 500;   // the event normally arrives before the response
  const SOUND_WAIT_MS = 1000;  // upper limit for a sound (they last under 0.5 s)

  function soundsFor(op) {
    const sounds = window.BankSounds && window.BankSounds.instance;
    return sounds && typeof window.fetch === "function" && sounds.allowed(op) && sounds.audioState() !== "unsupported" ? sounds : null;
  }

  const pause = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });

  async function soundFinished() {
    const sounds = window.BankSounds.instance;
    const giveUp = Date.now() + EVENT_WAIT_MS;
    while (!sounds.remaining() && Date.now() < giveUp) await pause(20); // another tab may play it instead
    await pause(Math.min(sounds.remaining(), SOUND_WAIT_MS));
  }

  /** The receipt URL if the operation succeeded, otherwise null. */
  async function postForm(form) {
    try {
      const response = await window.fetch(form.getAttribute("action"), {
        method: "POST", credentials: "same-origin", body: new URLSearchParams(new FormData(form)),
      });
      const url = new URL(response.url, window.location.href);
      return response.ok && response.redirected && url.origin === window.location.origin && url.searchParams.has("receipt") ? url : null;
    } catch (error) {
      return null;
    }
  }

  async function submitInPage(form) {
    // Unlock BEFORE sending: a sound is never queued, so the event must find the audio running.
    const unlocked = await Promise.race([window.BankSounds.instance.unlock(), pause(UNLOCK_WAIT_MS).then(() => false)]);
    const receipt = unlocked ? await postForm(form) : null;
    if (!receipt) { HTMLFormElement.prototype.submit.call(form); return; }
    if (receipt.searchParams.get("replayed") !== "1") await soundFinished(); // a replay sends no event
    window.BankForms.go(receipt.href);
  }

  function init(doc) {
    doc.querySelectorAll("[data-op-form]").forEach((form) => initForm(form, doc));
    const receipt = doc.querySelector("[data-receipt]");
    if (receipt && !doc.querySelector("[data-form-error]")) receipt.focus();
  }

  /**
   * Step 14E: fresh balances from the authoritative live endpoint ([{id, balance}, ...]).
   * Only the preview data changes: selected accounts, the typed amount, validation messages,
   * the signed form token and any receipt stay exactly as they are, and nothing is submitted.
   */
  function updateBalances(list) {
    if (!Array.isArray(list)) return 0;
    let updated = 0;
    forms.forEach((form) => {
      list.forEach((item) => {
        const account = item && form.accounts.get(String(item.id));
        const cents = account ? toCents(String(item.balance)) : null;
        if (account && cents !== null) { account.balance = String(item.balance); account.cents = cents; updated += 1; }
      });
      form.refresh();
    });
    return updated;
  }

  window.BankForms = { toCents, formatCents, init, updateBalances, go: (url) => window.location.assign(url) };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", () => init(document));
  else init(document);
})();
