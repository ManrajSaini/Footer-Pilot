# FooterPilot V1: what is left before launch

Written on 2026-11-27, after the ninth review round, and kept up to date since (last on
2026-11-28). No code findings are open. Everything here needs the owner's accounts or a
decision. The step-by-step versions of the checks are
in `README.md` ("Launch checklist", "Deploying to Render", "Plans and billing"); the
background is in `plan.md`, sections 16 to 20. Ideas for after V1 are in `later.md`.

Tick an item here when it is done, and record the result in the README table it belongs to.

## 1. Google, on a real Workspace test domain

- [ ] Google's requirements for the restricted `gmail.settings.basic` scope. Looked up on
      2026-11-27 (Google's "Restricted scope verification" page and its verification FAQ):
      - Domain-wide delegation is **not** an exemption. The "domain-wide installation"
        exception removes brand verification only; the page says "if your app utilizes
        restricted or sensitive scopes, app verification is required".
      - Restricted scopes also bring an annual security assessment (CASA) when the data is
        reached from or through a server, which is our case.
      - Not documented anywhere: how this is enforced for a service account that is only
        authorised in customers' Admin consoles (no consent screen). Two forum questions
        about exactly this have no answer from Google.
      - **Decision (owner, 2026-11-27): launch without verification and the assessment,
        on domain-wide delegation alone, and pay for them from revenue.** Other signature
        products are set up the same way (whether they are verified is not known). The
        accepted risk: Google's wording asks for both, so Google could restrict the
        project, and a larger customer's security team may ask for them.
      - Until then: never say "verified by Google" anywhere; keep the sign-in screen on
        `openid email profile` only (it then needs no restricted-scope review); keep
        production in its own Google Cloud project.
      - Do it when the first of these happens: a customer asks, Google writes to us, or
        about ten paying customers. Cost then: roughly $540 to $720 a year (to be
        confirmed with the assessor) and a few weeks.
- [x] After applying a signature, run `python -m app.cli signature-check <address>`.
      Gmail must return the stored signature unchanged; removal relies on it.
      Done 2026-11-28: yes on all four test mailboxes.
- [x] Edit a signature by hand in Gmail, then run "Remove from everyone": that mailbox is
      listed as left alone, and the others are emptied. Done 2026-11-28.
- [x] Edit a signature by hand, then exclude that person: the row says "Left as it is".
      Done 2026-11-28.
- [x] Disconnect, then reconnect through the wizard. Done 2026-11-28.
- [ ] At deployment: publish the Google OAuth consent screen (it is in Testing), with
      the privacy link pointing at the real site. No logo, to avoid brand verification.

## 2. Deployment

- [ ] Apply `render.yaml` on Render. It has never been applied, so the first deploy is its
      test. Check the region before the first deploy; it cannot be changed later.
- [ ] Run the first-deploy checks in the README: migrations, `/healthz`, `/healthz/worker`,
      HTTPS headers, the rate limit seeing each visitor's own address, a database restore.
- [ ] Point an uptime monitor at `/healthz/worker`.
- [ ] Cloudflare R2: bucket with a public address; upload a logo and see it load in a
      received email.
- [ ] Count database connections against the plan's limit (each web process can open two
      more than its pool).
- [ ] Set `SENTRY_DSN` and see one test error arrive.

## 3. Razorpay in test mode, on the public address

- [ ] Register the webhook; a purchase and a cancellation each arrive and are applied.
- [ ] A renewal on its date, successful and failed.
- [ ] The return to free when a cancelled plan's paid month runs out.
- [ ] One change of seats with the running subscription cancelled first: once paid, once
      abandoned. (The switch `SEAT_CHANGES_ENABLED` was removed on 2026-11-28: every
      paying customer can change seats, and added seats are charged by the day.)
      - Paid: done locally on 2026-11-28 (no webhook). The approved 4-seat subscription
        was cancelled at Razorpay two seconds before the 7-seat one was created. The one
        cancelled was waiting for the paid month to end, not one being charged.
      - Also on 2026-11-28: a purchase with two subscriptions left open by earlier code
        cancelled both first.
      - Abandoned: done locally on 2026-11-28, with the per-day price (₹185.23 for one
        seat, 58 days left of a 31-day cycle). The 7-seat subscription was cancelled
        one second before the unpaid 8-seat one was created; the plan and its 7 seats
        stay until the paid time ends, and the page says so.
      - Still to do: both once more on the public address, with the webhook.
- [x] Recovery of a lost checkout by its attempt id. Done locally on 2026-11-28: the
      row of the unpaid 8-seat subscription was deleted and its attempt reopened; the
      worker found it at Razorpay by the attempt id, gave it its row back, cancelled it
      and closed the attempt. It did so on its second ten-minute round: on the first,
      Razorpay answered "Too many requests" (its rate limit), the worker logged it and
      tried again ten minutes later, as intended. That answer is now treated as
      "try again later" everywhere (it was classed as a refusal before).
- [ ] With a halted test subscription, buy again: the halted one is cancelled first.

## 4. Launch checklist and carried-over checks

- [ ] The 14-step end-to-end run in the README, under 15 minutes from sign-in to signatures
      applied.
- [ ] The staging checks listed under it (worker killed mid-run, ownership, take-over,
      Disconnect during a run, click counting switched off, no query strings in the log).
- [ ] Signature layout, links and images in mail received by Outlook and Apple Mail.
- [ ] The banner image in a received email, and clicks counted from other devices.
- [ ] Delete the test account: rows gone, R2 folder gone, no live subscription at Razorpay.

## 5. Decisions and non-code work

- [x] Legal review of `/privacy` and `/terms`; fill in the parts in [square brackets];
      remove `draft=True` in `app/web/public.py`. Done 2026-11-29: every part is
      filled in and the owner accepted the pages as final, without a lawyer's review
      (the points a lawyer or accountant should still see are listed below).
      - Filled in on 2026-11-29 from the owner's answers: the business (FooterPilot,
        Mohali, Punjab, India), no GST registration yet, 30 days' notice of a price
        change, the courts at Mohali. A contact page (`/contact`) was added.
      - Refund policy (the owner's decision): no refunds, except a charge made in
        error, which is returned in full.
      - Written without legal advice, for a lawyer or accountant to check: the limit
        on liability; payment records kept up to eight years; the wording on GST;
        the paragraph on data handled outside India; the rights under Indian data
        protection law.
      - Promises the pages now make, to keep or to change: an email to every
        administrator 30 days before a change of price or of the terms; an answer
        within two working days; unused accounts closed only after twelve months
        and 30 days' notice. FooterPilot sends no email by itself, so these are sent
        by hand.
      - To check at deployment: server logs kept at most 30 days and database
        backups at most seven days (both depend on the Render plan), and
        `HOSTING_REGION` matching the region in `render.yaml`.
      - Razorpay usually asks for a refund and cancellation policy and a contact
        page with an address before live mode (not re-checked): see section 6.
- [ ] Read `/security` once more against what is actually deployed.
- [x] Decide whether click counting and photos start switched off for the pilot.
      Decided 2026-11-28: both off. Click counting is off for a new organisation
      until the admin switches it on in Settings (existing ones keep what they
      have). A new design shows photos only with the Photo template; the admin can
      tick the box in the designer.
- [x] Decide whether the wizard should say "no access to messages" where it now says
      "cannot read, send or delete anyone's email". Decided 2026-11-28: changed to
      "cannot read or send anyone's email and has no access to messages. The only
      thing it changes is the signature."
- [x] Price and plans for launch. Decided on 2026-11-29, with the pricing research of
      2026-11-28 (`reports/`, not in git) in hand:
      - ₹99 per seat per month; the free plan covers 5 employees, with the link.
      - A company that goes from free to paid pays for every seat it buys.
      - The paid plan starts at 5 seats (`PAID_PLAN_MIN_SEATS`). No setup fee and no
        platform fee, and the pricing page says so.
      - Monthly billing only: no annual plan while the product is still changing.
      - India only for now: no prices in other currencies, international cards
        not switched on.
      - No 14-day trial: the free plan is the way to try it.
      - Refunds only for a charge made in error.
      - Not decided: a second, dearer plan (its features are not built), and lower
        rates for large teams.
- [ ] At deployment: `PRICE_DISPLAY` set to the price in words, and the Razorpay plan
      created at the same amount.
- [ ] `SUPPORT_EMAIL` is set on the development machine. At deployment: set the same
      address on Render, and send it a test message to see that it arrives.
- [ ] Wizard screenshots or a short video for the Admin console step.

## 6. Last

- [ ] A new Google Cloud project for production only, owned by the personal Google
      account. It costs nothing. The one used so far stays as the testing one.
      - Create the project; enable the Admin SDK API and the Gmail API.
      - Create a sign-in client (redirect address on the real site) and a service
        account with a key; put the new values in Render's settings.
      - Publish its consent screen (see section 1).
      - Check once on the test domain: sign in, authorise the new Client ID in the
        Admin console, apply one signature.
      - This must be done before the first customer: the Client ID a customer pastes
        into their Admin console belongs to the service account, so changing it later
        means every customer authorises again.
- [ ] Razorpay live mode: live keys, a live monthly plan, the webhook and its secret.
      International cards enabled on the account if selling outside India.
