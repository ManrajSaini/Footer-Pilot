// Shows the app's own confirmation box, instead of the browser's, for every button
// that carries hx-confirm.
//
// The text of hx-confirm is the explanation. A button may add:
//   data-confirm-title    the heading (default "Are you sure?")
//   data-confirm-action   the label of the button that goes ahead (default "Continue")
//   data-confirm-danger   that button is red
//
// The box itself is the <dialog id="confirm-dialog"> in app/_layout.html. Where it is
// missing, or the browser has no <dialog>, HTMX asks with the browser's box as before.
(function () {
  let pending = null;

  function show(dialog, detail) {
    const source = detail.elt;
    const ok = dialog.querySelector("[data-confirm-ok]");
    dialog.querySelector("[data-confirm-title]").textContent =
      source.getAttribute("data-confirm-title") || "Are you sure?";
    dialog.querySelector("[data-confirm-text]").textContent = detail.question;
    ok.textContent = source.getAttribute("data-confirm-action") || "Continue";
    ok.toggleAttribute("data-danger", source.hasAttribute("data-confirm-danger"));
    pending = detail;
    dialog.returnValue = "";
    dialog.showModal(); // the focus lands on Cancel, the first button
  }

  document.addEventListener("htmx:confirm", function (event) {
    const dialog = document.getElementById("confirm-dialog");
    if (!event.detail.question || !dialog || typeof dialog.showModal !== "function") return;
    event.preventDefault();
    show(dialog, event.detail);
  });

  document.addEventListener("DOMContentLoaded", function () {
    const dialog = document.getElementById("confirm-dialog");
    if (!dialog) return;
    dialog.querySelector("[data-confirm-cancel]").addEventListener("click", function () {
      dialog.close("");
    });
    dialog.querySelector("[data-confirm-ok]").addEventListener("click", function () {
      dialog.close("ok");
    });
    // A click on the dimmed area around the box.
    dialog.addEventListener("click", function (event) {
      if (event.target === dialog) dialog.close("");
    });
    // Also reached by the Escape key, which leaves returnValue empty.
    dialog.addEventListener("close", function () {
      const detail = pending;
      pending = null;
      if (detail && dialog.returnValue === "ok") detail.issueRequest(true);
    });
  });
})();
