# FooterPilot V1 — Implementation Plan

This is the build plan for V1 of FooterPilot (product description: `idea.md`). It is written for a coding assistant to implement phase by phase. V2 ideas live in `later.md` and must not be built now.

**Where things stand (2026-11-28):** phases 0 to 8 are built, and a launch-readiness review with eight follow-up rounds has been worked through (section 19, which starts with a summary of the result). The last review lists no open code findings. Since then the checks that need a real Google Workspace domain and Razorpay test mode have been run on a developer machine, and a few things were changed on the way: confirmations in the app's own dialog, added seats charged by the day, no switch for seat changes, and Razorpay's rate limit treated as "try again later" (section 20). The database is at revision `0016`, the suite has 1,085 tests, and CI on GitHub passes. V1 is not deployed. What remains needs the owner's accounts or a decision and is listed, in order, in `todo.md`: applying `render.yaml` on Render, the first-deploy checks, Razorpay's webhook and a renewal on the public address, the launch checklist, legal review of the privacy policy and terms, a Google Cloud project for production, and Razorpay live mode. Google's verification and security assessment for the restricted Gmail scope are deferred by the owner's decision (section 20).

## 1. How to use this plan

- Build the phases in order. Each phase ends in a working, demoable state with a "Done when" checklist. Do not start a phase until the previous one passes its checklist.
- Stay inside the scope of the current phase. If something seems missing, check section 3 (scope cuts) and `later.md` before adding it.
- Sections 4 to 7 (stack, architecture, data model, conventions) apply to every phase.
- Library APIs named here (Procrastinate, Razorpay, Google) are described from memory. Check the current official docs before coding against them, and follow the docs where they differ from this plan.
- Section 17 lists things only the human owner can do (accounts, keys, a test Workspace domain). Everything must run locally without them using fake mode (section 5.3).

## 2. What V1 is

A web app where a Google Workspace admin signs in, authorises FooterPilot once for the whole domain, designs one company signature from a template, and pushes it to every employee's Gmail. Employee details come from the Google directory and stay in sync automatically. A clickable promotional banner can be added, and clicks are counted. Small teams use it free with a "Powered by FooterPilot" link; larger teams pay per seat per month. A public, no-sign-up signature generator brings in search traffic.

## 3. Scope cuts versus idea.md

These are deliberate. Do not build the fuller version.

| idea.md says | V1 builds |
|---|---|
| Drag-and-drop editor | 4 templates plus a form-based side panel with live preview |
| Signatures for the company | Exactly one signature per organisation, applied to all included employees |
| Admin access | One admin per organisation (the person who connects the domain) |
| Instant automatic updates | Hourly directory polling plus a manual "Sync now" button |
| All email addresses | Each employee's primary Gmail address only (no aliases) |
| Guided setup with video | Wizard with copy buttons and screenshot/video placeholders |
| Live setup help | A "Book a setup call" link from config |
| Click tracking | Aggregate counts per link, with a basic bot filter |
| Paid plan per user | Seats the admin buys. A change of seats is a new subscription billed from the next renewal, with extra seats charged at once for the days left until that renewal; the running subscription is cancelled first. Every paying customer can change seats (Phase 7, section 19) |
| International payments | Razorpay, priced in INR. International cards need enabling on the Razorpay account |

FooterPilot sends no email of its own in V1 (no notifications, no receipts beyond what Razorpay sends).

## 4. Tech stack (decided)

| Concern | Choice |
|---|---|
| Language | Python 3.12+ |
| Packaging | uv, `pyproject.toml` |
| Web framework | FastAPI, served by uvicorn |
| UI | Jinja2 server-rendered pages, HTMX, Alpine.js, Tailwind CSS (standalone CLI, no Node) |
| Database | PostgreSQL 16+ |
| ORM and migrations | SQLAlchemy 2.x (async) with Alembic |
| DB driver | psycopg 3 for both SQLAlchemy (`postgresql+psycopg://`) and Procrastinate |
| Background jobs | Procrastinate (Postgres-backed queue, periodic tasks) |
| Settings | pydantic-settings, environment variables, `.env` in dev |
| Admin sign-in | Google OpenID Connect via Authlib |
| Google APIs | `google-auth` and `google-api-python-client`, service account with domain-wide delegation |
| Image storage | Cloudflare R2 through boto3 (S3 API), public custom domain |
| Image processing | Pillow |
| Payments | Razorpay Subscriptions (`razorpay` Python SDK, Checkout.js) |
| Hosting | One Docker image on Render: web service, worker service, managed Postgres |
| Quality | ruff (lint and format), pytest, pytest-asyncio, httpx2 test client |
| Errors | Sentry SDK, enabled only when `SENTRY_DSN` is set |

HTMX and Alpine.js are vendored into `app/static/vendor/`, not loaded from a CDN.

## 5. Architecture

### 5.1 Processes

- **web**: FastAPI app. Serves pages, HTMX fragments, the click redirect and the Razorpay webhook.
- **worker**: Procrastinate worker. Runs directory sync, signature deployment, the application of webhook events and periodic tasks (the schedule is in `README.md`, "Background worker").
- **Postgres**: application data and the job queue.

Both processes are the same Docker image with different start commands.

### 5.2 Google integration model

V1 uses a **service account with domain-wide delegation (DWD)**, not a Marketplace app and not per-user OAuth tokens.

- FooterPilot owns one Google Cloud project with one service account. Its key is an environment secret. No customer tokens are stored.
- The customer's super admin opens the Admin console (Security > Access and data control > API controls > Domain-wide delegation, `https://admin.google.com/ac/owl/domainwidedelegation`), adds FooterPilot's service-account **Client ID** and these two scopes:
  - `https://www.googleapis.com/auth/admin.directory.user.readonly` (read employee names, titles, phones, photos)
  - `https://www.googleapis.com/auth/gmail.settings.basic` (write the signature setting)
- To read the directory, the service account impersonates the admin (`subject = admin email`). To write a signature, it impersonates that employee (`subject = employee email`) and calls `users.settings.sendAs.patch` with `userId="me"`, `sendAsEmail=<primary email>` and body `{"signature": html}`.
- Neither scope can read, send or delete mail. This is the basis of the "we never read your emails" claim; keep it true.

Admin sign-in is a separate, ordinary "Sign in with Google" flow requesting only `openid email profile`.

### 5.3 Gateways and fake mode

All Google calls go through two interfaces in `app/google/`:

- `DirectoryGateway`: `verify_admin(admin_email)`, `list_users(admin_email)`, `find_user_id(admin_email, email)` (who holds an address now), `get_photo(admin_email, user_id)`
- `GmailGateway`: `verify_access(email)`, `set_signature(email, html)`, `get_signature(email)` (read back after every write, and before a signature is removed)

Each has a real implementation and a fake one, selected by `GOOGLE_MODE=real|fake`. The fake directory serves about 12 employees from a JSON fixture (including one suspended user, one with no title or phone, one with a very long name). The fake Gmail records writes in memory or a dev table and can be told to fail for chosen addresses. With `ENV=dev` and `DEV_LOGIN=true`, a `/dev/login` route signs in a fake admin without Google. Both must be impossible to enable when `ENV=production` (fail at startup).

The Google client libraries are synchronous. Call them through `asyncio.to_thread` inside the real gateways.

Storage follows the same pattern: `Storage` interface with `r2` and `local` backends (`local` writes to `./var/media` and serves it at `/media`). So does the payment provider: `BillingGateway` in `app/billing/` (`plan_price`, `create_subscription`, `find_subscription`, `fetch_subscription`, `cancel_subscription`, and the two signature checks), with Razorpay and a fake, selected by `BILLING_MODE`.

### 5.4 Signature rendering

- A design is a validated Pydantic model (`SignatureDesign`, section 6.2) stored as JSONB.
- `render_signature(design, employee, org_ctx) -> str` in `app/signatures/render.py` is a **pure function**: no database, no network, no clock. `org_ctx` carries everything else it needs: plan (for the Powered-by link), the active banner, the link map (target URL to tracking URL) and asset URLs.
- Templates are Jinja2 files in `app/signatures/templates/` rendered in a separate sandboxed environment with autoescape on.
- Output rules, because Gmail sanitises signature HTML:
  - Table-based layout with inline styles only. No `<style>`, classes, flexbox, grid, scripts or web fonts.
  - Fonts from a fixed allowlist: Arial, Helvetica, Georgia, Verdana, Tahoma, Trebuchet MS, Times New Roman.
  - Every image has an absolute HTTPS URL, explicit `width`, and `alt`.
  - Empty fields remove their row entirely (no blank lines, no dangling separators).
  - Rendered output must be at most **10,000 characters** (Gmail's signature limit). Exceeding it is a validation error shown in the designer.
- The same renderer serves the public generator, the designer preview and deployment.

### 5.5 Draft and published designs

The signature row holds `draft_design` and `published_design`. The designer edits the draft. Only "Apply" copies draft to published. Automatic deployments always use the published design, so half-finished edits never reach mailboxes.

### 5.6 Deployment and idempotency

- For each employee, render the signature and take its SHA-256. If it equals `employees.applied_hash`, skip the Gmail call (unless the deployment is forced).
- A `deployments` row tracks each run with counters. The UI polls it for progress.
- One Procrastinate task per employee, so a failure for one mailbox never blocks the rest.
- Every run also has a list of its mailboxes (`deployment_items`). A job acts only on a row that is still pending, and closing the row and counting it happen together, so a mailbox is written and counted once per run even when its job is delivered twice. Writes to one mailbox take turns (a lock per mailbox). A write is not exactly-once: if a worker dies after Gmail accepted it and before the result was saved, the same content is written again.

### 5.7 Multi-tenancy

Every tenant table has `org_id`. Route handlers get the organisation from a `current_org` dependency derived from the session, never from a URL or form parameter. Every query filters by `org_id`. Add a test that proves one organisation cannot read or change another's rows.

### 5.8 Project layout

```
app/
  main.py            # app factory, middleware, router registration
  config.py          # Settings (pydantic-settings)
  db.py              # engine, session dependency, side_session (a second connection)
  observability.py   # error reporting (Sentry), off unless configured
  models/            # SQLAlchemy models
  web/               # routers: public, generator, auth, onboarding, dashboard, employees,
                     #          designer, deployments, banner, analytics, billing, settings,
                     #          tracking, health; plus access rules, CSRF, security headers
  services/          # accounts, connection, sync, employees, images, signatures, deploy,
                     # links, banners, analytics, plans, billing, offboarding
  google/            # gateway interfaces, real and fake implementations, fixtures
  storage/           # Storage interface, r2 and local backends
  billing/           # BillingGateway interface, Razorpay and fake implementations
  signatures/        # schema.py, render.py, templates/, social icons list
  tasks/             # Procrastinate app and task definitions
  templates/         # Jinja pages and HTMX partials
  static/            # css, vendor js, social icon PNGs
alembic/
tests/
Dockerfile
docker-compose.yml   # Postgres for local dev
render.yaml
```

Routers stay thin: parse input, call a service, render a template. Business logic lives in `services/`.

## 6. Data model

UUID primary keys unless stated. All timestamps are `timestamptz` in UTC. Every table that belongs to an organisation has an indexed `org_id` foreign key with `ON DELETE CASCADE`. The exceptions: `deployment_items` hangs off its deployment and its employee (both cascade); `checkout_attempts.org_id` is emptied instead (`ON DELETE SET NULL`), so that an attempt can outlive its account; and `billing_events`, `worker_heartbeat` and `pending_file_removals` belong to no organisation.

### 6.1 Tables

**organizations**: `id`, `domain` (unique), `name`, `google_customer_id`, `status` (`pending` | `connected` | `disconnected`), `owner_user_id` (nullable), `owner_google_sub` (the Google account that proved ownership), `plan` (`free` | `paid`), `paid_seats` (nullable; the seats the paid plan covers), `tracking_enabled` (default true), `daily_enforce` (default true), `connected_at`, `sync_requested_at`, `last_sync_at`, `last_sync_status`, `last_sync_error`, `created_at`.

**users** (admins who sign in): `id`, `org_id`, `email` (unique), `google_sub` (unique), `name`, `picture_url`, `created_at`, `last_login_at`.

**employees**: `id`, `org_id`, `google_user_id`, `email`, `first_name`, `last_name`, `full_name`, `job_title`, `department`, `phone_work`, `phone_mobile`, `has_mailbox`, `photo_url`, `photo_etag`, `status` (`active` | `suspended` | `removed`), `excluded` (bool, admin-controlled), `short_id` (8-char base62, unique, used in tracking URLs), `applied_hash`, `attempted_hash` (what the last attempt tried to write), `mailbox_hash` (what Gmail held after our last write), `applied_at`, `apply_status` (`never` | `applied` | `failed` | `skipped` | `over_limit`), `apply_error`, `synced_at`, `created_at` (decides who the plan covers first). Unique on (`org_id`, `google_user_id`).

**signatures**: `id`, `org_id` (unique in V1), `draft_design` (JSONB), `published_design` (JSONB, nullable), `published_at`, `removal_requested_at` (set while "remove from everyone" stands), `updated_at`.

**assets**: `id`, `org_id`, `kind` (`logo` | `banner`), `storage_key`, `url`, `width`, `height`, `content_type`, `bytes`, `created_at`.

**banners**: `id`, `org_id`, `asset_id`, `target_url`, `alt_text`, `is_active`, `created_at`, `archived_at`. Partial unique index: one active banner per organisation.

**tracked_links**: `id`, `org_id`, `token` (10-char base62, unique), `kind` (`banner` | `social` | `website`), `ref` (banner id or social network key), `target_url`, `created_at`. Unique on (`org_id`, `kind`, `ref`, `target_url`).

**click_events**: `id` (bigserial), `org_id`, `link_id`, `employee_id` (nullable), `clicked_at`, `is_bot`. Indexes on (`org_id`, `clicked_at`) and (`link_id`, `clicked_at`). No IP address or full user agent is stored.

**deployments**: `id`, `org_id`, `trigger` (`manual` | `test` | `sync` | `enforce` | `plan_change` | `remove`), `status` (`queued` | `running` | `completed` | `completed_with_errors` | `failed`), `total`, `succeeded`, `failed`, `skipped`, `created_by` (nullable user id), `created_at`, `finished_at`.

**subscriptions**: `id`, `org_id` (indexed, not unique: every purchase and every change of seats adds a row, and rows are never deleted), `razorpay_subscription_id` (unique), `razorpay_plan_id`, `status`, `quantity`, `covered_quantity`, `starts_at`, `upfront_amount`, `currency`, `current_start`, `current_end`, `paid_through`, `last_event_at`, `created_at`, `updated_at`.

**checkout_attempts**: `id` (sent to Razorpay as the subscription's `notes.attempt`), `org_id`, `seats`, `starts_at`, `upfront_amount`, `currency`, `created_at` (the app's clock), `sent_at`, `expire_by`, `stopped_at`, `resolved_at`, `razorpay_subscription_id`. A subscription about to be created, written down before Razorpay is asked. `sent_at` is saved, on a connection of its own, straight before Razorpay is asked, with `expire_by`, the last moment the subscription can be approved. Open (`resolved_at` empty) and not sent: nothing exists at Razorpay. Open and sent: its outcome is not on record, and it stays open until the subscription is found or `expire_by` is ten minutes past. `org_id` is emptied, not cascaded, when the organisation is deleted: an attempt that was sent and has no subscription on record outlives its account. Without an account it is closed when its subscription could no longer be approved, kept three more days for a late event (which reopens it), and then deleted; closing and deleting are single statements that apply only while it has no subscription id. An open attempt that carries `razorpay_subscription_id` means: this subscription is known and not yet confirmed as closed. It is then cancelled by that id, and closed (or, without an account, deleted) only on Razorpay's confirmation.

**billing_events**: `id`, `razorpay_event_id` (unique), `event_type`, `payload` (JSONB), `received_at`, `processed_at`.

**deployment_items**: `id`, `deployment_id`, `employee_id`, `outcome` (`pending` | `applied` | `skipped` | `removed` | `nothing_there` | `left_alone` | `failed` | `superseded`), `forced` (bool), `created_at` (the app's clock), `expected_applied_at`, `finished_at`; unique on (`deployment_id`, `employee_id`). One row per mailbox per run: the run's list, and what became of each mailbox in that run. A job acts only on a pending row, which is what makes a mailbox count once per run. For a removal the list is also what the admin confirmed, and `forced` marks an override confirmed for that mailbox. Rows of runs that apply are deleted after a week; removal rows are kept. A removal row also has `expected_applied_at`: the mailbox's `applied_at` when the row was made, which stands for the signature the row is about.

**worker_heartbeat**: `id` (always 1), `beat_at`. One row, updated by the worker every five minutes.

**pending_file_removals**: `id`, `prefix` (unique), `requested_at`, `last_swept_at`, `failures`, `last_error`. The stored files of deleted accounts, waiting to be removed.

### 6.2 SignatureDesign schema (version 1)

```
schema_version: 1
template: "classic" | "side-logo" | "photo" | "minimal"
brand:
  primary_color: "#RRGGBB"      # names, links, divider
  text_color: "#RRGGBB"
  font_family: one of the allowlist
  font_size: "small" | "medium" | "large"
logo:
  asset_id: uuid | null
  width_px: 60..200
  link_url: url | null
fields:                          # per-employee data toggles
  show_photo, show_job_title, show_department,
  show_phone_work, show_phone_mobile, show_email: bool
company:
  name, tagline, address, phone: str (length-limited)
  website_url: url | null
socials: list of { network, url }, max 6
  network: linkedin | x | facebook | instagram | youtube | github
```

Validation: colours by regex, URLs must be `http` or `https`, all strings length-limited. Unknown keys are rejected. The banner is not part of the design; it comes from the `banners` table.

Templates:
- `classic`: name, title, contact lines stacked, logo underneath.
- `side-logo`: logo on the left, vertical divider, details on the right.
- `photo`: employee photo on the left, details on the right, logo small.
- `minimal`: text only, two or three compact lines.

All four render the socials row, the banner (if active) and the Powered-by line (free plan) in the same order below the main block.

## 7. Conventions

- Type hints everywhere. Async route handlers and services. Sync third-party SDKs (Google, Razorpay, boto3) run via `asyncio.to_thread`.
- All configuration comes from `Settings`. No secrets or URLs hard-coded.
- CSRF: every state-changing request carries a session-bound token. Put it in a meta tag and send it on HTMX requests with `hx-headers`. The Razorpay webhook is exempt and is authenticated by its signature instead.
- Sessions: signed cookie (`SessionMiddleware`), `https_only` in production, `SameSite=Lax`, holding only the user id.
- Escape all user input. Never mark user-provided strings safe in any template.
- Image uploads: PNG, JPEG or GIF only, max 2 MB. Open with Pillow, reject on failure, re-encode (drops metadata), cap dimensions. Reject SVG.
- Tests accompany each phase. No test may call a real external service.
- Log with structured key-value context (`org_id`, `deployment_id`, `employee_id`). Never log signature HTML, tokens or keys.

Established in Phase 0 (follow these in later phases):

- Start every process through `python -m app.cli` (`web`, `worker`, `migrate`, `ping`). It picks an event loop psycopg supports on Windows; plain `uvicorn` does not.
- Database sessions do not commit automatically. The service that writes calls `await session.commit()`, so data is durable before a redirect reaches the browser.
- CSRF is an app-wide dependency (`app/web/csrf.py`). New routes are protected by default; exempt a path only by adding it to `CSRF_EXEMPT_PATHS`.
- `csrf_token()` is a template function. Call it only on pages that submit forms, so public pages set no cookie and stay cacheable.
- Alembic runs synchronously (same psycopg driver, no event loop). Import new model modules in `app/models/__init__.py`. Register new task modules in `import_paths` in `app/tasks/__init__.py`.
- Tests use the `footerpilot_test` database and the `job_queue` fixture (in-memory Procrastinate). Use `127.0.0.1`, not `localhost`, in database URLs.

Established in Phase 1:

- Renderer contract: `render_signature(design, employee, org_ctx)` in `app/signatures/render.py`, with `EmployeeData`, `OrgContext` and `BannerData` defined there. `OrgContext` carries `social_icon_base_url`, `logo_url`, `banner` and `powered_by_url`; the caller resolves assets to URLs. Banner and Powered-by rendering already work. Phase 6 added `OrgContext.link_map` and the link rewriting that uses it.
- Decisions about what to show live in `_build_view` in Python. The Jinja templates in `app/signatures/templates/` only lay values out; read the rules at the top of `_macros.html.j2` before editing them.
- Golden files in `tests/signatures/golden/` pin each template's exact HTML. After an intentional template change run `UPDATE_GOLDEN=1 uv run pytest tests/signatures/test_render.py` and review the diff.
- Reuse the validated types in `app/signatures/schema.py` (`Text40` to `Text160`, `Color`, `HttpUrl`, `OptionalHttpUrl`, `EmailText`) for any form that feeds a signature.
- `preview_document()` wraps a signature for an `<iframe srcdoc>` preview. Elements that HTMX swaps in and JavaScript then styles must not have an `id`: HTMX copies `style` between same-id elements and wipes the script's changes. Use `data-` attributes (see `_generator_preview.html`).
- `/generator/preview` is CSRF-exempt because it is stateless and public. Authenticated routes must never be exempted.

Established in Phase 2:

- Access rules live in `app/web/deps.py`: `require_user`, `require_member` (owner, or anyone from the domain while it has no owner) and `current_org` (connected organisations only). Every `/app` route uses one of them, and the organisation always comes from the session, never from the request.
- Signed-in pages extend `app/templates/app/_layout.html`, which sends the CSRF token with every HTMX request. Pass `user` and `organization` to the template.
- Business logic goes in `app/services/` and returns results as enums or data; user-facing wording stays in the web layer (see `FAILURE_MESSAGES` in `app/web/onboarding.py`).
- Google access goes through `app.state.google` (`get_google` dependency). Add new calls to the interfaces in `app/google/base.py`, then to both `real.py` and `fake.py`. Real calls raise only the gateway's own errors, via `translate_error`.
- The fake gateways decide their behaviour from the email address (table in `README.md`). `/dev/login` exists only when `DEV_LOGIN=true`.
- Test helpers: the `db` fixture (schema built from the Alembic migrations, emptied after each test), `make_user`, and `sign_in(client, user)` from `tests/helpers.py`, which returns headers that pass CSRF. `test_models_match_the_migrated_schema` fails if a model changes without a migration.
- Autogenerated migrations need a manual check: Alembic placed a foreign key before its target table existed (see the `0002` migration).
- Open the app at `APP_BASE_URL` exactly (`127.0.0.1`, not `localhost`), or Google sign-in fails with a state mismatch.

Established in Phase 3:

- Background work: put the logic in `app/services/` taking `db`, `google` and `storage` as arguments, wrap it in a task in `app/tasks/`, and read those three from `get_context()` there. The web layer queues work through a function in the task module (see `request_sync`), never by calling the service directly.
- Give queued jobs `lock=f"org:{id}"` so one organisation's jobs run one at a time, and a `queueing_lock` so repeated requests do not pile up.
- `sync_org` returns `SyncResult.changed_ids`: the employees whose signature-relevant data changed. Phase 5 deploys to exactly those.
- Long-running state shown in the UI uses the pattern in `_sync_status.html`: a fragment that polls itself while work is in progress, stops when it finishes, and fires an `HX-Trigger` event that other parts of the page listen for. `sync_requested_at` makes a job that never ran show as "did not finish" instead of spinning forever.
- Employees are never deleted, only marked `removed`. Queries that list people must filter on `org_id` and usually on status (see `app/services/employees.py`).
- Images always go through `app/services/images.py` (decode, re-encode, strip metadata) and are stored under a key containing a content hash, so a public URL never changes what it shows.
- Tests: `make_owner` gives a connected organisation, `run_jobs` executes queued jobs in-process, and `tests/fakes.py` has a scriptable directory and in-memory storage. The fake Google directory (`app/google/fixtures/directory.json`) is the signed-in admin plus eleven people covering the awkward cases.
- Tables that can hold long values use `table-fixed` with column widths and `truncate`, so one long name cannot push columns out of view.
- Additions to the data model in section 6.1: `employees.has_mailbox` and `organizations.sync_requested_at`.

Established in Phase 4:

- Rendering a signature for a person always goes through `build_org_context` and `employee_data` in `app/services/signatures.py`. Deployment (Phase 5) must use the same two functions, so the preview and the mailbox cannot drift apart.
- Publishing means copying `draft_design` to `published_design` and setting `published_at`. Phase 5 does this when the admin applies the signature; `has_unpublished_changes` and "Discard changes" already work against it.
- The designer form (`app/templates/app/designer.html`) is the pattern for autosaving forms: one `<form>` wraps every control, saves on `input` with a 300 ms delay, and the response swaps the preview plus out-of-band error slots (`_designer_errors.html`) and status (`_designer_status.html`). On a validation error the response sets `HX-Reswap: none`, so nothing is saved and the last good preview stays.
- The draft changes only through `POST /app/designer/draft`. An upload just stores the file and fires `designer-changed`; the form then saves itself with the new asset id. Asset ids from the form are always checked against the organisation (`get_logo`).
- HTMX details that matter inside that form: exclude file inputs from the form trigger (`input[target.type!='file']`), give buttons with their own request `hx-sync="this:replace"` and `hx-params="none"`, and remember that `hx-delete` sends parameters in the URL.
- `app/static/js/preview.js` keeps any `<iframe data-signature-frame>` fitted to its content; load it on every page that previews a signature.
- Uploaded images go through `normalise_logo` (PNG, JPEG or GIF, at most 2 MB, re-encoded, at most 400 px). Banners in Phase 6 should follow the same shape with their own size limit.
- Storage keys are validated as text (`LocalStorage._path`), never by resolving paths on disk: resolving while other uploads create the same folders is unstable on Windows.
- When checking the app by hand or by script, never start a second worker against the development database: workers share one job queue, so a fake-mode worker could process a real organisation's jobs. Use a separate database (`DATABASE_URL`), port and `MEDIA_ROOT`.

Established in Phase 5:

- Deployment lives in `app/services/deploy.py` (logic) and `app/tasks/deploy.py` (jobs). Start one with `start_deployment(session, organization, trigger, ...)`; it creates the row and queues one `apply_signature` job per eligible employee, locked per mailbox so different mailboxes run in parallel.
- `_eligible()` in `services/deploy.py` is the single definition of who gets the signature (active, not excluded, and covered by the plan). Since Phase 7 the rule itself lives in `services/plans.py`.
- Results are recorded through `_record`, which updates the employee and the deployment counters in one transaction and closes the deployment when the last mailbox reports. A mailbox that already has the right signature counts as succeeded without a call to Google. Skips (no mailbox) are not errors: only failures make a run `completed_with_errors`.
- Gmail write errors are mapped in `translate_write_error`: `RetryableError` (retried by the queue, 5 tries, waits of 3, 9, 27, 81 s), `SkipError`, `PermanentError`, and `NotAuthorizedError`, which disconnects the organisation and stops the deployment.
- The designer's apply endpoints go through `_save_form` first, so what is applied is exactly what is on screen. "Apply to me only" runs in the request (no queue) and publishes nothing. "Apply to everyone" publishes, then starts a forced manual deployment, so it also overwrites signatures employees edited themselves.
- One manual deployment per organisation at a time is guaranteed by a partial unique index, not by application checks. Deployments still unfinished after 30 minutes are marked failed (`expire_stale_deployments`) so they cannot block new ones.
- The page of a run that applies lists the *current* failed and skipped employees (latest result per person), not a per-run history. Since the review every run has its own list (`deployment_items`, see "Established after the review"); the page of a removal is built from that list, the page of an apply run is not yet (`later.md`).
- Including and excluding go through `change_exclusion` in `app/tasks/deploy.py`. Excluding queues `clear_signature`, which empties the mailbox's signature only if FooterPilot wrote it (`applied_hash` is set); a mailbox excluded before anything was applied is never touched. Including starts a one-person deployment of the live design. `applied_hash` is therefore the record of "our signature is in this mailbox".
- `sync_org` takes an `after_changes` step that runs before the sync is marked finished, and the employees page's status fragment has an `applying` state. Together they keep the page refreshing until follow-up signature writes are done.
- Scheduled jobs are in `app/tasks/periodic.py`: hourly `sync_all`, daily `enforce_all` at 03:30 UTC. After every successful sync, `deploy_changes_after_sync` updates the people whose details changed, if a design is published.
- The dashboard uses `require_set_up_org` so a disconnected organisation sees an explanation and a Reconnect button; every other page still sends it to the wizard.
- `Settings.images_are_public` is false with local storage or a loopback address; the designer warns that images will not load in real email.
- Tests: use the `mail` fixture pattern (a `ScriptedGmail` from `tests/fakes.py`) for anything that deploys. The app's default fake Gmail deliberately has one mailbox that always fails and one that fails once, which suits manual checks but leaves an in-process test deployment unfinished.

Established in Phase 6:

- Tables `banners`, `tracked_links` and `click_events` are in `app/models/tracking.py`. A click row holds no IP address and no user agent, only the link, the time, the employee whose signature it was (if known) and `is_bot`.
- `app/services/links.py` is the link service. `ensure_links` creates rows (when a design is published, on "Apply to me only", when the banner changes and when click counting is switched on); `load_link_map` only reads them, so previewing a draft never writes. `OrgContext.link_map` maps `(kind, ref, target_url)` to the counting address; the renderer leaves any link that is not in the map untouched. A changed destination gets a new row and token, and old tokens keep redirecting, so links in emails already sent never break.
- `/c/{token}` (`app/web/tracking.py`) is the only public address that writes. It uses no session, sets no cookie, validates the token shape before touching the database, and takes the destination only from the stored row. `HEAD` redirects without recording. Recognised scanners and crawlers (`is_bot`) are stored but left out of every count.
- The banner is not part of the design. `build_org_context` loads the active banner, so every render path gets it. One active banner per organisation is guaranteed by a partial unique index. Activating or removing one starts a `manual` deployment (not forced: only mailboxes whose signature changes are written) and is refused while another manual deployment runs.
- Switching click counting on or off starts a `sync` deployment, which may run beside a manual one.
- `Settings.tracking_is_public` is false when `TRACKING_BASE_URL` is a loopback address. The designer, banner page and settings then warn that counted links only open on this computer.
- Charts are plain HTML and CSS (`app/templates/app/analytics.html`): one colour, bars at most 24 px wide with a 2 px gap, hairline grid, a hover and keyboard-focus tooltip per day, and a table of the same numbers. The numbers come from `app/services/analytics.py`; days are UTC days.
- `HttpUrl` in `app/signatures/schema.py` now reports an empty value as "Enter a web address", and every web address needs a host with a dot (a single word such as `https://hello` is refused).
- A banner needs a description (alt text) to be activated: an image that is blocked or fails to load, with no description, shows nothing at all.

Established in Phase 7:

- `app/services/plans.py` is the single source of truth for plan rules: which subscription states are paid (`PAID_STATUSES`), how many employees a plan covers (`seat_limit`: the free limit, or `organizations.paid_seats`), who is covered (`covered_ids`, with the limit read from the organisation's row inside the query) and `refresh_coverage`, which sets and clears the `over_limit` mark and returns the people who have just come within the limit. `_eligible` in `services/deploy.py` delegates to it.
- Cover follows a fixed order (has our signature, then `employees.created_at`, then address), so it does not move between runs. Nothing is blocked wholesale: every kind of deployment simply covers the people the plan covers.
- The paid plan is seat based. A subscription row is for a fixed quantity. Changing the seats creates a following subscription (`starts_at` = the running one's `current_end`, plus an upfront amount of a full cycle for any extra seats). Since the review the running one is cancelled at Razorpay *before* the new one is created (`start_checkout`, `_close_open`), with its `paid_through` set to the end of the cycle already paid for; when the new one is approved, `_retire_others` lifts the old row's `covered_quantity`, so seats paid for part-way through a cycle last until that cycle ends. Razorpay never holds more than one chargeable subscription per organisation. (As first built, the running one was cancelled only when the new one was approved; `_retire_others` still does that for a state an event could describe.)
- Subscriptions are only ever cancelled at Razorpay immediately, never with `cancel_at_cycle_end`: Razorpay accepts that flag but neither its API nor its dashboard shows it afterwards, so it cannot be verified. Time already paid for is kept in `subscriptions.paid_through`; a row counts towards the paid plan while it is live at Razorpay or its `paid_through` is in the future (`_counts`), and the daily check lets it run out.
- `organizations.plan` and `paid_seats` are only ever set in `billing_service._derive`, from the organisation's subscription rows, and those rows only change in `_apply`, from a state reported by Razorpay (webhook or API). After a change, `app/tasks/billing.py::apply_plan_change` refreshes coverage and starts a `plan_change` deployment.
- Prices come from `gateway.plan_price()` and are computed on the server (`billing_service.quote`). The browser only ever sends a number of seats.
- The payment provider sits behind `app/billing/base.py` (`BillingGateway`), with `real.py` (Razorpay SDK, run in a thread, errors mapped to `BillingRefused` and `BillingUnavailable`) and `fake.py`. `BILLING_MODE=fake` is the development default and is refused in production.
- The webhook (`/webhooks/razorpay`, CSRF-exempt, authenticated by signature over the raw body) checks and stores the event; the worker applies it, in one transaction (as first built, the webhook applied it itself). A repeat (same `x-razorpay-event-id`, or same body when the header is missing) is answered 200 and skipped. Events older than `subscriptions.last_event_at` are ignored, and an ended subscription is never revived. The stored payload keeps the subscription entity only.
- The daily `periodic.daily_billing` job (02:00 UTC) re-reads each live subscription from Razorpay, which repairs a missed webhook and repeats a retirement that failed, and ends the paid plan when `paid_through` has passed.
- Dates a customer compares with their bank or Razorpay go through the `local_date` filter: a `<time>` element that `static/js/localdates.js` rewrites in the viewer's time zone.
- A confirmation is `hx-confirm` on the button, never the browser's own box: `static/js/confirm.js` shows the text in the `<dialog>` of the signed-in layout. `data-confirm-title` is the heading, `data-confirm-action` the label of the button that goes ahead, `data-confirm-danger` makes it red, and `&#10;` in the text starts a new line. Confirmations with a list of consequences (apply to everyone, remove, disconnect, delete) are Alpine dialogs in their own page.
- A price for added seats comes from `Quote.due_today` only. Tests that assert such an amount set the day with the `on_day` fixture (it replaces `billing_service._now`).
- Razorpay's errors become `BillingRefused` (it said no) or `BillingUnavailable` (try again later) in `RazorpayGateway._call`. Its rate limit arrives as a bad request with the words "Too many requests" and is the second kind.
- The `job_queue` test fixture empties Procrastinate's periodic registry. A worker that starts within ten minutes of a scheduled time queues that job itself, which made tests fail just after each hour.
- Tests set `FREE_PLAN_MAX_EMPLOYEES=50` so the fake directory fits; tests of the limit lower it with `monkeypatch.setattr(get_settings(), "free_plan_max_employees", 5)`. `app.state.billing` is the fake gateway, which records what each subscription was created with and every cancellation, and can be told to fail.

Established in Phase 8:

- Security headers are set for every response in `app/web/security.py`. Templates must not contain inline `<script>` blocks, `on...` attributes or `javascript:` addresses, and the only outside script host is Razorpay; tests in `tests/test_security.py` enforce both. A new outside host (script, frame or API call from the browser) needs a matching entry in `content_security_policy`.
- Pages under `/app`, `/auth` and `/dev` are sent with `Cache-Control: no-store`.
- Templates link to stylesheets and scripts with `static_url('css/app.css')`, which adds the file's content hash (`?v=...`). A changed file therefore has a new address and is never served stale from a browser's cache; an address with a hash is sent as cacheable for a year. Do not pass a template variable called `static_url`: it would hide the function.
- `tests/conftest.py` sets every setting that could come from a developer's `.env` (support address, Sentry, Razorpay, R2), so nothing real reaches a test run.
- Rate limits are `RateLimiter` objects on `app.state` (`generator_limiter`, `sign_in_limiter`, `click_limiter`). Use `ratelimit.enforce` to refuse with a 429, or `ratelimit.allowed` to carry on with less.
- Leaving is in `app/services/offboarding.py`. `disconnect` only marks the organisation and stops its runs. `delete_account` cancels every open subscription first (`billing_service.close_all`) and refuses to delete if that fails, then deletes the organisation row (every table goes with it through `ON DELETE CASCADE`), then the stored files. A new table must keep that cascade; `test_delete_removes_every_row_and_file` checks every table that has an `org_id`. The one deliberate exception is `checkout_attempts`: an attempt that was sent to Razorpay and has no subscription on record is detached (`org_id` emptied), not deleted, and `billing.settle_orphans` deals with it.
- Removing the signature from everyone is a deployment with the trigger `remove` (`create_removal`, `remove_signature` in `services/deploy.py`). It first sets `published_design` to NULL, which is what keeps every automatic run from applying the signature again, then empties each mailbox whose `applied_hash` is set. It refuses to start while another run is writing mailboxes, and a partial unique index allows only one of "apply to everyone" and "remove from everyone" at a time. The progress page and the dashboard word a `remove` run differently (`removing` in the templates).
- `signatures.published_design` is declared with `none_as_null=True`. Without it, assigning `None` stores the JSON value `null`, which `IS NOT NULL` queries then treat as a live design.
- Every stored file lives under `orgs/<organisation id>/`, which is what makes deleting an account's files possible. `Storage.delete_prefix` refuses anything wider than one such folder.
- Routes that must work while a domain is disconnected use `require_set_up_org` (dashboard, billing, settings). Everything else uses `current_org` and sends a disconnected admin to the wizard.
- Error reporting is started by `init_sentry` in both processes and sends no personal data (`app/observability.py`). The installed Sentry SDK is version 3, whose privacy options are the `data_collection` dictionary, not the older `send_default_pii`.
- The long text pages (security, privacy, terms) extend `public/_document.html`. So does the contact page. A page passed `draft=True` in `app/web/public.py` shows a draft notice (none does since 2026-11-29); a test fails if a part in [square brackets] is left on a page. The security page must stay true: a test compares the scopes it shows with the ones in `app/google/`.
- `render.yaml` lists every production setting once, on the web service; the worker reads them from there. A new setting needs an entry in both lists.

Established after the review (2026-11-26 and 27, all nine rounds):

- A person is their Google account id (`users.google_sub`), never their address. Ownership is `owner_user_id` together with `owner_google_sub`; `User.owns()` checks both. When an address turns up under another Google account, `accounts.sign_in` binds the user row to it and changes nothing else: that account is not the owner, and the organisation carries on. A session carries the account id it was started with (`SESSION_SUB_KEY`), so it dies when the row is bound to another account. Ownership moves only through `verify_connection(..., take_over=True)`, and only within the Workspace account the organisation was connected to.
- Every hour, after the directory sync, `deploy_service.out_of_date_ids` compares what each covered mailbox should hold with what was last written, and `deploy_changes_after_sync` updates the ones that differ. This is the repair for any work lost earlier, so nothing may rely on "the daily re-apply will fix it". A failed or skipped mailbox is tried again only when what should be written differs from what that attempt tried (`attempted_hash`). The same step finishes a removal from everyone whose jobs were lost (`removal_to_resume`). It does not run while another run is in progress.
- `start_deployment` and `start_removal` raise `DispatchFailed` when jobs cannot be queued, after closing the run as failed. The web layer turns it into a redirect to the run's page.
- Emptying a mailbox always goes through `_empty_mailbox`, which checks three things in order: our own record of who holds the address, Google's answer to who holds it now (`directory.find_user_id`), and that the signature Gmail holds is the one we wrote (`gmail.get_signature` against `mailbox_hash`, which is read back after every write). Anything else is left alone, unless the admin forces it.
- Every run has a list (`deployment_items`), written with the run. `_tally` closes a mailbox's row and adds to the run's totals in one step, and only if the row was still pending, so a job delivered twice counts once; `apply_signature` and `remove_signature` return early when there is no pending row. Anything that creates a `Deployment` must add its rows (`create_deployment`, `create_removal`, `apply_to_self`).
- What a removal's page offers comes from one function, `unfinished_in`: rows of that run, for mailboxes that still hold the signature the row was made for (`employees.applied_at` equal to the row's `expected_applied_at`) and are still in the state the row describes. The job checks the same thing again when it runs (`remove_signature`), so a signature applied after the row was made is never removed by it. "Try again" (`retry_of`) and the override (`left_alone_of`) act on exactly those. Only "Remove from everyone" itself touches the design.
- Everything that writes to a mailbox takes that mailbox's lock after `_begin_write` and reads the employee again (`_lock_mailbox`): `apply_signature`, `apply_to_self`, `clear_signature`, `remove_signature`. A new code path that calls `gmail.set_signature` must do the same.
- Razorpay is only asked to create a subscription for a `CheckoutAttempt` that is already saved, and only by `start_checkout`. An attempt is closed in the same commit as the subscription's row. Anything that creates or closes subscriptions for an organisation settles open attempts first (`_settle_attempts`). A sent attempt is closed only by an answer: the subscription was found, Razorpay refused, or the time to approve it is over. Never by "the list did not show it".
- A second database connection inside a request is only ever taken with `side_session` (`app/db.py`), which has its own small pool. Taking one from the request's own pool while holding a connection can deadlock the pool.
- A removal run that follows from an earlier one (retry, override, resume) copies `expected_applied_at` from the earlier run's row. Only a removal from everyone reads `employees.applied_at`, in the statement that picks its mailboxes.
- A removal is bound to its own list (`deployment_items`). `remove_signature` does nothing for a mailbox without a pending row in that run, and overrides a changed signature only when that row is `forced`. Whether to override is never a request field or a job argument: `create_removal(left_alone_of=run)` works the list out from the run (`left_alone_in`). What a removal did not reach is read from the list (`removal_to_resume`), never from `employees.apply_status`, which may come from an unrelated earlier attempt. The same goes for exclusions (`excluded_with_signature`).
- A signature that was looked at and left in place keeps its record (`applied_hash` stays, status `skipped` with `SKIP_CHANGED`; `is_left_alone`). That is what keeps it visible and lets the admin override it later.
- Every code path that writes to Gmail calls `_begin_write` first, including the one that runs inside a web request (`apply_to_self`). There are two call sites of `gmail.set_signature`, both in `app/services/deploy.py`; a new one needs the guard and a test like `test_apply_to_me_writes_nothing_once_disconnect_has_said_writes_stopped`.
- Every mailbox job calls `_begin_write` before it talks to Gmail. It takes a shared advisory lock for the organisation and re-reads the connection state; Disconnect takes the same lock exclusively (`lock_out_writes`). That is what makes "nothing is written after Disconnect returns" true.
- A seat is for a mailbox: `plans.needs_seat()` (included and `has_mailbox`) is what coverage and seat counts use. `plans.eligible()` also lets through people without a mailbox, only so that a run can report them as skipped.
- Billing: every function that changes subscriptions calls `_lock` (a per-organisation advisory lock) first. Subscription rows are never deleted and are only marked ended on Razorpay's word (`_cancel_confirmed`). Only one unpaid subscription is ever left open knowingly, and each is created with an expiry (`PAYMENT_WINDOW`). (After a request to Razorpay that got no answer, a second one may be created a minute later while the first is still being looked for; see `_settle_attempts`.) `unsettled()` says whether Razorpay may still hold something that should be cancelled; `tasks.billing.follow_up` ends every billing action and queues `billing.settle` when it does. Deleting an account holds the lock from the cancellations to the deletion; `_lock` raises `OrganizationGone` for whoever was waiting.
- `subscriptions.last_event_at` is "known as of": a webhook's creation time, or the moment an API answer was asked for. Anything older is ignored. Webhook times are whole seconds, so "older" is judged in whole seconds, and an event from the same second as the marker is settled by asking Razorpay (`process_event`), not by trusting either.
- `billing_service.cancel` closes every subscription that has not ended, whatever its state. `start_checkout` does the same before it creates anything, for a first purchase and for a change of seats alike (`_close_open`), and creates nothing unless Razorpay confirmed each. So the subscription being created is always the only one Razorpay holds that has not ended. The cancellations are committed before the new one is created, so a failure in between leaves a record that matches Razorpay, with the paid month kept (`paid_through`). Every purchase is priced by `quote`: a first purchase at the cycle's price, a change with the extra seats charged for the days left of what is paid for (`Quote.due_today`). There is no switch for seat changes.
- `periodic.retry_stalled` queues again the jobs of workers that stopped reporting in. Every job must therefore be safe to run twice.
- Retry timing: the queue library computes `wait + linear_wait * n + exponential_wait ** (n + 1)`. Use `wait` for a steady interval and keep `exponential_wait` at 2 or 3. `test_no_job_waits_longer_than_an_hour_between_tries` checks every job.
- The webhook only verifies and stores (`store_event`); the `billing.process_event` job applies (`process_event`). Jobs for billing run on the `billing` queue; tests apply them with `run_queue(client, "billing")`, which the `deliver` helper does.
- The request body limit is `FastAPI(max_body_size=...)` in `app/main.py`. Uvicorn's access log is off; `app/web/accesslog.py` logs the path only.
- Stored files are removed by `sweep_files`, which works through `pending_file_removals` every ten minutes. Whatever deletes an account writes that record in the same transaction.
- `/healthz/worker` reads `worker_heartbeat`, one row the heartbeat job updates, and from the queue's own tables the age of the oldest waiting job and of the longest-running one.
- A new call to Google goes into the interface (`app/google/base.py`), the real and fake gateways, and the scripted fakes in `tests/fakes.py`. It is unproven until run once against a real domain: `signature-check` in `app/cli.py` exists for the Gmail read-back.
- Length-limited strings are the named types `Text40`, `Text80`, `Text120`, `Text160` in `app/signatures/schema.py`.
- `tests/conftest.py` refuses a test database whose name does not end in `_test`. `tests/test_queue_real.py` is the one test that uses the real job queue.

## 8. Phase 0: Foundations

**Status: complete (2026-11-19).** Commands and setup are in `README.md`.

**Goal:** an empty but runnable, deployable application.

Tasks:
1. Initialise the uv project, ruff and pytest config, `.gitignore`, `.env.example` listing every setting in section 16.
2. `config.py` with `Settings`, including the production guard (fail at startup if `ENV=production` and `GOOGLE_MODE=fake`, `DEV_LOGIN=true` or `STORAGE_BACKEND=local`).
3. Async SQLAlchemy engine and session dependency. Alembic configured for async, first empty migration.
4. Procrastinate app in `app/tasks/`, a trivial test task, and its schema applied as part of the migration step.
5. App factory with session middleware, CSRF helper, static files, error pages (404, 500), `/healthz` (checks the database).
6. Base Jinja layout with Tailwind (standalone CLI build step), vendored HTMX and Alpine.
7. `docker-compose.yml` with Postgres. `Dockerfile` (multi-stage, builds Tailwind CSS, non-root user). Commands documented in `README.md`: run web, run worker, migrate, test.

Done when:
- `docker compose up` plus the documented commands serve a styled placeholder home page and `/healthz` returns 200.
- The worker starts and executes the test task.
- `pytest` and `ruff check` pass.

## 9. Phase 1: Signature engine and public generator

**Status: complete (2026-11-19)**, except one manual check left for the owner: paste a generated signature into a real Gmail signature box and compare it with the preview. This needs `ASSET_BASE_URL` to be a public URL, otherwise the social icons will not load in Gmail.

**Goal:** the renderer and templates exist, and anyone can make a personal signature without signing up (idea.md 5.1). No Google or database dependency.

Tasks:
1. `SignatureDesign` model and validation (section 6.2).
2. The four templates and `render_signature` (section 5.4), including the 10,000-character check. Social icon PNGs (one neutral set, 2x resolution) in `app/static/social/`, referenced by absolute URL from `ASSET_BASE_URL`.
3. Public pages: `/` (landing), `/email-signature-generator`, with proper titles, meta descriptions, `sitemap.xml` and `robots.txt`.
4. Generator UI: form on the left (name, title, company, phone, email, website, logo image URL, socials, template, colours, font), live preview on the right. The form posts to `/generator/preview` via HTMX (debounced about 300 ms) and the response is shown in an `<iframe srcdoc>` so page CSS cannot leak into the preview.
5. "Copy signature" (rich HTML to the clipboard via the Clipboard API, `text/html` plus a plain-text fallback) and "Copy HTML source". Short paste instructions for Gmail, Outlook and Apple Mail.
6. A call to action: "Need this for your whole team?" linking to sign-up.
7. Simple per-IP rate limit on `/generator/preview`.

The generator accepts image URLs only. No anonymous uploads, nothing is stored, no tracking links are added.

Tests: golden-file snapshots for each template with full data, minimal data and the long-name case; empty fields leave no blank rows; HTML-special characters in every field are escaped; output over the limit raises the validation error; invalid colours and URL schemes are rejected.

Done when:
- A signature built in the generator pastes into Gmail's signature box and looks like the preview.
- All four templates render cleanly with missing title, missing phone and missing logo.

## 10. Phase 2: Sign-in and Google connection wizard

**Status: complete (2026-11-19).** Verified against real Google with the footerpilot.com Workspace (Business Base plan, India): Google sign-in works and verification connects the domain once delegation is added.

**Goal:** an admin signs in and connects their Workspace domain (idea.md 5.2).

Tasks:
1. Migrations for `organizations` and `users`.
2. Google sign-in with Authlib (`openid email profile`). Read the `hd` claim: if absent (personal Gmail), show a page explaining a Google Workspace account is required. Find or create the organisation by domain and the user by `google_sub`.
3. Ownership rules:
   - An organisation is `pending` and has no owner until verification succeeds.
   - The user who completes verification becomes the owner.
   - Once an owner exists, any other user from that domain sees "Your company is already set up, contact <owner email>" and gets no access.
4. `require_user` and `require_connected_org` dependencies. Unconnected organisations are redirected to the wizard.
5. Wizard at `/app/setup`:
   - Step 1: what FooterPilot can and cannot access, in plain language.
   - Step 2: instructions to add the Client ID and scopes in the Admin console, with a copy button for the Client ID, a copy button for the comma-separated scopes, a button opening the Admin console page, screenshot placeholders, a video placeholder and the "Book a setup call" link.
   - Step 3: "Verify connection" button.
6. Verification service: mint a delegated token for each scope as the admin, then call Directory `users.get` on the admin's own address and require `isAdmin` to be true. Store `google_customer_id`, set status `connected`, set the owner. Map failures to specific messages:
   - `unauthorized_client`: not authorised yet or scopes do not match; mention that changes can take a few minutes to apply.
   - 403 or `isAdmin` false: the signed-in user is not a Workspace admin.
   - Anything else: generic retry message, error logged.
7. Real and fake gateway implementations for `verify_admin` and `verify_access`. `/dev/login` for fake mode.
8. Sign-out, and a minimal `/app` dashboard shell with navigation.

Tests: `hd` handling; ownership rules including the second-user case; each verification failure maps to the right message; routes under `/app` reject anonymous users; tenant isolation test scaffold.

Done when:
- In fake mode, `/dev/login` then the wizard reaches the dashboard.
- In real mode on the test domain, verification fails with the right message before DWD is added and succeeds after.

## 11. Phase 3: Employee sync

**Status: built (2026-11-19).** Verified in fake mode end to end, and against the real footerpilot.com directory with local storage, including a title change picked up by Sync now and a real profile photo. Not yet verified against real services: upload to R2 (blocked on the development network by TLS inspection; see the README note).

Lesson from real-mode testing: Google's Directory API omits `thumbnailPhotoEtag` unless `thumbnailPhotoUrl` is in the same field mask. The fake and the unit tests could not catch that, so any new Google field must be checked once against the live API.

**Goal:** employee details are pulled from the directory and kept in the database (idea.md 5.3).

Tasks:
1. Migration for `employees`.
2. `DirectoryGateway.list_users`: page through `users.list` (`customer="my_customer"`, full projection, 500 per page). Map: primary email, given, family and full name, primary organisation title and department, work and mobile phones, suspended and archived flags, mailbox-setup flag, photo etag.
3. `sync_org(org_id)` service:
   - Upsert by `google_user_id`. New users get a `short_id`.
   - Suspended or archived users become `suspended`. Users no longer returned become `removed`. Neither is deleted.
   - Photos: when the etag is new or changed, fetch via `users.photos.get`, decode, normalise with Pillow to a square JPEG (about 160 px), upload to storage at a key that includes a content hash, and store the public URL. No photo means `photo_url` is null.
   - Record `last_sync_at`, status and error on the organisation. A delegation failure (`unauthorized_client`) sets the organisation to `disconnected`.
   - Return the set of employees whose data changed (used in Phase 5).
4. Procrastinate task wrapping `sync_org`, with a queueing lock per organisation so syncs never stack up.
5. Trigger the first sync automatically after verification, with a wizard step 4 that polls for completion and shows "N employees found".
6. `/app/employees`: table with photo, name, title, email, status, signature status, an include/exclude toggle, search by name or email, and a "Sync now" button with last-synced time.
7. Storage backends (`r2`, `local`).

Tests (fake directory): first sync creates rows; a title change updates the row and is reported as changed; a missing user becomes `removed`; a suspended user becomes `suspended`; an unchanged photo etag triggers no download; pagination across multiple pages.

Done when:
- The employees page shows the directory of the test domain with photos.
- Editing a title in the Google Admin console and pressing "Sync now" updates the row.

## 12. Phase 4: Designer and live preview

**Status: complete (2026-11-19).** Verified in a browser in fake mode: preview updates in under a second, "Preview as" shows each employee's data, logo upload and removal work. Additions beyond the task list: placeholder logo and photo on the template picker (so the layouts look different before a logo exists), and the free plan's "Powered by" line already shows in the preview.

**Goal:** the admin designs the company signature and previews it for any employee (idea.md 5.4, 5.5).

Tasks:
1. Migrations for `signatures` and `assets`.
2. Template picker shown when no draft exists (wizard step 5): four cards with sample renders. Choosing one creates the draft with sensible defaults (company name from the organisation, domain as website).
3. Designer at `/app/designer`: two columns.
   - Left: grouped form (Template, Brand, Logo, Employee fields, Company details, Social links).
   - Right: preview iframe, "Preview as" employee selector with previous/next, and two built-in edge cases: "Longest name and title" and "Missing optional fields".
4. `POST /app/designer/draft` (HTMX, debounced): validate, save the draft, return the preview fragment. On a validation error, return inline field errors and leave the saved draft unchanged.
5. Logo upload endpoint following the image rules in section 7. Resize to at most 400 px wide (2x of the 200 px display maximum), store, create the asset row.
6. A character-count indicator showing rendered length against the 10,000 limit for the previewed employee, with a warning from 9,000.
7. "Discard changes" resets the draft to the published design when one exists.
8. An "Unpublished changes" badge when draft and published differ.

The preview renders with the same `org_ctx` builder that deployment will use (stub the link map and banner until Phase 6).

Tests: draft save and reload round-trip; invalid input never overwrites the draft; logo upload rejects oversized files, non-images and SVG; preview for an employee from another organisation is refused.

Done when:
- Changing any form control updates the preview in under a second without a page reload.
- Switching "Preview as" shows real data for different employees.

## 13. Phase 5: Apply and automatic updates

**Status: built (2026-11-20).** Verified in a browser in fake mode: apply to me, apply to everyone with live progress, automatic retry of a temporary error, failure list and Retry failed, discard, settings. The owner has since run the checks on the real test domain: apply to me, apply to everyone, automatic updates for a changed title and a new user, exclusion, existing and multiple signatures, and the mobile app all pass (results in `README.md`). Still open: how the signature looks in Outlook and Apple Mail, and images, which need public hosting. Deviations from the task list: "Apply to me only" runs immediately instead of through the queue; "Apply to everyone" is always forced; the failure list shows each person's latest result instead of a per-run history.

**Goal:** one click puts the signature into every mailbox, and it stays correct without further action (idea.md 5.6, 5.7).

Tasks:
1. Migration for `deployments`.
2. `GmailGateway.set_signature` (real and fake). Error mapping in the real gateway:
   - 429 and 5xx: `RetryableError`.
   - 400 `failedPrecondition` (mail service not enabled) and 404: `SkipError` with a reason.
   - `unauthorized_client` at token minting: `ConnectionLostError`.
   - Anything else: `PermanentError`.
3. Deployment service:
   - `start_deployment(org, trigger, employee_ids=None, force=False)` selects eligible employees (`active`, not `excluded`, within plan limit, see Phase 7), creates the row and enqueues one `apply_signature` task per employee. Only one `manual` deployment may run per organisation at a time.
   - `apply_signature(employee_id, deployment_id, force)`: build `org_ctx`, render with the published design, compare hashes, call the gateway if needed, update the employee's `applied_*` fields and the deployment counters in one atomic `UPDATE`. When processed equals total, set the final status.
   - Retries: exponential backoff, 5 attempts, on `RetryableError` only. On the final failed attempt record the failure on the employee and the counter instead of raising. `ConnectionLostError` marks the organisation `disconnected` and fails the deployment.
4. Designer actions:
   - "Apply to me only": publishes nothing; renders the current draft for the admin's own employee record and writes it to the admin's mailbox (`trigger=test`).
   - "Apply to everyone": confirmation dialog stating the number of mailboxes, then copy draft to published and start a `manual` deployment.
5. Progress UI: a panel polling `/app/deployments/{id}` every 2 seconds showing succeeded, failed and skipped, then a result summary with a list of failed or skipped employees and reasons, and "Retry failed".
6. Automatic updates (only for organisations that are `connected` and have a published design):
   - Hourly periodic task enqueues `sync_org` for every connected organisation. After each sync, start a `sync` deployment for new and changed employees.
   - Daily periodic task starts a forced `enforce` deployment for organisations with `daily_enforce` on, which overwrites signatures employees edited themselves. Expose this as a toggle in `/app/settings`.
7. Dashboard: connection status, employee counts, last sync, last deployment result, and a clear notice with a "Reconnect" link to the wizard when the organisation is `disconnected`.

Tests (fake gateways): full deployment reaches `completed`; unchanged hash makes no gateway call; a forced run calls for everyone; retryable errors retry then succeed; a skip is recorded with its reason; connection loss marks the organisation; a new employee appearing in a sync gets a signature; a second concurrent manual deployment is refused; "Apply to me only" touches exactly one mailbox and leaves `published_design` unchanged.

Manual checks on the real test domain (record results in the README):
- A user with no existing signature, one with an existing signature, and one with several signatures saved in Gmail: confirm the new signature shows and is used for new mail.
- The Gmail mobile app shows the signature.
- Images, links and layout survive in mail received by Gmail, Outlook and Apple Mail.

Done when:
- "Apply to everyone" updates every included mailbox in the test domain and the summary matches reality.
- Adding a user in the Admin console results in a signature for them after the next sync with no admin action.
- Changing a title in the Admin console changes that employee's signature after the next sync.

## 14. Phase 6: Banners and click tracking

**Status: built (2026-11-21).** Verified in a browser in fake mode on a scratch database: upload, live preview, activate with confirmation, the banner reaching every mailbox, a click redirecting and being counted, replace, remove, the analytics page at 7, 30 and 90 days on desktop and phone widths, and switching click counting off. The owner has run it on the real test domain from the development machine: activate, replace, remove, clicks counted, analytics, and switching click counting off all pass (results in `README.md`). Still open, until the app has a public address and hosted images: the banner image loading in received mail, and clicks from other devices. Deviations from the task list: the link service is `ensure_links` plus `load_link_map` instead of one `build_link_map`, so that previews never write; the tracking toggle starts a `sync` deployment.

**Goal:** a promotional banner in every signature and click counts for the admin (idea.md 5.8, 5.9).

Tasks:
1. Migrations for `banners`, `tracked_links`, `click_events`.
2. `/app/banner`: upload an image (resized to at most 1200 px wide, displayed at up to 600 px), target URL, alt text, live preview inside the signature. "Activate" archives the previous banner, publishes this one and starts a deployment after the same confirmation dialog. "Remove banner" does the same with no banner. Past banners are listed with their click totals.
3. Link service: `build_link_map(org)` gets or creates `tracked_links` rows for the active banner, the website and each social link, and returns target URL to tracking URL. It runs when a design is published and when the banner changes, and feeds `org_ctx`. If `tracking_enabled` is off the map is empty and original URLs are used.
4. The renderer rewrites those links to `{TRACKING_BASE_URL}/c/{token}?e={employee.short_id}`. `mailto:` and `tel:` links are never tracked.
5. `GET /c/{token}`: look up the link, record a `click_events` row, respond with a 302 to the stored `target_url`. Unknown tokens return 404. `HEAD` requests redirect without recording. Mark `is_bot` when the user agent matches a short list of known scanners and crawlers. The redirect target only ever comes from the database, never from the request.
6. `/app/analytics`: range selector (7, 30, 90 days), total clicks, a per-day bar chart drawn with plain HTML and CSS, and a table of links (banner, website, each social) with counts. Bot clicks are excluded. Include a short note that mail security scanners can inflate counts.
7. Tracking toggle in `/app/settings` (changing it starts a deployment).

Tests: click records and redirects; unknown token is 404; bot and `HEAD` handling; a banner swap produces a new link and keeps old counts; counts are scoped to the organisation; tracking off renders original URLs.

Done when:
- Activating a banner puts it in every signature, clicking it in a received mail lands on the target, and the click appears on the analytics page.

## 15. Phase 7: Plans and billing (Razorpay)

**Status: built (2026-11-26).** Verified in a browser in fake billing mode on a scratch database: the free limit and its notices, buying seats, adding seats (upfront charge, covered at once), choosing fewer seats (from the renewal), the renewal itself, a failed charge, cancelling and the return to free. Against Razorpay test mode, from the development machine, the owner has run: a first purchase through Checkout, adding a seat (the upfront amount was charged), the old subscription showing as Cancelled in Razorpay, a charge on the new subscription started from Razorpay's dashboard, the quote for fewer seats, cancelling, and buying again after cancelling (results in `README.md`). Still open, because they need a public address or the real date: the webhook, a renewal on its own date (successful and failed), and the return to free when the paid month runs out.

**Changed since, by the review (section 19).** The task list and the deviations below describe Phase 7 as it was built. What is different now: a change of seats cancels the running subscription first and only then creates the new one; extra seats are charged by the day, and every paying customer can change seats (both since 2026-11-28; before that a full month was charged and changes were behind a switch, `SEAT_CHANGES_ENABLED`); a fresh purchase and "Cancel" close every subscription that has not ended, whatever its state; every checkout is written down before Razorpay is asked (`checkout_attempts`), so that a subscription whose answer was lost is found and cancelled; the webhook only stores the event and the worker applies it. `README.md`, "Plans and billing", describes the current behaviour.

Answers to the open points below, from Razorpay's documentation and test mode: quantity updates are refused for UPI, e-mandate and domestic-card subscriptions, so the planned seat sync is not possible; `total_count` is required, with a stated maximum length of 100 years in the API reference and 10 years in the integration guide, so 120 monthly cycles are used; the currency is the Razorpay plan's, international cards work for card subscriptions, and UPI is INR only.

Deviations from the task list:
- **Seats instead of automatic seat sync** (decided with the owner on 2026-11-25). The paid plan covers the number of seats bought, not every employee. More seats are bought with a following subscription that starts at the renewal, with the extra seats charged for a full month at approval (by the day since 2026-11-28). There is no daily seat sync (task 6) and the billed quantity never follows the directory by itself.
- **Immediate cancellation instead of cancelling at cycle end** (task 7; decided with the owner on 2026-11-25). Razorpay's end-of-cycle cancellation left no visible trace, so FooterPilot cancels at Razorpay at once and keeps the time already paid for in `subscriptions.paid_through`. Subscribing again before that time runs out starts the new subscription when it ends.
- Besides webhooks, the plan can change from an answer this server fetches from Razorpay's API (after a verified checkout, while the Billing page waits, in the daily check, and from a button). It is the same authoritative state, and it means a late or lost webhook does not strand a paying customer.
- Over a plan's limit, deployments are not blocked outright. The employees the plan covers are still written and kept up to date; the rest are marked `over_limit`.
- After a downgrade, or when seats are reduced, employees over the limit keep the signature they had, without updates. Nothing is removed from their mailboxes.
- `paused` counts as free. `billing_events.payload` keeps only the subscription entity.
- Fake billing mode (`BILLING_MODE`, `app/billing/fake.py`, `app/web/dev_billing.py`) was added so the whole flow can be exercised without a Razorpay account.
- Billing dates are shown in the viewer's own time zone, for customers outside India.
- The payment window suggests the admin's sign-in email but leaves the email and phone number editable (the owner's decision). Card saving in the window is switched off.

**Goal:** a free tier with a Powered-by link and a paid per-user plan with self-serve checkout (idea.md 5.10).

Plan rules (`services/plans.py`, the single source of truth):
- **Free**: up to `FREE_PLAN_MAX_EMPLOYEES` included employees. Signatures carry "Powered by FooterPilot" linking to the marketing site. If more employees are included than the limit, deployments are blocked and the dashboard asks the admin to upgrade or exclude employees. Employees who would exceed the limit after a sync are set to `over_limit` and not deployed.
- **Paid**: no employee limit, no Powered-by link. Billed quantity is the number of included active employees.
- `organizations.plan` is derived from the subscription status: `authenticated`, `active` and `pending` (payment being retried) mean paid; `halted`, `cancelled`, `completed` and `expired` mean free.

Tasks:
1. Migrations for `subscriptions` and `billing_events`.
2. Public `/pricing` page and `/app/billing` page (current plan, seat count, next charge date, upgrade or cancel).
3. Upgrade flow:
   - Server creates a Razorpay subscription (`plan_id` from config, `quantity` = included active employees, minimum 1, `total_count` per Razorpay's rules, `notes.org_id`).
   - The page opens Razorpay Checkout with the `subscription_id`.
   - The success handler posts `razorpay_payment_id`, `razorpay_subscription_id` and `razorpay_signature` to the server, which verifies the signature (HMAC-SHA256 of `payment_id|subscription_id` with the key secret; use the SDK helper) and shows "Payment received, activating".
   - Plan changes are applied **only** from webhooks.
4. `POST /webhooks/razorpay`: verify `X-Razorpay-Signature` against the raw request body, store the event (unique event id makes replays harmless), then update the subscription row and the organisation's plan. Handle the `subscription.*` events: authenticated, activated, charged, pending, halted, cancelled, completed, paused, resumed, updated.
5. Any plan change starts a `plan_change` deployment so the Powered-by link is added or removed.
6. Seat sync: a daily task compares included active employees with the subscription quantity and, if different, updates the Razorpay subscription with the change scheduled for the end of the cycle. New hires therefore get signatures immediately and are billed from the next cycle.
7. Cancel: cancel at cycle end through the API; the organisation stays paid until Razorpay reports the end.
8. Enforce the free-plan rules in `start_deployment` and in the sync flow.

Open points to confirm against Razorpay docs and the account before coding (do not guess):
- Whether quantity updates are allowed for the payment methods enabled on the account (updates have been limited to card subscriptions). If not, fall back to a seat count the admin sets manually on the billing page.
- The maximum `total_count` for a monthly plan.
- Currency and international card support for subscriptions on this account.

Tests: webhook signature accepted and rejected; replayed event processed once; each status maps to the right plan; upgrade removes and downgrade restores the Powered-by link in rendered output; free limit blocks deployment and marks extra employees `over_limit`; seat sync issues an update only when the count differs. Razorpay is always mocked.

Done when:
- In Razorpay test mode, an organisation upgrades through Checkout, the webhook flips it to paid, and signatures are redeployed without the Powered-by link.
- Cancelling returns it to free at cycle end and the free-plan rules apply.

## 16. Phase 8: Trust pages, hardening and launch

**Status: built, not yet deployed (2026-11-26).** Everything that can be done without the production accounts is in place and verified on the development machine:

- In a browser, in fake mode on a scratch database: every public page at phone width, the three new pages, the generator and designer previews under the new security policy (nothing blocked), the settings page, disconnecting, reconnecting and deleting an account, and removing the signature from everyone and applying it again.
- Razorpay's real payment window (test mode) opens under the security policy.
- The Docker image builds, and started in production mode (dummy credentials, scratch database) it migrates, serves `/healthz`, sends the HTTPS-only headers, marks the session cookie `Secure`, has no development routes, and its worker logs the heartbeat.
- `pip-audit` reports no known vulnerabilities.
- The automated tests pass (955 after the first review's fixes; 1,069 after the ninth round; 1,085 on 2026-11-29).

Still to do, all of which need the owner's accounts: apply `render.yaml` on Render (it has never been applied), run the launch checklist and the carried-over checks in `README.md` on the production deployment, have the privacy policy and terms reviewed, and switch Razorpay to live mode.

Deviations from the task list:
- **"Remove the signature from everyone" was added** (asked for by the owner on 2026-11-26; it was a V2 item). Without it, a customer who left had no way to take the signatures out of Gmail except excluding people one by one.
- **Deleting an account breaks images and counted links in emails already sent**, and in any signature still in a mailbox, because the stored images and link records are deleted as the task asks. The confirmation dialog says so and points to the removal above. Keeping old links working after deletion is in `later.md`.
- Stored webhook events (`billing_events`) are kept when an account is deleted, as the record of payments. They hold a subscription's state only.
- Settings and Billing stay reachable while a domain is disconnected, so the admin can cancel the plan or delete the account from there.
- A caller over the limit on `/c/` is still redirected; only the recording is skipped. A link in an email must always open.
- The security policy allows `'unsafe-eval'` for scripts (Alpine.js and HTMX need it) and inline styles (signature previews need them). Inline scripts stay blocked.
- The security page says FooterPilot has no access to messages, and names the other Gmail settings the second permission covers (filters, vacation responder), which FooterPilot does not use. That is more exact than "cannot delete email".
- The 500 page is sent outside the header middleware, so it alone carries no security headers. It shows no customer data.

**Goal:** safe to put in front of real customers (idea.md 5.11).

Tasks:
1. Public pages: `/privacy`, `/terms`, and `/security` ("What we can and cannot access": the two scopes in plain language, no mail access, what data is stored, where images are hosted, how to revoke access in the Admin console). Legal text is placeholder copy clearly marked for review by the owner.
2. `/app/settings`: organisation name, tracking toggle, daily enforce toggle, "Disconnect" (stops sync and deployment, leaves existing signatures in place) and "Delete account" (typed confirmation, cancels any subscription, deletes all rows and stored images).
3. Security pass: security headers (HSTS, `X-Content-Type-Options`, frame options, a Content-Security-Policy that allows Razorpay Checkout and the preview iframes), cookie flags, rate limits on sign-in, preview and `/c/`, dependency audit, confirm no secrets or signature HTML in logs.
4. Sentry wiring and a worker health signal (log a heartbeat from a periodic task).
5. `render.yaml`: web service, worker service, Postgres, a pre-deploy step that runs Alembic and the Procrastinate schema command. Production environment variables documented.
6. Empty states, loading states and error messages reviewed across every page. Mobile-friendly public pages.
7. End-to-end run on the real test domain following a written checklist: sign up, connect, sync, design, test apply, apply to all, banner, click, upgrade, new hire, cancel, delete. Target: under 15 minutes from sign-up to signatures applied.
8. Checks carried over from earlier phases, which need the public deployment (record results in `README.md`):
   - Image upload to R2 (Phase 3).
   - Layout, links and images in mail received by Outlook and Apple Mail (Phase 5).
   - The banner image loading in a received email, and clicks counted from other devices (Phase 6).
   - The Razorpay webhook: register it at the public address in test mode and confirm a purchase, a seat change and a cancellation each arrive and are applied (Phase 7).
   - A renewal on its real date, successful and failed, and the return to free when a cancelled plan's paid month runs out (Phase 7).
9. Switch billing to Razorpay live mode: live keys, a live plan, the webhook and its secret, and `BILLING_MODE=real`. "Delete account" must cancel every subscription row of the organisation (`billing_service.close_all` does, and deletion is refused unless Razorpay confirms each).

Done when:
- The production deployment passes the end-to-end checklist.
- All earlier "Done when" lists still pass.

Settings to define in `config.py` and `.env.example`:

| Setting | Purpose |
|---|---|
| `ENV` | `dev` or `production` |
| `APP_BASE_URL`, `MARKETING_BASE_URL`, `TRACKING_BASE_URL`, `ASSET_BASE_URL` | Public URLs (may all be one host in V1) |
| `SECRET_KEY` | Session signing |
| `DATABASE_URL` | Postgres |
| `GOOGLE_MODE`, `DEV_LOGIN` | Fake mode switches |
| `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` | Admin sign-in |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Base64 service-account key |
| `GOOGLE_DWD_CLIENT_ID` | Shown in the wizard |
| `STORAGE_BACKEND`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`, `R2_PUBLIC_BASE_URL` | Image storage |
| `BILLING_MODE` | `fake` (development default, refused in production) or `real` |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`, `RAZORPAY_PLAN_ID` | Billing (required when `BILLING_MODE=real`) |
| `FREE_PLAN_MAX_EMPLOYEES` | Default 5 |
| `PRICE_DISPLAY` | Text shown on the pricing page |
| `SETUP_CALL_URL`, `SUPPORT_EMAIL` | The wizard's link; the address on the contact and privacy pages |
| `PAID_PLAN_MIN_SEATS` | The fewest seats the paid plan is sold with. Default 5 |
| `HOSTING_REGION` | Where the database is, as the privacy policy states it (`render.yaml` sets it to its region) |
| `SENTRY_DSN` | Optional |

## 17. Owner prerequisites

The human owner provides these. Phases 0 to 1 need none of them; fake mode covers development of the rest.

| Needed by | Item |
|---|---|
| Phase 2 | Google Cloud project with Admin SDK API and Gmail API enabled, a service account and key, and an OAuth web client for sign-in (consent screen published) |
| Phase 2 | A Google Workspace test domain with super-admin access and at least 3 users |
| Phase 3 | Cloudflare R2 bucket with a public custom domain and API keys |
| Phase 7 | Razorpay account with Subscriptions enabled, a monthly per-unit plan, API keys and a webhook secret |
| Phase 8 | Render account, production domain name, final legal text, price and free-tier limit |
| Phase 8 | Optional: a Sentry project, for its DSN |
| Phase 8 | Razorpay live mode: live keys, a live monthly plan, the webhook registered at the public address, and international cards enabled on the account if selling outside India |

## 18. Known risks

- **Domain-wide delegation friction.** Pasting a Client ID and scopes into the Admin console is the main drop-off point. The wizard copy, screenshots and error messages matter more than any other UI in V1.
- **Google review requirements.** Looked up on 2026-11-27. `gmail.settings.basic` is a restricted scope. Google's "Restricted scope verification" page says the domain-wide installation exception removes brand verification only, and that an app using restricted scopes needs app verification; reaching the data from a server also brings a yearly security assessment (CASA). How this is enforced for a service account that customers authorise in their Admin console, with no consent screen, is not documented. **The owner decided on 2026-11-27 to launch on domain-wide delegation alone and to pay for verification and the assessment from revenue** (section 20). The risk accepted: Google could restrict the project, and a larger customer's security team may ask for them. The sign-in screen asks only for `openid email profile`, so publishing it needs no restricted-scope review.
- **Employees can still edit their signature in Gmail.** Google offers no lock. The daily enforce run is the mitigation.
- **Gmail's 10,000-character limit and HTML sanitising.** Keep templates lean and re-test rendering whenever a template changes.
- **Click counts are approximate.** Mail security scanners follow links. V1 filters only obvious bots.
- **Razorpay constraints.** A running subscription's quantity cannot be changed, which is why seats are bought with a following subscription (Phase 7). The price is in the plan's one currency (INR), international cards must be enabled on the account, and a monthly charge above ₹15,000 on a domestic card needs the customer's approval each time.
- **The webhook is untested against real Razorpay** until the app has a public address. Until then the Billing page and the daily check ask Razorpay directly.
- **Billing against real Razorpay has only run on a developer machine.** On 2026-11-28, in test mode: a purchase that first cancelled two subscriptions left open by earlier code, a change of seats that was paid, one that was started and not paid, and the recovery of a lost checkout by its attempt id (section 20). All without the webhook, which needs a public address; they are run once more after deployment (README's staging checks).
- **Removal relies on Gmail returning a stored signature unchanged.** That is how a signature the person edited is told from ours. Checked on 2026-11-28 on four mailboxes of the test domain (`python -m app.cli signature-check`): two reads in a row agree, and each matches what was saved after the write. If Gmail ever alters what it stores, every removal lists every mailbox as left alone and asks the admin; nothing is removed by mistake.
- **Database connections.** Each web process can open two connections more than its pool (`side_session`). Count them against the database plan's limit.
- **The deployment file is untested.** `render.yaml` was written from Render's documentation and has never been applied. The image itself was run in production mode locally.
- **The privacy policy and terms have had no lawyer's review.** They were filled in from the owner's answers and accepted by the owner as final on 2026-11-29. The limit on liability, the wording on GST and on record keeping, and the paragraphs on data handled outside India and on rights under Indian data protection law were written without legal advice (`todo.md`). The pages name the business as "FooterPilot", with no registered entity behind the name yet.
- **One claim, settled on 2026-11-28.** The setup wizard said FooterPilot "cannot read, send or delete anyone's email. Neither permission allows it". The Gmail settings permission also covers mail filters, which FooterPilot never uses but which could delete incoming mail, so the sentence claimed too much. It now says "cannot read or send anyone's email and has no access to messages. The only thing it changes is the signature", as the security page does.
- **Leaving has a cost for old emails.** After an account is deleted, images and counted links stop working in emails already sent. "Remove the signature from everyone" covers mailboxes, not sent mail (see `later.md`).
- **Rate limits depend on the visitor's address.** Behind Render's proxy the app must see each visitor's own address. This is one of the first-deploy checks in `README.md`.

## 19. Launch-readiness review (2026-11-26)

An outside review of the repository listed twelve findings, and eight follow-up rounds reviewed the fixes (`review.md` holds the latest round only). Every finding was checked against the code before anything was changed. The tables below are the record, round by round; where a later round changed an earlier outcome, the earlier row says so.

**Where it stands after the ninth round (2026-11-27).** The last review lists no open code findings. In short, what the rounds left behind:

- **Ownership** belongs to a Google account id, never to an address.
- **Mailbox writes.** Every write passes one guard (nothing after Disconnect) and takes the mailbox's own lock. Every run has a list of its mailboxes, and each is written and counted once per run. Lost work is repaired by the hourly check.
- **Removal.** Before a mailbox is emptied, Google is asked who holds the address and Gmail what the signature is; one the person changed is left alone unless the admin confirms. "Try again" and the override act only on their own run's rows, and only on the signature those rows were made for.
- **Billing.** One chargeable subscription at Razorpay at any time: everything else is cancelled, with Razorpay's confirmation, before a new one is created, for a first purchase and a change of seats alike. A checkout is written down before Razorpay is asked, so a subscription whose answer was lost is found and cancelled, also after its account is deleted. Webhooks are stored by the web process and applied by the worker.
- **Operations.** Worker health endpoint, stalled jobs queued again, bounded retry delays, stored files removed by a retried job, a CI workflow.

Decisions taken along the way, each explained where it was taken: runs are not pinned to a design revision (end of this section); a change of seats that is not paid for leaves the plan cancelled (after the fourth round); after a request to Razorpay that got no answer, the admin may buy again after one minute (sixth round); self-serve seat changes stay off until one has been watched on staging.

Not verified when the ninth round ended, because each needs the owner's accounts: Gmail's read-back on a real mailbox, the real Razorpay webhook, a renewal on its date, recovery of a lost checkout and a cancel-first change of seats in Razorpay test mode, the Render deployment, and Google's requirements for the restricted scope. Section 20 says which of these were done on 2026-11-28; the webhook, a renewal and the Render deployment are still open. (CI has run: the first run on GitHub failed because the workflow did not build the stylesheet, which is not committed; with that step added, lint, formatting, the CSS build and all the tests pass there.)

### First review (2026-11-26)

Twelve findings. What was done:

| Finding | Verdict | Outcome |
|---|---|---|
| FP-01 Ownership follows an email address | Real. Rated critical; in practice an insider edge case, but a genuine privilege gain | Fixed. An address under a new Google account no longer inherits the organisation, sessions are tied to the Google account, and another super admin can take over by passing the same check |
| FP-02 Rollouts are not durable or pinned to a revision | Half real. Lost work was not repaired; "mixed versions" needs two publishes within the same moment, and the system converges anyway | Recovery fixed (hourly state check, a run that cannot be queued closes at once). Later rounds: every run now has a per-mailbox list, and a mailbox counts once per run (fourth round). Still not built: recording which design revision each mailbox received (`later.md`) |
| FP-03 Removal and disconnect can write where they should not | Real, three parts | Fixed: no write on the strength of an old row whose address may have been reassigned; no new write after Disconnect. Reading the mailbox first, to see whether the signature is still FooterPilot's, was not built in this round and was built in the second; it still needs one check against real Gmail |
| FP-04 A failed handoff after a sync is never repaired | Real | Fixed by the hourly state check, with or without the daily re-apply |
| FP-05 Overlapping charges, orphaned payments | Real | Fixed: billing actions are serialised per organisation, a subscription row is never deleted, recent unpaid attempts are checked daily, a failed cancellation is chased by the worker and shown on the Billing page. At this point two subscriptions could still be chargeable for a while if Razorpay refused a cancellation. That was closed after the fourth round by cancelling first |
| FP-06 Tracking opt-out and logs | Real | Fixed: links in old emails stop being counted, a link always opens even if counting fails, and the request log no longer carries query strings |
| FP-07 Seats and mailboxes disagree | Real | Fixed: someone without a Gmail mailbox takes no seat, and a queued write checks the plan again when it runs |
| FP-08 Webhook too slow | Real | Fixed: the webhook checks and stores the event and answers; the worker applies it. Waiting for a payment now ends with a clear message |
| FP-09 Deleting images | Real | Fixed: files are removed by a job that is retried; image caching cut from a year to 30 days; the privacy text says what cannot be removed |
| FP-10 Uploads limited too late | Real, and reachable without signing in | Fixed with the framework's request size limit (8 MB), and image decoding moved off the main loop |
| FP-11 Worker health, database plan, test database | Real. One fact was wrong: Render's default database plan is its smallest paid one, not the free tier | Fixed: `/healthz/worker`, explicit plans in `render.yaml`, tests refuse a database whose name does not end in `_test`, one test runs a job through the real queue, and a CI workflow was added |
| FP-12 Type annotations | Real, cosmetic | The eight invalid annotations are fixed. A full type check still reports about 45 other findings; making it a gate is in `later.md` |

Product points from the same review: the home page promise was narrowed to "everyone you include"; the Apply dialog already said that existing signatures are overwritten; screenshots for the wizard, the delegation and privacy work, and whether click counting and photos should start switched off are the owner's decisions (section 18 and `later.md`).

### Second round (2026-11-27)

A follow-up review of the fixes above raised seven points. All were real, and one was a bug introduced by the first round of fixes (retry timing).

| Point | Verdict | Outcome |
|---|---|---|
| 1. Deleting an account could leave a subscription at Razorpay | Real (a checkout racing the deletion) | Fixed. Cancelling the subscriptions and deleting the organisation now happen under one lock in one transaction, and a request that was waiting finds the organisation gone before it creates anything |
| 2. Cancelling could leave an open checkout payable; an unpaid subscription stays payable for 30 years | Real | Fixed. Cancel also closes an attempt waiting for payment, and is not reported done unless Razorpay confirms each one. Only one attempt is ever open: a new one is refused while the old one cannot be cancelled. New subscriptions are created with a one-hour expiry (verified in Razorpay test mode), and unpaid ones are checked daily until Razorpay says they have ended |
| 3. Removal and disconnect | Real | Fixed in code: before emptying a mailbox, Google is asked who holds the address now, and Gmail is asked what the signature is; one the person has changed is left alone, with a choice for the admin to remove it anyway. Disconnect waits for writes already under way and says whether it could. Still needed: one check on a real mailbox that Gmail returns a stored signature unchanged (`python -m app.cli signature-check`) |
| 4. Image cleanup could be lost; retry delays were hours and days | Real. The delays were a bug from the first round: the queue library raises `exponential_wait` to a power | Fixed. The folder to remove is recorded in the same transaction as the deletion and swept every ten minutes for a day, which also catches a photo uploaded by a sync that was still running. Retry delays are now bounded and a test checks every job |
| 5. Hourly repair skipped failed mailboxes and lost removals | Real | Fixed: a failed or skipped mailbox is tried again when what should be written has changed since, and a removal whose jobs were lost is finished. Not built, by decision: pinning a run to a design revision (see below) |
| 6. A changed address paused the organisation | Real (the first fix overdid it) | Fixed. Ownership is recorded against the Google account (`owner_google_sub`). An address under a new account gets no access and changes nothing; it can only take over by passing the super-admin check, within the same Workspace account |
| 7. Webhook ordering | Real | Fixed: an answer fetched from Razorpay moves the "known as of" marker, so a late event cannot undo it, and the browser's confirmation succeeds when the webhook got there first |

Also from the status table: `/healthz/worker` now also fails when any job has waited more than 15 minutes, and the two remaining annotation warnings in test fixtures are fixed.

### Third round (2026-11-27)

The third review confirmed the earlier fixes and raised five narrower points. All five were real.

| Point | Verdict | Outcome |
|---|---|---|
| 1. Forced removal could reach more mailboxes than the admin confirmed; an excluded person's changed signature was forgotten | Real. The override was a flag on "Remove from everyone", so it also covered failed mailboxes and signatures written since | Fixed. Each removal stores its list of mailboxes (`deployment_items`). The override is a separate action on one run's page and covers only the mailboxes that run left alone; a job does nothing for a mailbox not on its run's list. An excluded person's changed signature stays on record and has its own confirmed "Remove anyway" |
| 2. "Apply to me only" was outside the Disconnect guard | Real | Fixed. It takes the same lock and re-reads the connection before writing. Two tests drive the real request; both fail without the guard |
| 3. A seat change can leave two chargeable subscriptions; Cancel ignored halted, paused and unfinished ones | Real. The first cannot be fully prevented from our side: it depends on Razorpay accepting a cancellation | Cancel now closes everything that has not ended, and the Billing page offers it for those states. Self-serve seat changes are behind a switch that is off by default, as the review recommends. With it on, an unretired subscription within 48 hours of a charge is logged as an error. Still to do before switching it on: one change watched on staging. (The overlap itself was closed after the fourth round) |
| 4. Removal recovery read the mailbox's latest status, which could be an old failure to apply | Real. The same flaw was in the recovery of exclusions | Fixed. Recovery reads the removal's own list; for exclusions it no longer looks at the status at all, only at whether the signature was deliberately left in place |
| 5. A webhook from the same second as an API answer was dropped | Real (webhook times are whole seconds) | Fixed. Same-second events are settled by asking Razorpay; if it cannot be reached the event is kept and retried |

From the notes: `/healthz/worker` now also fails when a job has run for more than 30 minutes, and jobs left "running" by a killed worker are queued again every ten minutes (they used to stay that way for ever, holding the mailbox's lock). Not built: a record of which design revision each mailbox received on apply runs (`later.md`). Still the owner's decision: whether click counting and photos start switched off for the pilot.

Not verified by anyone yet, as the review says: real Gmail read-back, the real webhook, Render, the first CI run, Google's restricted-scope verification.

### Fourth round (2026-11-27)

Three blockers and two follow-ups. All real.

| Point | Verdict | Outcome |
|---|---|---|
| 1. "Try again" on a removal's page started a removal from everyone | Real. It could switch a live signature off and empty every mailbox | Fixed. "Try again" is an action on that run and covers only what it failed on or did not reach; it never touches the design. An override is never repeated by it |
| 2. A fresh purchase could leave a halted or paused subscription open | Real, also with seat changes off | Fixed. A fresh purchase first closes every older subscription that has not ended, and creates nothing unless Razorpay confirms. The overlap during a change of seats was unchanged in this round (closed straight after it, see below), and seat changes stay off by default |
| 3. An apply job run twice counted twice, and could close a run early | Real, and made more likely by the stalled-job recovery added in round three | Fixed. Every run now has a list; a mailbox is written and counted once per run however often its job is delivered |
| Follow-up: an override could act on a state that went away and came back | Real | Fixed. A row is only actionable while the mailbox has not been written since the row was made |
| Follow-up: removal jobs in flight across the upgrade | Real in principle; no instance is deployed yet | Old jobs run without error and do nothing. The README says to deploy while no run is in progress |

**Seat changes, after the fourth round.** The overlap the reviews kept returning to (an approved replacement beside an old subscription that could not be cancelled) is closed by changing the order: a change of seats now cancels the running subscription first and creates the new one only after Razorpay has confirmed. The cost is deliberate: a change that is started and not paid for leaves the plan cancelled, running until the paid month ends; the admin is told before continuing. `SEAT_CHANGES_ENABLED` stayed off by default until one change had been watched with Razorpay test keys. That was done on 2026-11-28 (a paid change, on a developer machine), and the owner then had the switch removed: every paying customer can change seats. On the same day the price of an added seat changed from a full month to the days left until the renewal.

### Fifth round (2026-11-27)

Three blockers and an upgrade caveat. All real; the first is of little consequence in practice and was closed all the same.

| Point | Verdict | Outcome |
|---|---|---|
| 1. A subscription Razorpay created could go unrecorded (answer lost, or not saved), and a later checkout would not know of it | Real, also for a first purchase. Low harm: nobody is shown that subscription's payment window, and it expires within the hour | Fixed. A checkout is written down first (`checkout_attempts`) and its id goes to Razorpay in the notes. Nothing more is created until Razorpay has been asked about an open attempt; what is found is recorded and cancelled. An event for such a subscription gives it its row |
| 2. "Cancel" could return while a checkout was between cancelling the old subscription and creating the new one | Real, a narrow gap. The result was an unpaid attempt appearing after the cancel | Fixed. "Cancel" marks open attempts as stopped; the checkout reads its own attempt again, with the lock held, straight before it asks Razorpay |
| 3. A queued "Try again" could remove a signature applied after it was queued | Real. The check was made when the retry was asked for, not when its job ran | Fixed. Each removal row records the signature it is about (`expected_applied_at`), and the job compares it under a lock on the mailbox that every write takes (`_lock_mailbox`), "Apply to me" included |
| Caveat: revision 0013 was reshaped under the same id | Real in principle. Only the development database ever ran the first form, and it was rebuilt | Revision 0014 brings such a database to the same shape; checked on a copy built with the first form |

Not changed, and said plainly: a mailbox write is not exactly-once. If a worker dies after Gmail accepted a write and before the result was saved, the job runs again and writes the same content again. The count stays right (one result per mailbox per run), and the mailbox ends up the same.

### Sixth round (2026-11-27)

Three findings. All real.

| Point | Verdict | Outcome |
|---|---|---|
| 1. Deleting an account could throw away an unresolved checkout attempt, the one record a stray subscription can be found by | Real. The cleanup ignored "could not tell" and the attempt went with the account | Fixed. An open attempt outlives its account (`org_id` emptied). The worker asks Razorpay about it every ten minutes and cancels what turns up. Attempts whose subscription is on record, or that were never sent, still go with the account. (When the row is deleted was tightened in rounds seven to nine: never while its subscription is known and not confirmed as ended, and not until three days after it was closed) |
| 2. A retry could record a newer signature than the one it was for, if a write landed between choosing its mailboxes and saving the run | Real. The run looked up each mailbox's last write a second time | Fixed. Retry, override and resume copy the expected signature from the earlier run's row. The job still compares it under the mailbox lock |
| 3. "Razorpay's list shows nothing" after one minute was treated as proof that nothing was created | Real. The minute was also counted from when the attempt was written down, not from when Razorpay was asked | Fixed. `sent_at` and `expire_by` are saved straight before Razorpay is asked. A sent attempt stays open, and is asked about every ten minutes and at every checkout, until ten minutes after the subscription could last be approved. An attempt that was never sent is told apart and closed at once |

**The policy for an ambiguous checkout** (the review asked for one). For one minute after a request that got no answer, nothing new is created. After that the admin may buy again while the earlier attempt is still being checked; if its subscription turns up it is recorded and cancelled. Not chosen: creating nothing until the earlier window has closed, which would make a customer wait up to an hour after a Razorpay timeout to guard against a subscription nobody was shown a payment window for. Switching to the strict policy is a one-line change in `_settle_attempts` (hold a new subscription while any sent attempt is open).

### Seventh round (2026-11-27)

Three findings, all in the recovery of a lost checkout. All real. The reviewer kept the one-minute retry policy.

| Point | Verdict | Outcome |
|---|---|---|
| 1. For a deleted account, a signed event naming the stray subscription was only logged; the cleanup then relied on the list and dropped the record when the approval time ran out | Real. An approved subscription does not end when that time runs out | Fixed. The event's subscription id is saved on the attempt. With an id, the cleanup cancels by id and deletes the record only when Razorpay confirms the subscription has ended |
| 2. A recovered unpaid subscription whose cancellation failed dropped out of the ten-minute round | Real. The attempt was closed before the cancellation was tried | Fixed. The attempt keeps the subscription's id and stays open until Razorpay confirms the cancellation; the round retries by id. A checkout that fails on it saves what it found |
| 3. Saving "Razorpay is being asked" took a second connection from the pool the request already held one of | Real. Enough checkouts at once could wait on each other until the pool timed out | Fixed. That write uses two connections set aside for it (`side_session`). Tested with a pool of one, and with as many checkouts at once as the pool has connections |

### Eighth round (2026-11-27)

Two findings, both real, both in the recovery of a lost checkout.

| Point | Verdict | Outcome |
|---|---|---|
| 1. The cleanup for deleted accounts read an attempt, asked Razorpay, and then deleted the row; an event saving the subscription's id in between was lost with it. An event arriving after the deletion found nothing | Real | Fixed. Nothing is deleted on what was read earlier. At expiry the row is closed by a statement that applies only while it has no id, and kept three days; a late event reopens it. The final delete is conditional in the same way. A known subscription keeps its row until Razorpay confirms it ended |
| 2. A lost subscription found by listing got no cycle dates, so cancelling it in the same request ended the paid plan at once | Real (it needs such a subscription to have been paid, which nothing in the app makes possible, but the code path exists) | Fixed. Adoption copies Razorpay's `current_start` and `current_end`; cancelling keeps the plan until the cycle's end |

### Ninth round (2026-11-27)

One finding. Real, and narrow: it needs an accepted event to wait for the worker until after the record's three days.

| Point | Verdict | Outcome |
|---|---|---|
| The final purge of a deleted account's attempt checked only whether an id had been applied to it, not whether an accepted event naming it was still waiting to be applied | Real | Fixed. The purge skips an attempt while any stored, unapplied event names it (`billing_events.payload`, the subscription's `notes.attempt`). When the worker applies the event, the attempt gets the id and the subscription is cancelled by it |

**Why runs are not pinned to a design revision.** Every mailbox job writes what should be in the mailbox when the job runs. That is deliberate: if a newer design goes live while a run is in progress, writing the older one would be wrong, and the hourly check would only have to replace it. The cost is that a run's counts describe "brought up to date", not "received revision N". A per-mailbox history of each run would make reports exact and is in `later.md`; it would not change what ends up in any mailbox.

## 20. After the review: checks with real accounts, and what changed (2026-11-28)

Done with the owner on a developer machine, with the real Google Workspace test domain and Razorpay test keys. `todo.md` lists what is still left, in order; the README tables hold each result.

**Google's requirements for the restricted scope.** Looked up (section 18, "Google review requirements"). Domain-wide delegation is not an exemption from verification, and a yearly security assessment applies as well; enforcement for this set-up is undocumented. The owner's decision: launch without them, and do them when the first of these happens: a customer asks, Google writes, or about ten paying customers. Until then nothing may say "verified by Google", the sign-in screen stays on `openid email profile`, and production gets a Google Cloud project of its own (created last, before the first customer, because the Client ID customers authorise belongs to its service account). Reported prices for the assessment were about $540 to $720 a year at the assessor Google negotiated a rate with; to be confirmed when it is bought.

**Checks on the Workspace test domain (four mailboxes).**

| Check | Result |
|---|---|
| Gmail returns a stored signature unchanged (`signature-check`) | Yes on all four. The signatures had to be applied again first: those written before the read-back record existed had none, and removal would have left them alone |
| A signature edited by hand, then the person is excluded | Left as it is |
| A signature edited by hand, then "Remove from everyone" | That mailbox listed as left alone, the others emptied |
| Disconnect, then reconnect through the wizard | Works |

**Checks in Razorpay test mode (no webhook: Razorpay cannot reach a developer machine).**

| Check | Result |
|---|---|
| A purchase while two subscriptions from earlier code were still open | Both cancelled at Razorpay before the new one was created |
| A change of seats, paid | The approved subscription was cancelled two seconds before the new one was created |
| A change of seats, started and not paid | The running one was cancelled a second before the unpaid one was created; the plan and its seats stay until the paid time ends, and the page says so |
| A lost checkout (the subscription's row deleted, its attempt reopened) | Found by its attempt id, given its row again, cancelled, attempt closed: on the worker's second round, because Razorpay answered the first with its rate limit |

**What changed in the code.**

- **Confirmations in the app's own dialog.** The four buttons that used the browser's box (exclude a person, "Remove anyway", "Remove from these as well", "Discard changes") open a `<dialog>` in the signed-in layout (`static/js/confirm.js`). Cancel, Escape and a click outside go no further.
- **Clearer pages.** The result of a removal has one fact per line and explains only the labels that appear in its list. The dashboard's notice when disconnected is a short list, the Reconnect button, then the note about the Admin console. The Billing page says how many seats were added since the last monthly bill.
- **Added seats are charged by the day** (the owner's decision, replacing "a full month whatever the day"). The amount is the seat's price for a cycle, divided by the days in the cycle, times the days left of what is paid for; today counts as a whole day, the result is rounded to the currency's smallest unit and is never below Razorpay's minimum charge. If more than one cycle is paid for already, every day left is charged: the test account, paid almost two months ahead with "Charge this now" in Razorpay's dashboard, showed that a flat month would undercharge there. Fewer seats still apply from the renewal, with nothing charged and nothing given back.
- **No switch for seat changes** (the owner's decision). `SEAT_CHANGES_ENABLED` is gone from the code, `render.yaml` and `.env.example`; every paying customer has the form. The reason for the switch was that a cancel-first change had not been seen against real Razorpay; both kinds were seen on this day.
- **Click counting and photos start switched off** (the owner's decisions). A new organisation's links go straight to its own site until the admin switches counting on in Settings, so no customer's email depends on this service being up unless they chose that; organisations that exist keep their setting (revision `0016` changes the default only). A new design shows employees' photos only with the Photo template; with the others the admin ticks the box. The public generator is unchanged: there a person gives their own photo.
- **The wizard's claim is exact** (section 18, "One claim").
- **The legal pages are complete** (2026-11-29, from the owner's answers; `todo.md` lists what was written without legal advice and the promises the pages now make). Refunds: none, except a charge made in error. The owner accepted them as final, so the draft notice is gone. There is a contact page, linked from every footer, and the privacy policy names the hosting region from `HOSTING_REGION`.
- **Pricing for launch** (the owner's decisions of 2026-11-29, after research into what rivals charge; the report is in `reports/`, outside git). ₹99 per seat per month and a free plan for 5 employees stay. The paid plan starts at 5 seats (`plans.min_seats`, checked in `quote`; the Billing form starts there too), with no setup or platform fee, which several rivals charge. A company moving from free to paid pays for every seat. Monthly billing only, India only, no trial period, refunds only for a charge made in error. Left for later: a second plan with the features not built yet, lower rates for large teams, annual billing, other currencies.
- **Razorpay's rate limit is "try again later".** It arrives as a bad request, which was classed as a refusal. The worker's round was unaffected (it tries again either way), but a customer starting a payment would have read "The payment provider refused: Too many requests". It is recognised by its words, because Razorpay's library passes on nothing else.

**Still open.** The Render deployment and its first-deploy checks; Razorpay's webhook, a renewal and the checks above once more on the public address; the launch checklist; signature layout in Outlook and Apple Mail; the support address on Render; screenshots for the Admin console step; the production Google Cloud project; Razorpay live mode.
