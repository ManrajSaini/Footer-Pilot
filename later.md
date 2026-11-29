# FooterPilot — Later (V2 and beyond)

Not part of V1. Do not build any of this until `plan.md` is complete and V1 has paying customers.

## From idea.md (V2)

- **Microsoft 365 / Outlook support**: same product for Outlook on desktop, web and mobile. Looked up on 2026-11-27: Microsoft Graph has no way to set Outlook's signatures centrally, so this means an Outlook add-in or passing outgoing mail through our servers, a much larger build than the Gmail one. The permission side is lighter than Google's (admin consent; no paid assessment that we know of, not checked in detail).
- **Marketplace install**: Google Workspace Marketplace and Microsoft marketplace listings, including the required OAuth verification and security assessment.
- **Department and role-based signatures**: multiple signatures per organisation, assigned by department, office, country, Google group or org unit.
- **Scheduled and targeted campaigns**: banners with start and end dates, different banners per department or region.
- **Banner A/B testing**: two variants, compare click rates.
- **Advanced analytics**: clicks by department, campaign and period, with CSV export.
- **Legal disclaimers**: automatic notices that vary by country or department.
- **Employee self-edit with approval**: employees update allowed fields (pronouns, booking link, badges); brand elements stay locked.
- **Multiple admins and roles**: IT and marketing permissions, plus a change history (audit log).
- **MSP partner console**: one dashboard for many client organisations, partner pricing and reseller margin.
- **Integrations**: HR and CRM tools as data sources.
- **Security certification**: SOC 2 or ISO 27001, prepared answers for security questionnaires.

## Deferred from V1 by the plan

- **Drag-and-drop designer**: reorderable blocks first, free-form canvas after. Likely needs a richer frontend than HTMX.
- **More templates** and brand-coloured social icons.
- **Alias support**: signatures for secondary "send as" addresses, and a shorter reply signature.
- **Real-time directory updates**: Google push notifications instead of hourly polling.
- **Email notifications**: deployment failures, lost connection, over-limit warnings, a failed charge, a paid plan about to end, weekly click summary.
- **Per-employee click reports**: the data is already collected (`click_events.employee_id`); only the UI is missing.
- **Better bot filtering** for click counts, and an optional custom tracking domain per customer.
- **Image uploads in the public generator**, plus saved signatures behind a free account.
- **Offboarding for departed employees**: remove the signature when someone leaves the directory. (Removing it from every mailbox at once was built in Phase 8.)
- **Billing extras**: annual plans, multiple currencies, a merchant-of-record provider for global tax, invoices in-app.
- **Internal admin panel** for support (view organisations, re-run sync, impersonate).
- **Localisation** of the app and of signature field labels.

## Signature placement in replies (found in Phase 5 testing)

Gmail puts an API-set signature below the earlier messages in replies and forwards unless each person
ticks one box in Gmail settings, and Google exposes no way to set it for them. V1
shows employees how. Two ways other products remove the per-person step:

- **Browser extension**: inserts the signature in the compose window, under the reply.
  Admins can force-install it on managed Chrome. Desktop Chrome only; needs building,
  store review and upkeep. Fits the "we never touch your email" promise.
- **Server-side mode**: the customer adds a Google Workspace routing rule so outgoing
  mail passes through our servers, which add the signature after sending. Works on every
  device including mobile. Conflicts with the current privacy promise and the V1
  out-of-scope list (mail would pass through our systems), and makes us responsible for
  mail delivery. Only worth considering as an opt-in for larger customers.

## Billing follow-ups (found in Phase 7)

- **Signatures over the limit after a downgrade or a reduction in seats**: today they stay as
  they were and stop being updated. Decide whether to remove them, or to add the Powered-by
  link once.
- **Credit for seats given up before the renewal.** Added seats are charged by the day
  (since 2026-11-28). Choosing fewer seats gives nothing back for the days left: the
  seats paid for stay until the renewal.
- **Undo a scheduled change of seats or a cancellation without paying again.** Today a
  cancellation is undone by subscribing again, which needs a new approval in the payment
  window; a scheduled change of seats can only be replaced by another change.
- **Monthly charges above ₹15,000 on domestic cards** need the customer's approval each
  time (a bank rule). Larger customers may need invoicing or another payment method.

## Follow-ups from hardening (found in Phase 8)

- **Keep old links and images working after an account is deleted.** Today deleting an
  account removes its stored images and its link records, so the logo, photos and banner
  stop loading and counted links stop opening in signatures left in mailboxes and in
  emails already sent. "Remove the signature from everyone" now covers the mailboxes;
  for emails already sent, the option is to keep the redirect records (they hold only a
  destination address) and the images for a year after deletion.
- **Leaving in one step.** Delete account could offer to remove the signature from every
  mailbox first, instead of the admin doing the two steps in order.
- **Rate limits shared between instances.** They are held in memory by one web process.
  Running several web instances needs them in the database or a cache.
- **Telling customers about changes** to the terms, the privacy policy or prices. V1 sends
  no email and has no in-app notice.
- **A stricter script policy.** Alpine.js has a build that needs no `'unsafe-eval'`, at the
  cost of moving the expressions in the templates into script files.

## Left open after the launch-readiness reviews (2026-11-26 and 27)

Nine review rounds were worked through (`plan.md`, section 19). None of these blocks
V1; each is a known limit or a decision that could be revisited.

- **Which design revision each mailbox received.** Every run now keeps a list of its
  mailboxes and what became of each (`deployment_items`; kept for a week for runs that
  apply). The page of a run that applies still shows each person's latest result, and
  its counts mean "brought up to date", not "received revision N". Showing the run's
  own list, and recording the revision, would make those reports exact. Runs are
  deliberately not pinned to a design revision (`plan.md`, section 19).
- **A change of seats that is not paid for leaves the plan cancelled.** The running
  subscription is cancelled before the new one is created, so that Razorpay never
  holds two. Walking away from the payment therefore ends the plan with the paid
  month unless the admin buys again. Razorpay's update API, where the payment method
  allows it, would change the seats without any of this. A reminder before the paid
  month ends would also help (V1 sends no email).
- **Overriding several excluded people at once.** "Remove anyway" is per person.
- **Finding a lost subscription without listing.** Razorpay cannot search by notes,
  so a subscription whose answer was lost is found by listing those created around
  the attempt (ten minutes before to an hour after, up to 2,000) and reading their
  notes. If Razorpay adds an idempotency key for creating subscriptions, use that
  instead.
- **A stricter rule after a checkout that got no answer.** Today the admin may buy
  again one minute after a request to Razorpay that was never answered, while the
  earlier attempt goes on being looked for (and is cancelled if it turns up). The
  stricter rule, creating nothing until the earlier attempt could no longer be
  approved, keeps a paying customer waiting for up to an hour. It is a one-line
  change in `_settle_attempts` if experience with real Razorpay calls for it.
- **Old checkout attempts are never pruned** for accounts that still exist. A row
  per checkout is small, but a clean-up of attempts that were closed long ago
  (as already happens for deleted accounts) would keep the table tidy.
- **A dashboard for billing recovery.** Open attempts, subscriptions waiting to be
  cancelled and events not applied yet are only visible in the database and the
  log. The internal admin panel above is the place for them.
- **Mailbox writes are not exactly-once.** If a worker dies after Gmail accepted a
  write and before the result was saved, the job runs again and writes the same
  content. Counts stay right and the mailbox ends up the same, so this is accepted;
  recording an intent before each write would remove the repeat.
- **A database lock that needs no second connection.** Saving "Razorpay is being
  asked" uses a connection from a small pool of its own, because the request's own
  connection must keep the billing lock. A lock held across commits would do away
  with that, at the cost of having to release it by hand on every path.
- **Writes after an address changes hands.** Removing asks Google who holds an address
  now. Applying does not, so for up to an hour a newcomer who was given a leaver's
  address could receive the signature with the leaver's details, until the next sync.
- **Type checking as a gate.** `pyright` still reports about 45 findings in the app
  (mostly ORM and enum typing). Clean them up, then add it to CI.
- **Retention.** Click counts and old photo versions are kept until the account is
  deleted. Decide whether to delete click counts after a fixed time.
- **Service-account key.** One key signs for every customer. Look at keyless signing,
  and at the least keep staging and production on separate service accounts and practise
  replacing the key.
- **Ownership by more than one person.** Today another super admin can take over, and the
  earlier owner loses access. Several admins at once is the V2 item above.

## Decided or found on 2026-11-28 (checks with real accounts)

`plan.md`, section 20, has the background.

- **Google's verification and security assessment (CASA)** for the restricted Gmail
  settings scope. Deferred by the owner: V1 launches on domain-wide delegation alone.
  Do both when the first of these happens: a customer asks, Google writes to us, or
  about ten paying customers. Reported cost about $540 to $720 a year (to be confirmed
  with the assessor) and a few weeks. Until then nothing may say "verified by Google".
- **Recognising Razorpay's rate limit by its status code.** Today it is recognised by
  the words "Too many requests", because Razorpay's library passes on only the text.
  If the wording changes, it is shown as a refusal again (harmless, less friendly).
- **Fewer calls to Razorpay.** The worker's ten-minute round and the daily check ask
  about each open attempt and subscription one by one. Test mode answered one round
  with its rate limit; the round simply tried again. With many customers, spread the
  calls out or back off after a limit.
- **Signatures written before the read-back record existed** have none, so removal
  leaves them alone until they are applied again. Only the test domain had such
  mailboxes; no customer can.
- **One dialog for every confirmation.** The four short confirmations use the app's
  dialog (`confirm.js`); the longer ones (apply to everyone, remove, disconnect,
  delete) are still separate Alpine dialogs. They look the same; the code is double.

## Pricing, left for later (2026-11-29)

From the pricing research (`reports/`, not in git) and the owner's decisions for launch.

- **A second, dearer plan** (the research suggests about 1.5 times the price) once its
  features exist: signatures by department or group, scheduled and targeted banners,
  several admins, analytics export.
- **Lower rates for large teams.** At a flat ₹99 a 200-person company pays two to three
  times what the cheapest rivals charge.
- **Annual billing**, as a year paid once (almost every annual bill would be above the
  ₹15,000 that a card mandate allows without approval each time). Not while the
  product is still changing.
- **A trial of the paid plan.** With no refunds, a company larger than the free plan
  covers cannot see the full rollout before paying. Fourteen days of the paid plan,
  falling back to free, would close that.
- **Customers outside India**: international cards at Razorpay, prices in dollars,
  and Google's verification first.
- **Testing the price**: conversations with Workspace admins, and a discount code for
  alternate weeks, before changing the list price.

## Growth work (non-code or mostly content)

- Comparison pages against existing signature tools.
- More SEO landing pages built on the generator (per email client, per profession).
- Review-site listings (G2, Capterra) and a prompt asking happy customers for reviews.
