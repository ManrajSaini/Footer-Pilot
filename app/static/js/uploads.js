// Stops a file that is too large before it is uploaded, and says so next to the
// button. The server enforces the same limit; this only saves the wait and gives a
// clear message. Used by the logo and banner upload buttons.
(function () {
  document.addEventListener(
    "change",
    function (event) {
      const input = event.target;
      if (!(input instanceof HTMLInputElement) || input.type !== "file") return;
      const limit = Number(input.dataset.maxBytes);
      const file = input.files && input.files[0];
      if (!limit || !file || file.size <= limit) return;

      // Capture phase: this runs before HTMX sees the change, so nothing is sent.
      event.stopImmediatePropagation();
      input.value = "";
      const section = input.closest("[data-upload]");
      if (!section) return;
      let note = section.querySelector("[data-upload-error]");
      if (!note) {
        note = document.createElement("p");
        note.dataset.uploadError = "";
        note.className = "mt-1 text-xs font-medium text-red-700";
        note.setAttribute("role", "alert");
        section.appendChild(note);
      }
      const megabytes = Math.round(limit / (1024 * 1024));
      note.textContent = "That file is larger than " + megabytes + " MB. Choose a smaller image.";
    },
    true,
  );
})();
