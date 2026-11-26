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

With click counting on (Settings, on by default), the banner, website and social links in a signature point at `{TRACKING_BASE_URL}/c/<token>?e=<employee id>`. That address records the click and redirects to the real destination. Email and phone links are never changed. The Analytics page shows clicks per day and per link for the last 7, 30 or 90 days.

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

**Paid plan.** The admin buys a number of **seats**; one seat covers one employee, and the link is removed. It is a monthly Razorpay subscription for that many seats. Buying, changing and cancelling are on the Billing page; `/pricing` describes the plans (`PRICE_DISPLAY` is the text shown there, and the Billing page shows the per-seat price read from the Razorpay plan).

On either plan, anyone included beyond what the plan covers is "over the plan limit": they are not written to, and the dashboard, the employees page and the designer say so. Who is covered follows a fixed order: people who already have the company signature, then whoever FooterPilot saw first, then by address. Excluding someone gives their place to the next person.

### Changing the number of seats

Razorpay does not let the amount of a running subscription be changed for most payment methods (see below), so a change of seats is a new subscription that takes over at the next renewal:

1. The admin enters the new number and sees the price before anything is created.
2. They approve a new subscription in the payment window. Its billing starts when the month already paid for ends. As soon as it is approved, FooterPilot cancels the old subscription at Razorpay, so it can never be charged again, and keeps the seats already paid for on its own side until that month ends. Razorpay therefore never holds more than one subscription that could be charged.
3. **More seats:** the extra seats are charged at approval for a full month each, whatever day of the cycle it is, and are covered as soon as that payment goes through. Adding 100 seats on the 2nd costs 100 seats today; they are never free.
4. **Fewer seats:** nothing extra is charged. The seats already paid for stay until the renewal, then the lower number applies.

Cancelling the paid plan works the same way: every subscription is cancelled at Razorpay at once (including a change of seats that was waiting for the renewal), and the plan and its seats stay in place until the end of the month paid for.

FooterPilot never uses Razorpay's "cancel at the end of the cycle". Razorpay accepts that request but shows no sign of it afterwards, in its API or its dashboard (the subscription still lists a next charge), so it could not be verified. Time that was paid for is recorded in `subscriptions.paid_through` instead, and the daily check ends the paid plan once it has passed.

### How the plan changes

- The plan and the seats change only when Razorpay reports a subscription's state: in a signed webhook (`POST /webhooks/razorpay`), or in answer to a question this server asks Razorpay. The checkout's success message is verified and then followed by such a question; it never sets anything by itself. Prices are worked out on the server from Razorpay's plan, never taken from the browser.
- After a payment the Billing page keeps asking Razorpay for up to ten minutes, so a late webhook (or none, on a development machine) does not leave it waiting.
- Every change of plan or seats rewrites the signatures of the employees now covered. After a downgrade, people over the limit keep the signature they had; it is no longer updated.
- A failed renewal keeps the paid plan while Razorpay retries, and returns the organisation to free when the retries run out.
- Once a day (02:00 UTC) the worker confirms each live subscription with Razorpay, which repairs a missed webhook, and returns an organisation to the free plan when the time it paid for has run out.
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
| After a seat change the old subscription shows as Cancelled in Razorpay | Yes (2026-11-26) |
| A charge on the new subscription, started with "Charge this now" in Razorpay's dashboard | Works (2026-11-26): ₹495 for 5 seats was charged, the subscription became active and the Billing page was correct. The payment showed as waiting for a while before it completed |
| Choosing fewer seats | The Billing page says the change starts at the renewal with nothing to pay today (2026-11-26). The small refunded amount in Razorpay's window was not recorded |
| Cancelling: the subscription is Cancelled in Razorpay at once, and the Billing page says the paid plan lasts until the paid month ends | Yes (2026-11-26) |
| Buying again after cancelling | Works (2026-11-26) |
| The payment window lets the admin enter another email and a phone number | Yes (2026-11-26) |
| The webhook reaches the app | not yet run (needs a public address) |
| A renewal on its real date, successful and failed | not yet run |
| The return to free when a cancelled plan's paid month runs out | not yet run (automated tests only) |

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

## Layout

```
app/
  main.py        app factory
  cli.py         web / worker / migrate / ping commands
  config.py      settings from environment variables
  db.py          engine and session dependency
  models/        SQLAlchemy models
  web/           routers, access rules, CSRF, rate limit, error pages, template setup
  services/      business logic (sign-in, connecting a domain, directory sync, images,
                 applying signatures, banners, click counting, analytics,
                 plan rules, billing)
  google/        gateways to Google: interfaces, real and fake implementations
  billing/       gateway to the payment provider: interface, Razorpay and a fake
  storage/       public image storage: local disk or Cloudflare R2
  signatures/    design schema, renderer and email-safe templates
  tasks/         background jobs (Procrastinate)
  templates/     Jinja pages
  static/        CSS, vendored JS
alembic/         database migrations
scripts/         build helpers
tests/
```
