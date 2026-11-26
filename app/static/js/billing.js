// Opens Razorpay Checkout for a subscription the server has just created, and reports
// the result back. Loaded on the billing page only, after Razorpay's checkout.js.
//
// The server sends an "open-checkout" event (HX-Trigger) carrying the options. After a
// successful payment the two values Razorpay returns are posted to /app/billing/confirm,
// where the server verifies them. Nothing here decides the plan.
(function () {
  const TARGET = "#billing-action";

  function show(message, kind) {
    const colours =
      kind === "error"
        ? "border-red-200 bg-red-50 text-red-900"
        : "border-slate-200 bg-slate-50 text-slate-700";
    const note = document.createElement("p");
    note.className = "mt-4 rounded-lg border px-4 py-3 text-sm " + colours;
    note.setAttribute("role", kind === "error" ? "alert" : "status");
    note.textContent = message;
    document.querySelector(TARGET).replaceChildren(note);
  }

  document.body.addEventListener("open-checkout", function (event) {
    const options = event.detail || {};
    if (typeof window.Razorpay !== "function") {
      show("The payment window could not be loaded. Check your connection, then try again.", "error");
      return;
    }
    const checkout = new window.Razorpay({
      key: options.key,
      subscription_id: options.subscription_id,
      name: options.name,
      description: options.description,
      prefill: options.prefill || {},
      // No saved cards: a subscription keeps its own payment approval, and this
      // avoids the payment window's extra sign-in step.
      remember_customer: false,
      theme: { color: "#3756d6" },
      handler: function (response) {
        const token = document.querySelector('meta[name="csrf-token"]');
        htmx.ajax("POST", "/app/billing/confirm", {
          target: TARGET,
          swap: "innerHTML",
          headers: { "X-CSRF-Token": token ? token.content : "" },
          values: {
            razorpay_payment_id: response.razorpay_payment_id,
            razorpay_signature: response.razorpay_signature,
          },
        });
      },
      modal: {
        ondismiss: function () {
          show("The payment window was closed. Nothing was charged.", "info");
        },
      },
    });
    checkout.on("payment.failed", function (response) {
      const reason = response && response.error && response.error.description;
      show("The payment did not go through" + (reason ? ": " + reason : ".") + " You can try again.", "error");
    });
    checkout.open();
  });
})();
