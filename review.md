# FooterPilot V1: Code review complete

**Reviewed:** 2026-11-27, through Round 9. **Verdict:** All findings from this code review are resolved. FooterPilot is ready for supervised staging. Live billing still depends on the launch checks below. The one-minute retry policy is unchanged.

**Independent validation:** 230 billing and offboarding tests passed in Round 8, and five targeted orphan-cleanup regression tests passed in Round 9, all on disposable PostgreSQL 17. Ruff passed for the changed Python files, and Alembic remains at `0015`. The reported full 1,069-test suite was not independently rerun. No dev database or real provider was touched.

## Verified fixes

- **A webhook processed during the expiry lookup no longer gets overwritten.** [Cleanup](./app/services/billing.py#L803) conditionally marks unmatched attempts closed and conditionally purges them after three more days. The [race test](./tests/test_billing.py#L3108) delivers a signed event while the lookup is in flight. Separate tests confirm a late event can reopen a retained record, and a known subscription stays on record until Razorpay confirms it ended.
- **Cancellation preserves the paid cycle for a newly recovered active subscription.** [Listing-based adoption](./app/services/billing.py#L602) now copies Razorpay's cycle dates. The [regression test](./tests/test_billing.py#L3205) verifies that cancellation in the same request preserves both the paid-through date and the paid seat count.

- **Queued-webhook cleanup gap closed (FP-05).** The [final purge](./app/services/billing.py#L859) preserves a detached checkout record while a matching stored webhook is pending, even past the three-day cutoff. The [Round 9 regression test](./tests/test_billing.py#L3210) confirms that unrelated events do not block cleanup and that processing the matching event lets the worker cancel the subscription and remove the record.

## Before taking payment

- [ ] In Razorpay test mode, verify recovery by attempt ID, webhook delivery, cancellation, renewal, and paid and abandoned cancel-first seat changes. Keep `SEAT_CHANGES_ENABLED=false` outside the controlled test.
- [ ] In a disposable Workspace, run the read-only [Gmail signature check](./app/cli.py#L103) and verify removal preserves a manually edited signature.
- [ ] Verify the [Render deployment](./render.yaml), first [GitHub CI run](./.github/workflows/ci.yml), and Google's verification and security-assessment requirements for the [restricted Gmail settings scope](https://developers.google.com/workspace/gmail/api/auth/scopes).