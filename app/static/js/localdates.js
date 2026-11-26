// Shows dates in the viewer's own time zone.
//
// The server writes each date as <time datetime="..." data-local-date>24 Dec 2026</time>,
// with the UTC date as its text. This replaces the text with the same moment as the
// viewer's clock sees it (25 Dec in India), so it matches what their bank and the
// payment provider show. Without JavaScript the UTC date simply stays.
(function () {
  const format = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric" });

  function localise(root) {
    root.querySelectorAll("time[data-local-date]").forEach(function (element) {
      const moment = new Date(element.getAttribute("datetime"));
      if (isNaN(moment)) return;
      element.textContent = format.format(moment);
      element.removeAttribute("data-local-date");
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    localise(document);
  });
  // Fragments swapped in by HTMX.
  document.addEventListener("htmx:afterSettle", function (event) {
    localise(event.target.parentElement || document);
  });
})();
