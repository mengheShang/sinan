# Development log

Significant mistakes made by the coding agent, and what changed because of them (CLAUDE.md, workflow rule 5). Newest first.

## 2026-12-01: Tests assumed an order the database does not guarantee

- **What happened.** Two database tests passed locally and failed in CI:
  - `test_the_cap_is_enforced_in_the_recheck` (PR #127) expected a particular one of two actions to run first;
  - `test_sync_dismisses_notices_read_in_gmail` (PR #129) picked "the newest" sync audit event.
- **Why.** Each database test runs inside one outer transaction, so `now()`, and with it every `created_at` and `occurred_at`, is the same for all rows the test writes. Sorting by those columns, or by a random UUID after them, gives an order that can differ between runs. The code under test was correct; the tests were not.
- **What changed.** Both tests now check the set of outcomes instead of an order.
- **Rule from now on.** In a database test, never rely on the order of rows written in the same test by time or by ID. Compare sorted values or sets, or look a row up by a field that identifies it. When a new database test checks more than one row, run it several times before pushing.
