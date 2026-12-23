/*
 * Celery Tasks Lab (Step 14F.2): live refresh of the lab page.
 *
 * Polls GET /dashboard/labs/celery/status/ (active superusers only, the user's own tasks only) and
 * REPLACES the figures on the page with what the server measured. Text is always written with
 * textContent / createElement: nothing from the server is ever parsed as HTML.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-celery-lab]");
  if (!root || !window.fetch) { return; }
  var statusUrl = root.getAttribute("data-status-url");
  var POLL_MS = 3000;
  var timer = null;
  var inFlight = false;

  function ms(value) { return value === null || value === undefined ? "—" : value + " ms"; }
  function plural(n, one, many) { return n === 1 ? one : many; }
  function stateClass(state) { return "celery-badge is-" + String(state || "").toLowerCase().replace(/\s+/g, ""); }

  function metric(name, value, detail, ok) {
    var card = root.querySelector('[data-celery-metric="' + name + '"]');
    if (!card) { return; }
    var valueEl = card.querySelector("[data-value]");
    var detailEl = card.querySelector("[data-detail]");
    if (valueEl) {
      valueEl.textContent = value;
      if (ok !== undefined) {
        valueEl.classList.toggle("cache-ok", ok);
        valueEl.classList.toggle("cache-bad", !ok);
      }
    }
    if (detailEl) { detailEl.textContent = detail; }
    var badge = card.querySelector("[data-badge]");
    if (badge && ok !== undefined) {
      badge.classList.toggle("is-success", ok);
      badge.classList.toggle("is-error", !ok);
    }
  }

  function renderMetrics(data) {
    var w = data.worker || {online: 0, names: []};
    metric("worker", w.online ? "Online (" + w.online + ")" : "No worker",
      w.online ? w.names.join(", ") + " · ping round " + w.ms + " ms"
               : (w.error ? "Ping failed (" + w.error + "). " : "No worker replied within 0.5 s. ") + "Tasks wait in the queue until one starts.",
      w.online > 0);
    var b = data.broker;
    metric("broker", b.ok ? "Connected" : "Unavailable",
      b.ok ? "Redis database " + b.db + " · prefix " + b.prefix + " · ping " + b.ms + " ms · " + b.waiting + " waiting in queue " + b.queue
           : b.error + ": tasks cannot be sent.", b.ok);
    var r = data.results;
    metric("results", r.ok ? "Connected" : "Unavailable",
      r.ok ? "Redis database " + r.db + " · results expire after " + root.getAttribute("data-result-expires") + " s · ping " + r.ms + " ms"
           : r.error + ": states cannot be read.", r.ok);
    var c = data.counts;
    metric("pending", String(c.pending), "Queued, not started yet");
    metric("running", String(c.running), "STARTED on a worker right now");
    metric("succeeded", String(c.succeeded), "Finished with SUCCESS");
    metric("failed", String(c.failed), "FAILURE · " + c.not_queued + " not queued · " + c.revoked + " expired or revoked");
    metric("retried", String(c.retried_tasks), c.retries + " " + plural(c.retries, "retry", "retries") + " in total · " + c.retry_waiting + " waiting to retry");
    var s = data.scheduler;
    metric("scheduler", s.running ? "Running" : "Not detected",
      (s.last_sent_age !== null ? "Last schedule sent " + s.last_sent_age + " s ago" : "No schedule sent recently") +
      " (every " + s.interval + " s) · lab schedule " + (s.enabled_for ? "ON for " + s.enabled_for : "OFF") +
      " · " + s.ticks + " " + plural(s.ticks, "tick", "ticks") + " recorded for you", s.running);
    var e = data.last_execution;
    metric("execution", e ? e.ms + " ms" : "—", e ? "Latest finished task: " + e.label : "Measured on the worker when a task finishes");
    var st = data.stats || {};
    metric("request", st.last_request_ms !== null && st.last_request_ms !== undefined ? st.last_request_ms + " ms" : "—",
      st.last_action ? "Your last demo request: " + st.last_action : "Measured on the server for each demo you run");
    metric("comparison", st.speedup ? st.speedup + "x sooner" : "—",
      st.sync_request_ms && st.async_request_ms ? "Page returned in " + st.async_request_ms + " ms with Celery vs " + st.sync_request_ms + " ms without"
                                                 : "Run both, or press “Compare”");
  }

  function cell(label, className) {
    var td = document.createElement("td");
    if (label) { td.setAttribute("data-label", label); }
    if (className) { td.className = className; }
    return td;
  }

  function badge(state) {
    var span = document.createElement("span");
    span.className = stateClass(state);
    span.textContent = state;
    return span;
  }

  function fillResult(td, task) {
    while (td.firstChild) { td.removeChild(td.firstChild); }
    if (task.download) {
      var link = document.createElement("a");
      link.className = "link";
      link.href = task.download;            // a URL the server built for this user's own receipt
      link.textContent = "Download PDF";
      td.appendChild(link);
      td.appendChild(document.createTextNode(" "));
    }
    td.appendChild(document.createTextNode(task.error || task.result || "—"));
  }

  function renderTasks(tasks) {
    var body = root.querySelector("[data-celery-tasks] tbody");
    if (!body) { return; }
    var rows = document.createDocumentFragment();
    if (!tasks.length) {
      var empty = document.createElement("tr");
      empty.className = "celery-empty";
      var td = document.createElement("td");
      td.colSpan = 7;
      td.className = "muted";
      td.textContent = "No lab tasks yet.";
      empty.appendChild(td);
      rows.appendChild(empty);
    }
    tasks.forEach(function (task) {
      var tr = document.createElement("tr");
      tr.setAttribute("data-task-id", task.id);
      var what = cell(null, "cache-step");
      what.textContent = task.label;
      var note = document.createElement("span");
      note.className = "muted small celery-note";
      note.textContent = task.task + " · queued " + (task.queued_at || "").slice(11, 19) + " UTC";
      what.appendChild(note);
      var state = cell("State", "cache-outcome");
      state.appendChild(badge(task.state));
      var id = cell("Task");
      var code = document.createElement("code");
      code.textContent = task.short;
      id.appendChild(code);
      var retries = cell("Retries", "num");
      retries.textContent = String(task.retries);
      if (task.countdowns && task.countdowns.length) {
        var waited = document.createElement("span");
        waited.className = "muted small";
        waited.textContent = " (waited " + task.countdowns.join(", ") + " s)";
        retries.appendChild(waited);
      }
      var runtime = cell("Execution", "num");
      runtime.textContent = ms(task.runtime_ms);
      var total = cell("Total", "num");
      total.textContent = ms(task.total_ms);
      var result = cell("Result", "celery-result");
      fillResult(result, task);
      [what, state, id, retries, runtime, total, result].forEach(function (td) { tr.appendChild(td); });
      rows.appendChild(tr);
    });
    while (body.firstChild) { body.removeChild(body.firstChild); }
    body.appendChild(rows);
  }

  function renderSteps(tasks) {
    var byId = {};
    tasks.forEach(function (task) { byId[task.id] = task; });
    root.querySelectorAll("[data-celery-steps] tr[data-task-id]").forEach(function (tr) {
      var task = byId[tr.getAttribute("data-task-id")];
      if (!task) { return; }
      var state = tr.querySelector('[data-field="state"]');
      if (state) { state.className = stateClass(task.state); state.textContent = task.state; }
      var runtime = tr.querySelector('[data-field="runtime"]');
      if (runtime && task.runtime_ms !== null) { runtime.textContent = ms(task.runtime_ms); }
      var total = tr.querySelector('[data-field="total"]');
      if (total && task.total_ms !== null) { total.textContent = ms(task.total_ms); }
      var result = tr.querySelector('[data-field="result"]');
      if (result) { fillResult(result, task); }
    });
  }

  function refresh() {
    if (inFlight || document.hidden) { return; }
    inFlight = true;
    fetch(statusUrl, {credentials: "same-origin", headers: {"Accept": "application/json"}, cache: "no-store"})
      .then(function (response) {
        if (!response.ok) { throw new Error("HTTP " + response.status); }
        return response.json();
      })
      .then(function (data) {
        renderMetrics(data);
        renderTasks(data.tasks || []);
        renderSteps(data.tasks || []);
        var updated = root.querySelector("[data-celery-updated]");
        if (updated) { updated.textContent = "Updated " + String(data.generated_at || "").slice(11, 19) + " UTC"; }
      })
      .catch(function (error) {
        var updated = root.querySelector("[data-celery-updated]");
        if (updated) { updated.textContent = "Live refresh paused (" + error.message + ")"; }
      })
      .then(function () { inFlight = false; });
  }

  function start() {
    if (timer === null) { timer = window.setInterval(refresh, POLL_MS); }
  }

  document.addEventListener("visibilitychange", function () { if (!document.hidden) { refresh(); } });

  // Slow demos keep the page waiting on purpose: say so, and prevent double submits.
  var form = root.querySelector("[data-celery-form]");
  if (form) {
    form.addEventListener("submit", function (event) {
      var button = event.submitter;
      var busy = root.querySelector("[data-celery-busy]");
      if (busy && button) { busy.textContent = "Running “" + button.textContent.trim() + "”…"; }
      window.setTimeout(function () {
        form.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
      }, 0);                                   // after the browser has read the pressed button's value
      form.setAttribute("aria-busy", "true");
    });
  }

  // Back/forward cache: a restored page must not keep its buttons disabled.
  window.addEventListener("pageshow", function () {
    if (!form) { return; }
    form.querySelectorAll("button").forEach(function (b) { b.disabled = false; });
    form.removeAttribute("aria-busy");
  });

  start();
})();
