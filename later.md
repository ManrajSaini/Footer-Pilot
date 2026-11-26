# FooterPilot — Later (V2 and beyond)

Not part of V1. Do not build any of this until `plan.md` is complete and V1 has paying customers.

## From idea.md (V2)

- **Microsoft 365 / Outlook support**: same product for Outlook on desktop, web and mobile.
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
- **Refund or credit when seats are added late in a cycle**: extra seats cost a full month
  whatever day it is (the owner's decision). Proration is the alternative.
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
- **Rate limits shared between instances.** They are held in memory by one web process.
  Running several web instances needs them in the database or a cache.
- **Telling customers about changes** to the terms, the privacy policy or prices. V1 sends
  no email and has no in-app notice.
- **A stricter script policy.** Alpine.js has a build that needs no `'unsafe-eval'`, at the
  cost of moving the expressions in the templates into script files.
- **Worker health in `/healthz`**, so the host can alert when the worker stops, instead of
  someone noticing that the heartbeat lines have stopped.

## Growth work (non-code or mostly content)

- Comparison pages against existing signature tools.
- More SEO landing pages built on the generator (per email client, per profession).
- Review-site listings (G2, Capterra) and a prompt asking happy customers for reviews.
