# ADR 0024: Respond to the Workspace AI Tools Addendum

- Status: Proposed
- Date: 2026-12-02
- Decider: Menghe
- Related: ADR 0003 (read-only OAuth), ADR 0010 (sender trust), ADR 0021 (action layer)

## Context

On 2026-11-24 Google told the owner that the Google Cloud project behind Sinan is affected by new Workspace API terms. Two things changed:

- **Usage tiers.** Gmail, Drive and Calendar APIs get a free Standard tier with published quotas and a paid Scaled tier. Sinan's use (one owner, a sync every 15 minutes, writes only after approval) is far below any quota, so the Standard tier is enough and nothing needs to change for it.
- **The Workspace AI Tools Addendum** (workspace.google.com/terms/ai-tools, last modified 2026-11-24). Google says technical enforcement starts on 2027-02-01.

This ADR covers the Addendum. It was read on 2026-12-02, together with the Gmail and Calendar MCP references and the MCP approval guide on developers.google.com. Google may change these pages; check them again before deciding.

### What the Addendum says, in short

- A **GWS Access Tool** is any AI agent, AI harness, software, application, AI model, or service employing an AI model that can obtain user data through a Workspace API or another access point.
- **Term 1:** an Access Tool that is, or is driven by, an AI agent, an AI harness, or an AI model or a service employing one, must use a Google MCP server. It may not be built to avoid being classified as an Access Tool.
- **Term 2** forbids, among others:
  - (a) processing user data for anything other than active, user-authorized tasks;
  - (b, c) keeping "Google Technical Information" longer than 30 days, or using it for anything else. This is information derived from API access, such as indexes, profiles, findings and failure patterns. It excludes user data;
  - (d) keeping user data or Google Technical Information after the tool is disconnected or its access is revoked;
  - (e) scraping or probing beyond what a user-authorized task needs;
  - (f) using user data for training, fine-tuning or building evaluation datasets.
- **Term 3:** Google may restrict or suspend access if it believes a tool breaks Term 2.

### Does it apply to Sinan?

Sinan's design keeps the model away from Google: deterministic code in the Worker and Executor calls the Gmail and Calendar REST APIs. The model gets email text and returns JSON, with no tools (CLAUDE.md, rule 3). But Sinan as a whole is a service employing an AI model that obtains Gmail data, and Term 1 forbids arranging a tool to escape the classification. **Read literally, Term 1 applies to Sinan.** This is the agent's reading, not legal advice. Only Google can say for sure.

Term 2 applies whichever way Term 1 is read. Against today's code:

| Term | Sinan today |
| --- | --- |
| 2a, tasks the user authorized | Met: Sinan processes the owner's mail for the owner's own tasks. |
| 2b, 2c, technical information for at most 30 days | Probably met. The audit log keeps provider error codes, and sync state keeps a Gmail history ID. Whether these count is unclear; both could be pruned. |
| 2d, nothing kept after disconnecting | **Not met.** Sinan has no way to disconnect an account and remove its data. Revoking access at Google leaves messages, items, evidence and audit rows in Postgres. |
| 2e, no scraping | Met: the Worker reads only new mail (history API) and a bounded backfill. |
| 2f, no training or eval sets from user data | **Not met.** The synthetic and injection sets in `evals/` are fictional, but the development and test sets (ADR 0009) are sampled from the owner's real mail and stored, with a snapshot of each email, in `eval_labels`. The model comparison (`docs/model-comparison.md`) was run on them. That is evaluation dataset building from user data. |

### What the Google MCP servers offer (as documented on 2026-12-02)

| Sinan needs | Today (REST) | Gmail or Calendar MCP |
| --- | --- | --- |
| Incremental sync | `users.history.list` from a stored history ID | No history tool. `search_threads` with a query (`after:`), at most 50 threads a page. |
| Full message with headers | `messages.get?format=full` | `get_message` returns subject, sender, recipients, date, labels and body, but **no other headers**. `RAW` gives the MIME source only for simple messages without attachments or invites. |
| `Authentication-Results` (sender trust, ADR 0010; grant facts, ADR 0021) | From headers | **Not available** for most mail. |
| `List-Unsubscribe`, `Precedence` (bulk rule, prefilter, one-click unsubscribe) | From headers | **Not available** for most mail. |
| Mark read, archive, labels | `messages.modify` | `update_message_labels` and `label_message`. Needs a modify scope. |
| Create a calendar event with Sinan's ID (idempotency, ADR 0021) | `events.insert` with `id` | `create_event` takes **no event ID**. A retry cannot find its own event by ID. |
| Delete an event (Undo) | `events.delete` | `delete_event`, on `/mcp/v1` only. |
| Unattended calls | Plain OAuth tokens | The OAuth client must be marked for AI agents. Calls may return an approval request at any time, decided by Google's policy. Reading mail from outside the owner's organization asks for approval by default unless the owner always allows it. Saved approvals expire after 90 days. `/mcp/v1self` avoids prompts but returns only what needs no approval. |

## Options

### A. Move all Google access to the MCP servers

The Worker and Executor become MCP clients. The model still has no tools, so the security boundary stays the same.

- Complies with Term 1 under any reading.
- **Loses features that rest on headers:**
  - sender trust (ADR 0010), which grants depend on;
  - the bulk rule (ADR 0021, rule B);
  - one-click unsubscribe (Issue #106).

  Each would need a new design, or be dropped, unless Google adds header access.
- Loses the calendar event ID, so the create path needs a search-before-create step to stay idempotent.
- Needs an approval flow in the dashboard for Google's prompts, and a renewal every 90 days.
- The read and write token split (ADR 0003) has to be rechecked against MCP scopes.
- Large: most of `app/providers/` and the sync loop.

### B. Keep the REST APIs, and record the reading and the risk

- Nothing breaks.
- Risk: if Google classes Sinan as an Access Tool after 2027-02-01, it may restrict or suspend the project's API access (Term 3). Sinan would stop syncing until migrated.
- The owner can lower the risk by asking Google whether an application whose model never calls the APIs falls under Term 1.

### C. Use MCP where it is enough, and REST for the rest

- MCP for reading bodies, labels and calendar writes; REST for history and headers.
- Does not comply: Sinan would still be an Access Tool calling REST APIs. It costs most of A and removes little of B's risk. Not recommended.

### Independent of A, B or C: meet Term 2

- **2d:** add "Disconnect and delete" for an account. It revokes the tokens at Google and deletes the account's messages, extraction runs, items, evidence, proposals, actions and their audit rows. A design decision with a migration, so it needs its own Issue.
- **2b, 2c:** prune provider error details and other technical records after 30 days, or document why they are not Google Technical Information.
- **2f:** stop building evaluation sets from real mail. The owner decides what happens to the existing development and test sets in `eval_labels`: delete them, or keep only labels with no email content. Future evaluation then uses the synthetic and injection sets, and new synthetic cases written to cover what the real sets taught. This changes ADR 0009 and needs its own Issue.

## Agent's recommendation (for the owner to decide)

1. **Now:** B, plus the Term 2 work. Open Issues for Disconnect and delete (2d) and for the real-mail evaluation sets (2f), which are needed in every case.
2. **Before 2027-01-15:** the owner asks Google whether Term 1 covers an application whose model has no API access. The owner also checks whether the MCP servers have gained header or history access. A small spike with the owner's own token can confirm `tools/list` and the approval behavior.
3. **Decide by 2027-01-15** between keeping B and starting A. A would need at least a week of work and reworked trust and unsubscribe designs before 2027-02-01.

## Decision

Pending the owner's decision.
