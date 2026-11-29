# FooterPilot

Company-wide email signature manager for Google Workspace. Product description: `idea.md`. Build plan: `plan.md`. Deferred ideas: `later.md`.

## Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- Docker (for the local Postgres database)

## First-time setup

```sh
uv sync                              # install dependencies into .venv
cp .env.example .env                 # optional: the defaults work for local development
docker compose up -d                 # start Postgres (creates dev and test databases)
uv run python -m app.cli migrate     # create tables and the job queue schema
uv run python scripts/tailwind.py build   # build app/static/css/app.css
```

## Everyday commands

| Task | Command |
|---|---|
| Run the web app (http://127.0.0.1:8000) | `uv run python -m app.cli web --reload` |
| Run the background worker | `uv run python -m app.cli worker` |
| Queue a test job (the worker logs it) | `uv run python -m app.cli ping` |
| Read one mailbox's signature back from Gmail (read-only check) | `uv run python -m app.cli signature-check someone@yourdomain` |
| Apply migrations | `uv run python -m app.cli migrate` |
| Create a migration after changing models | `uv run alembic revision --autogenerate -m "describe change"` |
| Rebuild CSS while editing templates | `uv run python scripts/tailwind.py watch` |
| Run tests | `uv run pytest` |
| Lint and format | `uv run ruff check .` and `uv run ruff format .` |

The health check is at `/healthz` (returns 503 when the database is unreachable).

## Background worker

Directory sync runs in the worker, not in the web process. Keep `uv run python -m app.cli worker` running in a second terminal, otherwise "Sync now" and the wizard's last step wait until the page reports that the sync did not finish.

While it runs, the worker also acts on its own schedule (times in UTC):

- **Every hour** it reads each connected organisation's Google directory. If a signature has been applied to everyone, new hires and people whose details changed get it straight after.
- **Every day at 03:30** it re-applies the live signature to every included mailbox, for organisations with that setting on (Settings page, on by default).
- **Every day at 02:00** it confirms each paid subscription with the payment provider, in case a notification from them never arrived (see Plans and billing).
- **Every five minutes** it records a heartbeat, which `/healthz/worker` reads (see Error reporting and monitoring).
- **Every ten minutes** it removes the stored images of accounts that were deleted.
- **Every ten minutes** it asks Razorpay about checkouts that were sent and never answered (see "If Razorpay's answer is lost"), including those of accounts deleted since.
- **Every ten minutes** it puts back in the queue any job that a worker was running when it was killed. Such a job would otherwise stay "running" for ever and block every later job for the same mailbox. A job that is run a second time this way does nothing if its result was already saved: every run keeps a list of its mailboxes, and each mailbox is written and counted once per run.
- **Every day at 03:15** it deletes those lists for runs that applied the signature more than a week ago. Lists of removals are kept.

After each hourly reading the worker also checks that every covered mailbox holds the signature it should, and updates the ones that do not. This repairs anything lost earlier (a worker that stopped half-way through "Apply to everyone", a plan change whose update never started), whether or not the daily re-apply is on. A mailbox that failed is tried again only when what should be written has changed since, so one that keeps refusing is not retried every hour. A "Remove from everyone" whose jobs were lost is finished too: each removal keeps its own list of mailboxes, and the ones it never reached are carried on with. The check does not look at what employees typed into Gmail themselves; undoing that is the daily re-apply's job.

With `GOOGLE_MODE=real` these write to real mailboxes without anyone clicking anything. Stop the worker when you do not want that.

## Applying a signature

On the Signature page, "Apply to me only" writes the current draft to your own mailbox at once. "Apply to everyone" makes the draft live and queues one job per included employee; the progress page follows it. Both overwrite whatever signature the mailbox had, and FooterPilot cannot restore the old one.

Images only load in real email when they are hosted publicly (`STORAGE_BACKEND=r2` and a public `ASSET_BASE_URL`). With local storage the designer shows a warning: text and links work, but logos, photos and social icons appear broken.

### What Google does not let an app control

Both were checked against Google's Gmail API reference and on the real test domain
(2026-11-20). FooterPilot sets the signature text; these two things belong to Gmail.

- **Where the signature sits in a reply or forward.** By default Gmail puts it below
  the earlier messages, where it is hidden behind "show trimmed content" and piles up in
  long threads, and adds a "--" line above it. Each person fixes all of this with one
  tick box in Gmail: Settings > General > Signature > "Insert signature before quoted
  text in replies and remove the '--' line that precedes it" (it covers forwards too).
  There is no API field or admin setting for it.
  The app shows a ready-to-send note with these steps after applying and on Settings.
- **Employees can edit their signature.** Google has no lock. The daily re-apply puts
  the company signature back.

The products that avoid the first limit do it by routing all outgoing mail through
their own servers, or with a browser extension. See `later.md`.

### Checks on a real Workspace domain

To be run by hand against the test domain, with results recorded here.

| Check | Result |
|---|---|
| "Apply to me only" writes the signature to the admin's real mailbox | Works (2026-11-20, Classic layout) |
| User with no existing signature: the new one appears and is used for new mail | Yes (2026-11-20, a newly created user) |
| "Apply to everyone" updates every included mailbox and the summary matches | Yes (2026-11-20, 3 mailboxes) |
| User with one existing signature: it is replaced | Yes, visible after the person reloads Gmail (2026-11-20) |
| Excluding someone who already has the company signature | Removes it from their Gmail; including them again applies the current one (2026-11-20) |
| User with several signatures saved in Gmail: which one is used for new mail | The company signature is added as a new one and becomes the default for new mail. Their own saved signatures are kept, not replaced (2026-11-20) |
| Signature appears on forwards | Yes, but below the forwarded message until the person ticks the Gmail setting above (2026-11-20) |
| Signature appears on replies | Yes, but below the quoted thread until the person ticks the Gmail setting above (2026-11-20) |
| Gmail mobile app shows the signature | Yes (2026-11-20) |
| Layout, links and images in mail received by Gmail | Partly (2026-11-20): layout and text are correct in a received message. Images did not load, as expected with local storage. Links not checked |
| Layout, links and images in mail received by Outlook | not yet run |
| Layout, links and images in mail received by Apple Mail | not yet run |
| New user added in Google Admin gets a signature after the next sync | Yes, with no admin action, seconds after the sync (2026-11-20) |
| Job title changed in Google Admin changes that signature after the next sync | Yes (2026-11-20) |

## Banner and click counting

The Banner page puts one clickable image under everyone's signature. Upload an image (PNG, JPEG or GIF, up to 2 MB, shown at up to 600 px wide), say where it leads, add a description, check the preview and activate it. The description is required: it is what readers see when their mail program blocks images. Activating, replacing or removing a banner updates every included mailbox, with the same confirmation and progress page as "Apply to everyone". Earlier banners stay listed with their clicks.

With click counting on (Settings; off until the admin switches it on), the banner, website and social links in a signature point at `{TRACKING_BASE_URL}/c/<token>?e=<employee id>`. That address records the click and redirects to the real destination. Email and phone links are never changed. The Analytics page shows clicks per day and per link for the last 7, 30 or 90 days.

- A click row stores the link, the time and whose signature it was. No IP address and no user agent is kept.
- Mail security scanners and link previewers that identify themselves are stored but not counted. Some do not identify themselves, so the numbers are a guide.
- Changing a link's destination, or replacing the banner, creates a new counted link. Old ones keep redirecting, so links in emails already sent keep working.
- Switching click counting off puts the real addresses back in every signature.

**On a development machine** `TRACKING_BASE_URL` defaults to `APP_BASE_URL`, usually `http://127.0.0.1:8000`. Counted links in real email then only open on that machine. Before applying to real mailboxes from a development machine, switch click counting off in Settings (the pages warn about this), or set `TRACKING_BASE_URL` to a public address that reaches the app.

Checks on the real test domain. Those marked as run were done from a development machine, where counted links only open on that machine and images are not hosted; the rest need a public address and hosted images.

| Check | Result |
|---|---|
| Activating, replacing and removing a banner updates every included mailbox | Yes (2026-11-21, 4 mailboxes) |
| An activated banner appears in a received email, with its image | Partly (2026-11-21): the banner is there and clickable, shown as its description. The image did not load, as expected with local storage |
| Clicking the banner in a received email opens its target | Yes, on the development machine (2026-11-21) |
| The click appears on the Analytics page | Yes (2026-11-21) |
| The website link in a received email opens the right page and is counted | Yes, on the development machine (2026-11-21) |
| Switching click counting off puts the real addresses back | Yes (2026-11-21) |
| Banner image loads in a received email | not yet run |
| Clicks from another device or another person are counted | not yet run |

A click made while writing a message (on the signature in the draft) is counted like any other: it is the same link, and the request does not say where it was clicked.

## Plans and billing

**Free plan.** Covers up to `FREE_PLAN_MAX_EMPLOYEES` included employees (default 5), and signatures carry a "Powered by FooterPilot" link.

**Paid plan.** The admin buys a number of **seats**, at least `PAID_PLAN_MIN_SEATS` (5): a smaller team can still buy the plan, to remove the link, and pays for five. There is no setup or platform fee. one seat covers one employee, and the link is removed. It is a monthly Razorpay subscription for that many seats. Buying, changing and cancelling are on the Billing page; `/pricing` describes the plans (`PRICE_DISPLAY` is the text shown there, and the Billing page shows the per-seat price read from the Razorpay plan).

On either plan, anyone included beyond what the plan covers is "over the plan limit": they are not written to, and the dashboard, the employees page and the designer say so. Who is covered follows a fixed order: people who already have the company signature, then whoever FooterPilot saw first, then by address. Excluding someone gives their place to the next person. A seat (or a place within the free limit) is only ever used by someone with a Gmail mailbox: a person the directory lists without one is reported as skipped and takes none.

### Changing the number of seats

Razorpay does not let the amount of a running subscription be changed for most payment methods (see below), so a change of seats is a new subscription that starts billing at the next renewal. Razorpay never holds two subscriptions that could be charged: the running one is cancelled first, and the new one is only created once Razorpay has confirmed that.

1. The admin enters the new number and sees the price, and a notice of what continuing does, before anything is created or cancelled.
2. When they continue, FooterPilot cancels the running subscription at Razorpay (and one already approved for the next cycle, if there is one). If Razorpay does not confirm it, nothing else happens and the admin is asked to try again. The month already paid for is kept on FooterPilot's side (`subscriptions.paid_through`), so the plan and its seats stay as they are.
3. Then the new subscription is created and the payment window opens. Its billing starts when the month already paid for ends.
4. **More seats:** the extra seats are charged at approval by the day: a seat's monthly price, divided by the days in the cycle, times the days left until the renewal (today counts as a whole day; the result is rounded to the nearest paisa and is never below ₹1). With 10 of 30 days left, a ₹99 seat costs ₹33. They are covered as soon as that payment goes through, and are never free. If more than one cycle is already paid for, every day left is charged.
5. **Fewer seats:** nothing extra is charged. The seats already paid for stay until the renewal, then the lower number applies.

**If the payment is not completed**, the plan is left cancelled: it runs until the month paid for ends and then returns to free, unless the admin buys again before that. The notice in step 1 says so, the Billing page shows it afterwards ("cancelled to make way for the change of seats you started"), and the unpaid attempt can be paid for an hour or cancelled from that page. This is the price of never having two subscriptions. The same happens if Razorpay fails between steps 2 and 3: the cancellation is already on record, with the paid month kept, and buying again carries on.

**No switch.** Every paying customer can change seats on the Billing page (the owner's decision, 2026-11-28; until then it was behind `SEAT_CHANGES_ENABLED`, off by default). A change makes the same two calls to Razorpay as cancelling and buying again. A paid change was watched in Razorpay test mode on 2026-11-28; a change that is started and not paid for is still to be watched there (launch checklist).

If Razorpay should ever hold two live subscriptions all the same (the app no longer creates that state, but an event from Razorpay could describe it), the Billing page says that an earlier subscription is still being cancelled, the worker keeps trying to cancel the older one (every ten minutes for six hours, then daily), and within 48 hours of a charge it logs an error ("two subscriptions are about to be charged"), which reaches Sentry.

**If Razorpay's answer is lost.** Asking Razorpay for a subscription and saving its answer cannot be one step, so each checkout is written down first (`checkout_attempts`) and its id is sent along in the subscription's notes. If the answer never arrives, or cannot be saved, Razorpay may hold a subscription FooterPilot has no record of. Nobody was shown its payment window and it expires within the hour, but it is not left to that: before anything else is created for the organisation, Razorpay is asked for the subscription carrying that id, and if it exists it is recorded and cancelled. While Razorpay cannot be asked, nothing new is created. "Cancel", deleting the account, and the worker every ten minutes ask in the same way. Should Razorpay ever report such a subscription as paid, it is recorded and the customer gets the plan. Once such a subscription has been found, its id is kept on the attempt, and the attempt is closed only when Razorpay has confirmed the cancellation: if the cancellation fails, the worker tries again every ten minutes, by that id, without needing the list.

"Razorpay shows nothing" is not taken as proof that nothing exists, because nothing says a new subscription appears in Razorpay's list at once. That FooterPilot is asking Razorpay is saved straight before it asks, together with the last moment the subscription could be approved. An attempt that was sent and never answered therefore stays open, and is asked about again and again, until ten minutes after that moment; only then is it closed. In the meantime:

- For the first minute after the failed request no new subscription is created, and the admin is told to try again in a minute. That is guidance for retrying (our request gives up after 20 seconds, and Razorpay may still be carrying it out), not a guarantee.
- After that minute the admin can buy again, while the earlier attempt goes on being checked. If its subscription turns up later, it is recorded and cancelled. **This is a choice**: the stricter alternative, creating nothing until the earlier attempt's window has closed, would keep a customer who wants to pay waiting for up to an hour after a Razorpay timeout, to guard against a subscription nobody has been shown a payment window for.
- Saving "Razorpay is being asked" uses a second database connection, because the first one must keep the organisation's billing lock. That connection comes from two set aside for the purpose (`side_session` in `app/db.py`), not from the web server's ordinary pool, so a busy pool cannot hold a checkout up and checkouts cannot starve each other. Each web process can therefore open two connections more than its pool.
- A checkout that was written down and stopped before it asked Razorpay (a restart, or "Cancel" in another tab) left nothing there, and holds nothing up.

Cancelling the paid plan works the same way: every subscription that has not ended is cancelled at Razorpay at once (including a change of seats that was waiting for the renewal), and the plan and its seats stay in place until the end of the month paid for. A checkout that is under way in another tab is stopped too: it creates nothing once "Cancel" has returned.

Cancel also covers subscriptions that give no plan but are still open at Razorpay: a payment that was started and never finished, and a subscription that stopped after failed payments or was paused (Razorpay starts such a one again if a payment goes through). The Billing page shows a notice with a "Cancel this payment" or "Close it" button for these, also on the free plan.

Buying the plan when none is running closes those first as well: before a new subscription is created, every older one that has not ended at Razorpay is cancelled there, and if Razorpay does not confirm it, nothing new is created and the customer is asked to try again. So a first purchase, or buying again after a plan lapsed, never leaves an older subscription that could start charging again.

FooterPilot never uses Razorpay's "cancel at the end of the cycle". Razorpay accepts that request but shows no sign of it afterwards, in its API or its dashboard (the subscription still lists a next charge), so it could not be verified. Time that was paid for is recorded in `subscriptions.paid_through` instead, and the daily check ends the paid plan once it has passed.

### How the plan changes

- The plan and the seats change only when Razorpay reports a subscription's state: in a signed webhook (`POST /webhooks/razorpay`), or in answer to a question this server asks Razorpay. The checkout's success message is verified and then followed by such a question; it never sets anything by itself. Prices are worked out on the server from Razorpay's plan, never taken from the browser.
- The webhook only checks the signature and stores the event, then answers; Razorpay expects an answer within five seconds. The worker applies the event (the `billing` queue). An event that was stored but never applied is handed to the worker again when Razorpay repeats it, and by the daily check.
- After a payment the Billing page keeps asking Razorpay for up to ten minutes, so a late webhook (or none, on a development machine) does not leave it waiting. After that it stops and says the payment is not confirmed yet.
- All billing actions for one organisation run one at a time, so a double click, a webhook and the daily check cannot interleave. A subscription's record is never deleted, and it is only marked as ended when Razorpay says so.
- Only one payment attempt is knowingly left open. Starting another first cancels the earlier one at Razorpay, and if that is not confirmed, no new one is created. Each attempt can be approved for one hour, then expires at Razorpay (without an expiry Razorpay keeps it payable for 30 years). The one exception is a request to Razorpay that got no answer: a minute later the admin may start another, while the first is still being looked for (see "If Razorpay's answer is lost").
- Cancelling the plan also closes an attempt that is waiting for payment, and is not reported as done unless Razorpay confirms every cancellation.
- What is known about a subscription carries a time: when Razorpay created the webhook event, or when Razorpay was asked. Older news is ignored, so a webhook that arrives late cannot undo a newer answer.
- Every change of plan or seats rewrites the signatures of the employees now covered. After a downgrade, people over the limit keep the signature they had; it is no longer updated.
- A failed renewal keeps the paid plan while Razorpay retries, and returns the organisation to free when the retries run out.
- Once a day (02:00 UTC) the worker confirms each live subscription with Razorpay, which repairs a missed webhook, and returns an organisation to the free plan when the time it paid for has run out. It also asks about every unpaid attempt until Razorpay says it has ended, which finds a first payment that neither the webhook nor the browser reported.
- Billing dates are shown in the viewer's own time zone (from the browser), so they match what the payment provider and the bank show.
- Stored webhook events keep only the subscription part. Card, email and phone details of the payer are dropped.

### Trying it without Razorpay

`BILLING_MODE=fake` needs no account and moves no money. On the Billing page, buying or changing seats shows a simulated checkout, and once paid a panel offers buttons for what Razorpay would report next: the cycle ending, a failed charge, and the retries running out. Each one builds the event Razorpay would send, signs it and passes it through the real webhook handling. Production refuses to start in this mode.

### Using Razorpay

1. In the Razorpay dashboard (start in Test mode), enable Subscriptions and create a **plan**: billing frequency monthly, the amount being the price of one seat. Copy its id (`plan_...`).
2. Create **API keys** (Account & Settings > API keys) and copy the key id and secret.
3. Add a **webhook** (Account & Settings > Webhooks): URL `{APP_BASE_URL}/webhooks/razorpay`, a secret of your choosing, and all the `subscription.*` events. Razorpay does not accept `localhost` addresses, so this needs the app on a public address.
4. Set `BILLING_MODE=real`, `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`, `RAZORPAY_PLAN_ID` and `PRICE_DISPLAY`, then restart the web process and the worker.

What Razorpay's documentation says, and what its test mode did (2026-11-21 and 2026-11-25):

- **Rate limit.** Razorpay answers "Too many requests" when it is asked too often (seen in test mode on 2026-11-28). FooterPilot treats that as "try again later": a customer is told to try again in a minute, and the worker asks again on its next round.
- **A running subscription's quantity cannot be changed** for UPI, e-mandate or, as test mode showed, a domestic (Indian) card: "Only offers can be updated for subscriptions when payment mode is domestic card". This is why seats are changed with a following subscription.
- **Future start and upfront amount.** A subscription can be created with a `start_at` in the future and an upfront amount (`addons`). The documentation says the upfront amount is then what is charged at approval, and that with no upfront amount a small authorisation amount is charged and refunded. Test mode accepted such a subscription, and in a real test-mode payment window the upfront amount was what was charged. Razorpay's FAQ calls the separate "Add-ons" feature deprecated, so if upfront amounts stop working, this is the place to look.
- **Length.** A subscription needs a number of billing cycles. The API reference allows up to 100 years and the integration guide says 10; FooterPilot asks for 120 monthly cycles (10 years), which is inside both.
- **Currency.** The currency is the Razorpay plan's. International cards work for card subscriptions; UPI is INR only and capped per charge. For domestic cards, a monthly charge above ₹15,000 needs the customer's approval each time.
- **Webhooks** are delivered at least once, may arrive out of order, and are retried for 24 hours unless answered with a 2xx within 5 seconds. FooterPilot ignores repeats by event id, ignores an event older than the newest one already applied, and never revives a subscription that has ended.

Checks in Razorpay test mode:

| Check | Result |
|---|---|
| First purchase through Razorpay Checkout with a test card | Works from a development machine (2026-11-25): the plan switched after the server asked Razorpay, and 4 mailboxes lost the Powered-by link |
| Gateway calls: create, fetch, cancel now, read the plan's price, refusals turned into messages | Work (2026-11-25) |
| Creating a subscription with a future start and an upfront amount | Accepted by Razorpay (2026-11-25) |
| Adding seats through Checkout: the upfront amount is what is charged at approval | Yes (2026-11-25): going from 4 to 5 seats, Razorpay's window asked for ₹99, and the fifth seat was covered once paid |
| After a seat change the old subscription shows as Cancelled in Razorpay | Yes (2026-11-26), with the order used then: cancelled when the new one was approved. Since 2026-11-27 it is cancelled before the new one is created; that order is not yet run |
| A charge on the new subscription, started with "Charge this now" in Razorpay's dashboard | Works (2026-11-26): ₹495 for 5 seats was charged, the subscription became active and the Billing page was correct. The payment showed as waiting for a while before it completed |
| Choosing fewer seats | The Billing page says the change starts at the renewal with nothing to pay today (2026-11-26). The small refunded amount in Razorpay's window was not recorded |
| Cancelling: the subscription is Cancelled in Razorpay at once, and the Billing page says the paid plan lasts until the paid month ends | Yes (2026-11-26) |
| Buying again after cancelling | Works (2026-11-26) |
| The payment window lets the admin enter another email and a phone number | Yes (2026-11-26) |
| A subscription created with an expiry (`expire_by`), with and without a future start | Accepted and stored as sent; an unpaid one can be cancelled (2026-11-27) |
| Listing subscriptions with the query that looks for a lost one (`from`, `to`, `count`, `skip`) | Accepted, and each listed subscription carries its notes (2026-11-27, read-only) |
| A change of seats with the running subscription cancelled first, paid and abandoned | Paid: yes (2026-11-28, on a developer machine, so without the webhook): the approved subscription was cancelled at Razorpay two seconds before the new one was created, and a purchase the same day first cancelled two subscriptions left open by earlier code. Abandoned: yes (2026-11-28, same machine): the running one was cancelled a second before the unpaid one was created, and the Billing page said the plan ends with the paid time unless seats are chosen again |
| A subscription whose answer was lost is found by its attempt id and cancelled | Yes (2026-11-28, on a developer machine): with the subscription's row deleted and its attempt reopened, the worker found it at Razorpay, wrote the row again, cancelled it there and closed the attempt. That was its second ten-minute round after the change: on the first, Razorpay answered "Too many requests" (its rate limit), which the worker logged and tried again after |
| The webhook reaches the app | not yet run (needs a public address) |
| A renewal on its real date, successful and failed | not yet run |
| The return to free when a cancelled plan's paid month runs out | not yet run (automated tests only) |

## Who owns an organisation

The owner is the Google account that passed the connection check, identified by Google's account id, not by its email address.

- If the owner's address later signs in as a different Google account (the account was deleted and recreated, or the address was given to someone else), that account does not inherit the organisation and gets no access. Nothing else changes: the organisation stays connected and keeps running. The new account can take over only as below.
- A session belongs to the Google account that started it. It stops working if the user record is later bound to another account.
- A super admin of the same domain can take over from the "already set up" page (for example when the owner has left). They pass the same check with Google, it must be the same Google Workspace account the organisation was connected to, and the earlier owner loses access at once.

## Settings and leaving

The Settings page holds the organisation's name, the daily re-apply switch, the click counting switch, and three ways to leave. Only the admin who connected the domain can reach it. It stays reachable while the domain is disconnected.

- **Remove the signature from everyone** empties the signature in Gmail for every mailbox FooterPilot wrote one to, and switches the signature off so that nothing automatic (the hourly sync, the daily re-apply, a plan change) puts it back. The design stays as a draft, and "Apply to everyone" makes it live again. A progress page follows the run and lists any mailbox that still has the signature, with a "Try again" button. "Try again" goes only to the mailboxes that run failed on or did not reach: it does not switch the signature off again, and it touches no other mailbox. A removal is for the signature that was in the mailbox when it was asked for: if a mailbox is written again before its turn comes (an "Apply to me", for example), the newer signature is left where it is. Mailboxes FooterPilot never wrote to are not touched, and a signature someone had before FooterPilot cannot be restored. It needs the connection to Google, and it is refused while another run is writing mailboxes.
  Before a mailbox is emptied (here, and when someone is excluded) three things are checked: our record still stands for that address; Google, asked at that moment, says the address still belongs to the same account; and the signature Gmail holds is the one FooterPilot wrote (after every write FooterPilot reads the signature back and keeps a fingerprint of it). A signature the person has changed is left alone and listed on the progress page, where the admin can choose to remove it anyway. That choice covers the mailboxes listed there as left alone and no others, and only as long as they have not been written since (if the signature is applied again and the person changes it again, the earlier page no longer offers it): each removal stores its own list of mailboxes, a removal job does nothing for a mailbox that is not on it, and "Remove from everyone" itself never overrides. For one excluded person the same choice is "Remove anyway" in their row on the Employees page. If the removal's jobs are lost, the hourly check finishes it from that list.
  Signatures written before FooterPilot kept fingerprints (before 2026-11-27) cannot be told apart from changed ones, so a removal lists them as left alone and the admin confirms. Do not run "Apply to everyone" just to get fingerprints: it also overwrites what employees typed themselves.
- **Disconnect** stops the hourly directory reading and every signature update, and stops a run that is under way. It waits up to 45 seconds for writes that are already talking to Google, and no write starts after it returns. That holds for every write, including "Apply to me only", which waits for a Disconnect that is under way and then writes nothing. The dashboard then says either that everything has stopped, or, if that wait ran out, that a few writes may still be finishing. Nothing is deleted and no mailbox is touched. A paid plan keeps running, so cancel it on the Billing page first if needed. Verifying again in the setup wizard reconnects. Google's own access is removed separately, in the Admin console.
- **Delete account** asks the admin to type the domain, then, with the organisation's billing locked so that no checkout can start meanwhile:
  1. cancels every subscription at Razorpay that has not ended, including one that was never paid, and waits for Razorpay to confirm each. If one is not confirmed, nothing is deleted and the admin is told to try again. A checkout that was sent to Razorpay and never answered is asked about first; if Razorpay cannot say what became of it, its record (an id, a number of seats and times; nothing that says whose it was) is kept after the deletion, the worker goes on asking, and cancels the subscription if one turns up. If nothing has turned up when the subscription could no longer be approved (80 minutes at most), the record is closed and kept three more days, because Razorpay can still deliver an event about it for a day; such an event reopens it. Then it is deleted, unless an event that names it has been accepted and is still waiting for the worker: Razorpay does not send an accepted event again, so the record waits for it. If the subscription is known (it was found, or a signed event from Razorpay named it), the record is kept for as long as it takes Razorpay to confirm that the subscription has ended;
  2. deletes the organisation and everything that belongs to it (users, employees, design, banner, links, click counts, deployments, subscriptions);
  3. records, in the same transaction as step 2, that its stored images (the folder `orgs/<organisation id>/`) must be removed. The worker sweeps that folder every ten minutes for a day, so a storage outage, a lost job or a photo uploaded by a sync that was still running cannot leave images behind. A sweep that keeps failing is logged as an error once an hour. Copies can stay in caches outside our control (30 days for images stored from now on; images stored before 2026-11-26 were marked cacheable for a year).

Disconnecting and deleting do not touch mailboxes, so the order for a customer who wants the signatures gone is: remove the signature from everyone, then disconnect or delete. If signatures are still in mailboxes when an account is deleted, their logo, photos and banner stop loading and counted links stop opening; the confirmation says how many mailboxes are affected and points to the removal. In emails already sent, images and counted links stop working after a delete whatever was done first. Stored webhook events (`billing_events`) are kept as the record of payments; they hold a subscription's state and no personal details.

Checks. All three were run in a browser in fake mode on a scratch database (2026-11-26). On the real test domain:

| Check | Result |
|---|---|
| `python -m app.cli signature-check <address>` after applying: Gmail returns the stored signature unchanged | Yes (2026-11-28), on four mailboxes of the test domain: two reads in a row agree, and each matches what was saved after the write. Removal relies on this; if it ever says NO, removal leaves every signature alone and asks the admin |
| A person edits their signature in Gmail, then is excluded: it is left as it is | Yes (2026-11-28): the row said "Left as it is" and the edited signature stayed |
| A person edits their signature in Gmail, then "Remove from everyone": that mailbox is listed as left alone, the others are emptied | Yes (2026-11-28) |
| Remove the signature from everyone: a new email in each Gmail has no signature | not yet run (the run reported the mailboxes as emptied; a new email was not looked at) |
| After removing, the next hourly sync and the daily re-apply leave the mailboxes empty | not yet run |
| "Apply to everyone" after a removal puts the signature back for everyone included | not yet run |
| Disconnect, then reconnect through the wizard | Yes (2026-11-28) |
| Delete account: rows gone, stored images gone, Razorpay subscriptions cancelled | not yet run |

## Security

Every response carries these headers (`app/web/security.py`):

| Header | Value |
|---|---|
| `Content-Security-Policy` | Scripts only from this app and `*.razorpay.com`; frames and connections likewise; images from this app, `data:` and any HTTPS address; no plugins; the page cannot be framed |
| `Strict-Transport-Security` | One year, including subdomains. Production only |
| `X-Content-Type-Options` | `nosniff` |
| `X-Frame-Options` | `DENY` |
| `Referrer-Policy` | `strict-origin-when-cross-origin` (the click redirect sends `no-referrer`) |
| `Permissions-Policy` | No geolocation or microphone |
| `Cache-Control: no-store` | On everything under `/app`, `/auth` and `/dev` |
| `Cache-Control: public, max-age=31536000, immutable` | On `/static` files asked for with their content hash (`?v=...`), which is how every page links to them |

Two things to know before changing a template:

- **No inline scripts.** The policy blocks `<script>` blocks without `src` and `onclick`-style attributes. Put JavaScript in a file under `app/static/js/`. A test fails if a template breaks this rule. For the same reason a confirmation is never the browser's own box: put `hx-confirm` on the button (with `data-confirm-title`, `data-confirm-action` and, for something destructive, `data-confirm-danger`), and `js/confirm.js` shows it in the app's dialog.
- **Why `'unsafe-eval'` and inline styles are allowed.** Alpine.js and HTMX turn the expressions in the templates' own attributes into functions, which needs `'unsafe-eval'`. Signatures are laid out with inline styles, and their preview frames inherit the page's policy.

Other measures:

- The session cookie is `HttpOnly` and `SameSite=Lax`, and `Secure` in production. It holds the user id, the Google account id it was started by, and the CSRF token.
- No request body may exceed 8 MB. The limit is applied before any form is parsed, including for visitors who are not signed in. Uploads above 2 MB are also stopped in the browser with a message.
- The request log has one line per request with the method, path, status and time. It never has the query string (which can hold a sign-in code, an employee id or a search) or the visitor's address. Uvicorn's own access log is switched off for that reason. The hosting provider's proxy keeps its own logs, which the app does not control.
- Rate limits, per client address and held in memory by the web process:

  | Where | Limit | Over the limit |
  |---|---|---|
  | Starting or finishing a Google sign-in | 20 a minute | "Too many requests" page (429) |
  | Public generator preview | 120 a minute | 429 |
  | Counted links (`/c/...`) | 120 a minute | Still redirects, but the click is not recorded |

  They are per process, so they would under-count if the web service ran as several instances.
- Dependencies were checked with `uvx pip-audit` on 2026-11-26: no known vulnerabilities. Run it again before each release:

  ```sh
  uv export --no-dev --format requirements-txt --no-hashes -o requirements-audit.txt
  uvx pip-audit -r requirements-audit.txt --disable-pip --no-deps
  ```
- Logs carry internal ids only. Signature HTML, tokens and keys are never logged.

## Error reporting and monitoring

- **Sentry** is off unless `SENTRY_DSN` is set. When on, the web process and the worker report unhandled errors and anything logged at ERROR level, such as a failed background job. Reports carry the stack trace and recent log lines only: cookies, headers, query strings, request bodies, local variables and database values are all switched off (`app/observability.py`).
- **Worker heartbeat.** Every five minutes the worker logs `worker heartbeat`. If those lines stop, no directory sync, signature update or billing check is running.
- **Health checks.** `/healthz` returns 503 when the web process cannot reach the database; the host uses it. `/healthz/worker` returns 503 when the worker has not completed its five-minute heartbeat job for 12 minutes (it is down or stuck), when any job on any queue has been waiting to run for more than 15 minutes (it is not keeping up), or when a job has been running for more than 30 minutes (it hangs). Point an uptime monitor at `/healthz/worker`: a healthy web process says nothing about the worker. "ok" means the worker is alive and getting through its queue. It does not mean every job succeeded: failures are in the log, in Sentry and on the pages they belong to.

## Signing in during development

Open the app at the address in `APP_BASE_URL` (default `http://127.0.0.1:8000`), not `localhost`: the session cookie and Google's redirect are tied to that exact host.

**Without Google (fake mode).** Set `GOOGLE_MODE=fake` and `DEV_LOGIN=true` in `.env`, then open `/dev/login`. The part of the address after `@` becomes the company. The part before `@` decides how the connection check behaves:

| Address starts with | Behaviour |
|---|---|
| `nodelegation` | Delegation has not been added in the Admin console |
| `nogmail` | Delegation is missing the Gmail scope |
| `notadmin` | The signed-in user is not a Workspace admin |
| `outage` | Google is unreachable |
| anything else | Everything works |

**With real Google.** Set `GOOGLE_MODE=real` and fill in `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_SERVICE_ACCOUNT_JSON` and `GOOGLE_DWD_CLIENT_ID`. The OAuth client's authorised redirect URI must be `{APP_BASE_URL}/auth/google/callback`. While the Google app is in Testing mode, each person who signs in must be listed as a test user. Then sign in at `/signup` with a Workspace super admin and follow the wizard.

## Notes

- **Tests** use the `footerpilot_test` database from docker-compose and an in-memory job queue. They never call a real external service. Postgres must be running.
- **Database host:** use `127.0.0.1`, not `localhost`. On Windows, `localhost` tries IPv6 first and each connection stalls for seconds against Docker's port mapping.
- **Windows:** always start the app through `python -m app.cli`. It selects an event loop that the Postgres driver supports; plain `uvicorn app.main:create_app` does not.
- **Static files in templates:** link to them with `static_url('js/name.js')`, not a plain path. It adds the file's content hash to the address, so browsers fetch a changed stylesheet or script at once instead of using an old copy.
- **CSS:** `app/static/css/app.css` is generated and not committed. The build script downloads the Tailwind standalone CLI into `.tools/`. If that download is blocked and Node is installed, it installs the same Tailwind version from npm instead.
- **Vendored scripts:** HTMX 2.0.11 and Alpine.js 3.17.5 live in `app/static/vendor/`. To upgrade, replace the files and update the two `<script>` tags in `app/templates/base.html`.
- **Signature templates:** the email-safe HTML templates are in `app/signatures/templates/`. Tests pin their exact output in `tests/signatures/golden/`; after an intentional change run `UPDATE_GOLDEN=1 uv run pytest tests/signatures/test_render.py` and review the diff.
- **Social icons:** signatures link to `{ASSET_BASE_URL}/static/social/<network>.png`. On a local machine that URL is not reachable from Gmail, so icons appear broken when a locally generated signature is pasted into a real mailbox. See `app/static/social/README.md` for where the icons come from.
- **Trying things without touching your data:** all workers on one database share a job queue. To experiment in fake mode while real data is in your development database, point a second copy of the app at its own database, port and media folder: set `DATABASE_URL`, `APP_BASE_URL`, `MEDIA_ROOT`, `GOOGLE_MODE=fake` and `DEV_LOGIN=true` for that run, and migrate that database first.
- **Image storage:** `STORAGE_BACKEND=local` (the default) writes to `var/media` and serves it at `/media`; `STORAGE_BACKEND=r2` uploads to Cloudflare R2 and needs the five `R2_*` settings. Employee photos are re-encoded to 160 px square JPEGs before they are stored.
- **Networks that inspect TLS:** on a network whose proxy re-signs HTTPS traffic with its own certificate, uploads to R2 fail with `CERTIFICATE_VERIFY_FAILED`. Do not disable verification. Use local storage on that network, or test R2 from another one.
- **Upgrading Procrastinate:** `migrate` installs its schema only once. When bumping the Procrastinate version, apply the SQL migration scripts listed in its release notes.
- **Production settings:** with `ENV=production` the app refuses to start if `GOOGLE_MODE=fake`, `DEV_LOGIN=true`, `STORAGE_BACKEND=local`, `BILLING_MODE=fake` or `SECRET_KEY` is unset.

## Docker image

One image serves both processes.

```sh
docker build -t footerpilot .
docker run -e DATABASE_URL=... -p 8000:8000 footerpilot                      # web
docker run -e DATABASE_URL=... footerpilot python -m app.cli worker          # worker
docker run -e DATABASE_URL=... footerpilot python -m app.cli migrate         # migrations
```

## Deploying to Render

`render.yaml` describes the whole deployment: a web service and a worker built from the same Dockerfile, and a Postgres database. It has not been applied on Render yet, so treat the first deploy as the test of it. It was written against Render's Blueprint documentation as of 2026-11-26.

Before you start you need: the production domain name, a Cloudflare R2 bucket with a public address, the Google OAuth client and service account, and Razorpay keys (test keys are fine for a first deploy).

1. In the Render dashboard choose **New > Blueprint** and pick this repository. Render reads `render.yaml` and asks for the values marked `sync: false`.
2. Fill them in. They are the same settings as in `.env.example`; `APP_BASE_URL` is the public address, for example `https://app.example.com`, with no trailing slash. `SENTRY_DSN` is asked for twice (web and worker). Leave optional ones empty.
3. Add your domain to the web service in Render, and point DNS at it.
4. In Google Cloud, add `{APP_BASE_URL}/auth/google/callback` to the OAuth client's authorised redirect URIs.
5. In Razorpay, add a webhook at `{APP_BASE_URL}/webhooks/razorpay` for the `subscription.*` events, with the same secret as `RAZORPAY_WEBHOOK_SECRET`.

What the Blueprint sets up:

- **Migrations** run before each deploy goes live (`preDeployCommand: python -m app.cli migrate`). A failed migration stops the deploy.
- **The worker** gets its settings from the web service, so each value is entered once.
- **The database** accepts connections only from the two services.
- **Region** is `singapore` for all three; they must share a region to use the private network. Change it in `render.yaml` before the first deploy, because Render does not allow changing it later.
- **Database connections.** Each web process can open two connections more than its ordinary pool (they are set aside for one short write during checkout). Count them when comparing with the database plan's connection limit.
- **Instance sizes** are the smallest paid ones (`0.5c-512mb` for the two services, `0.1c-256mb` for the database). Do not use `free` for any of them: workers and the pre-deploy command are not available on it, and a free database is deleted after 30 days and has no backups.

Check these on the first deploy, because they could not be tested from a development machine:

| Check | How |
|---|---|
| Migrations ran with the right settings | The deploy log shows the Alembic lines and "job queue schema" |
| The web service is healthy | `{APP_BASE_URL}/healthz` returns `{"status": "ok"}` |
| The worker is running | `{APP_BASE_URL}/healthz/worker` returns `{"status": "ok", ...}` within ten minutes of the deploy, and an uptime monitor is watching it |
| Backups | A restore of the database from Render's point-in-time recovery has been tried once |
| HTTPS headers | The response for `/` includes `Strict-Transport-Security` |
| The app sees each visitor's own address | Open `/auth/google/login` more than 20 times in a minute from one device: that device gets "Too many requests" and another device does not. If everyone is limited together, the app is seeing the proxy's address and the forwarded-header setting in `app/cli.py` needs adjusting |
| Images | Upload a logo: it loads from the R2 address in a received email |
| The webhook | After a test payment, Razorpay's webhook page shows a 200 response |

A deploy that changes the database starts the new worker while the migration may still be running. If the worker logs database errors right after such a deploy, restart it.

### Upgrading a running instance

Deploy when no run is in progress (the dashboard shows one). Runs keep a list of their mailboxes since 2026-11-27, and a mailbox job does nothing for a run that has no list. A job queued by an older version therefore runs without error and without writing; its run is closed as "stopped" after 30 minutes. For a run that was applying the signature, the hourly check then brings every mailbox up to date. A "Remove from everyone" that was under way is not carried on with: start it again from Settings.

Revision `0013` (run lists) was changed once after it was first written. Revision `0014` brings a database that ran the first form to the same shape as any other, so `migrate` is all that is needed; this was checked on a copy built that way. Revision `0015` (checkout attempts record whether Razorpay was asked, and outlive a deleted account) was checked on a copy at `0014` that already held attempts. The newest revision is `0016`: click counting is off for organisations created from then on; existing ones keep their setting.

### Going live with payments

Switch Razorpay from test to live only when everything above works: create the monthly plan again in live mode, then replace `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_PLAN_ID` and the webhook (with its secret) by their live versions. Test-mode subscriptions do not carry over. To sell outside India, ask Razorpay to enable international cards on the account.

## Launch checklist

Run this on the production deployment with the real test domain. The target is under 15 minutes from step 1 to step 6.

| # | Step | Expected |
|---|---|---|
| 1 | Open the site and choose "Sign in" | Google sign-in with a Workspace super admin lands on the setup wizard |
| 2 | Add the client ID and scopes in the Admin console, then "Verify connection" | "Connected", then "N employees found" |
| 3 | Open Employees | The directory, with photos |
| 4 | Choose a layout, set colours, upload a logo | The preview follows each change |
| 5 | "Apply to me only" | Your own Gmail shows the signature, with logo and icons |
| 6 | "Apply to everyone" | The progress page finishes; every included mailbox has the signature |
| 7 | Add a banner and activate it | It appears in every signature and in a received email |
| 8 | Click the banner in a received email, from another device | The destination opens; the click shows on Analytics |
| 9 | Billing: buy seats with a test card | The plan becomes Paid; the "Powered by" link disappears from signatures; Razorpay shows the webhook delivered |
| 10 | Add a user in the Google Admin console, then "Sync now" | The new person gets the signature with no further action |
| 11 | Billing: cancel the paid plan | Cancelled at Razorpay at once; the page says the plan lasts until the paid month ends |
| 12 | Settings: Disconnect, then reconnect through the wizard | The dashboard explains the disconnected state; reconnecting restores it |
| 13 | Settings: Remove the signature from everyone | The progress page finishes; a new email in Gmail has no signature; nothing puts it back after the next hourly sync |
| 14 | Settings: Delete account | "Your account has been deleted"; signing in again starts from the wizard; the R2 folder is gone |

Further checks on staging, from the launch-readiness review (`plan.md`, section 19). Use Razorpay test keys and a disposable Workspace:

- [ ] Stop the worker half-way through "Apply to everyone", start it again: within the hour every mailbox has the signature, and the counts are right
- [ ] Sign in with the owner's address under a recreated Google account: it lands in the wizard and owns nothing until it passes the check
- [ ] Take over as a second super admin; the first owner is shut out
- [ ] Rename a user and reassign an old address in Google Admin, then exclude and remove without syncing first: no unrelated mailbox is touched
- [ ] Edit a signature in Gmail, then run "Remove from everyone": that mailbox is listed as left alone, and "Remove from this one as well" empties it and no other mailbox
- [ ] Edit a signature in Gmail, then exclude that person: the row says "Left as it is", and "Remove anyway" empties it
- [ ] Click Disconnect, then "Apply to me only" in a tab that was already open: nothing is written
- [ ] Make one mailbox fail a removal (suspend the user in Google Admin mid-run, or revoke and restore delegation), then "Try again" on that run's page: only that mailbox is handled
- [ ] With Razorpay test keys, create a subscription and look at it in Razorpay's dashboard: its notes carry `attempt`. This is what a lost answer is found by (`find_subscription` lists the subscriptions created around that time and reads their notes; the listing itself was checked read-only against Razorpay in test mode, but no subscription carrying `attempt` existed there yet to be found)
- [ ] With Razorpay test keys, the recovery of a lost answer. Start a checkout and close the payment window. In the database, forget the answer: delete that subscription's row, and on its `checkout_attempts` row empty `resolved_at` and `razorpay_subscription_id`. Within ten minutes the subscription shows as cancelled in Razorpay's dashboard and has its row again, and the attempt is closed
- [ ] Kill the worker during "Apply to everyone" and start it again: within ten minutes the run finishes, and its totals add up to the number of mailboxes
- [ ] Razorpay: with a halted test subscription, buy the plan again: the halted one shows as cancelled in Razorpay before the payment window opens
- [ ] Before the first paying customer: one change of seats with Razorpay test keys. At "Continue to payment" the old subscription shows as cancelled in Razorpay's dashboard before the payment window opens; after paying, only the new one is listed as live. Then one change that is started and not paid: the Billing page says the plan ends with the paid month, and buying again works
- [ ] Razorpay: let a test subscription halt (failed payments), then use "Close it" on the Billing page; start a payment, close the window, then "Cancel this payment"
- [ ] Click Disconnect during "Apply to everyone": the dashboard says everything has stopped, and no mailbox changes afterwards
- [ ] Razorpay: a webhook is answered within a second; a first payment whose webhook is switched off is found by the daily check; a renewal that fails; cancelling; the return to free
- [ ] Switch click counting off, then open a counted link from an email sent earlier: it opens and no click is recorded
- [ ] Look at the web service's log: no query strings
- [ ] Delete the test account: the R2 folder is gone, and Razorpay shows no live subscription

Before inviting customers:

- [x] `/privacy` and `/terms` filled in and accepted by the owner as final (2026-11-29, without a lawyer's review; `todo.md` lists what one should still see). `/contact` exists. A test fails if a part in [square brackets] is left on any of them
- [ ] `/security` read through once more against what is deployed (hosting provider, image storage)
- [ ] Decide whether step 1 of the setup wizard ("cannot read, send or delete anyone's email") should use the security page's wording ("no access to messages")
- [ ] `SUPPORT_EMAIL`, `PRICE_DISPLAY` and `FREE_PLAN_MAX_EMPLOYEES` set; `HOSTING_REGION` says where the database is (the privacy policy shows it)
- [ ] Google OAuth consent screen published (not in Testing)
- [ ] Razorpay in live mode, with the webhook registered
- [ ] `SENTRY_DSN` set, and a test error seen in Sentry
- [ ] The checks still open from earlier phases done: Outlook and Apple Mail rendering, the banner image in received mail, clicks from other devices, a renewal on its real date

## Layout

```
app/
  main.py        app factory
  cli.py         web / worker / migrate / ping commands
  config.py      settings from environment variables
  db.py          engine, session dependency, and a second connection for one short write
  models/        SQLAlchemy models
  observability.py  error reporting (Sentry), off unless SENTRY_DSN is set
  web/           routers, access rules, CSRF, security headers, rate limits, request
                 log, error pages, template setup
  services/      business logic (sign-in, connecting a domain, directory sync, images,
                 applying signatures, banners, click counting, analytics,
                 plan rules, billing, removing the signature from everyone,
                 disconnecting and deleting an account)
  google/        gateways to Google: interfaces, real and fake implementations
  billing/       gateway to the payment provider: interface, Razorpay and a fake
  storage/       public image storage: local disk or Cloudflare R2
  signatures/    design schema, renderer and email-safe templates
  tasks/         background jobs (Procrastinate)
  templates/     Jinja pages
  static/        CSS, vendored JS
alembic/         database migrations
render.yaml      deployment to Render (web, worker, database)
scripts/         build helpers
tests/
```
