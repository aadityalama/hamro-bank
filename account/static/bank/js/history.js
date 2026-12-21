/* Banking Concurrency Lab — Transaction History filters (Step 14D). Vanilla JS, optional.
 *
 * Only keeps the period selector and the custom dates consistent while the user edits:
 *   typing a date      -> period becomes "Custom dates"
 *   choosing a preset  -> the custom dates are cleared
 * The server validates every filter on its own; the page works the same without this script.
 */
(function () {
  "use strict";
  const form = document.querySelector("[data-history-form]");
  if (!form) return;
  const period = form.querySelector('[name="period"]');
  const dates = [...form.querySelectorAll('[name="start"], [name="end"]')];
  if (!period) return;

  dates.forEach((input) => input.addEventListener("change", () => {
    if (dates.some((d) => d.value)) period.value = "custom";
  }));
  period.addEventListener("change", () => {
    if (period.value !== "custom") dates.forEach((d) => { d.value = ""; });
  });
})();
