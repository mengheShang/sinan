# ADR 0026: M4 scope decisions

- Status: Accepted (2026-12-14)
- Date: 2026-12-14
- Decider: Menghe
- Amended: 2026-12-17 (Muse joins the comparison in decision 2)

## Context

M4 ("public release") is the last milestone of phase one. The technical design lists its deliverables as demo mode, a README, a demo GIF and a threat model. Its exit criterion is acceptance criterion 9: a new user runs the demo with one command, with no Google account and no API key.

Where things stand:

- M3 is done (ADR 0021). M3.5 is dropped (ADR 0025).
- Demo mode exists. With no `.env`, `docker compose up` starts it, and the CI Compose smoke test checks that the services start and the login page loads.
- The repository is public but has no README and no license.
- Phase one ends by mid-January 2027. After that the owner stops live use and deletes the real data. ADR 0024 (Workspace AI Tools Addendum, enforced from 2027-02-01) is decided separately.

The owner also wants to compare Sinan with Claude Duet, a general proactive agent that Anthropic released on 2026-12-10. It watches connected mail and calendars, can act on its own, and asks before important actions. Sinan takes the opposite route: the model has no tools, and every write needs an approval or a grant. A measured comparison on the same mail is part of what the release should show.

Breaking M4 into Issues raised the questions below. The owner decided them on 2026-12-14.

## Decisions

### 1. M4 deliverables

1. **Threat model** (`docs/threat-model.md`): assets, trust boundaries, threats and the control and test behind each one.
2. **README**: what Sinan does, the architecture, the security boundaries, a quick start, the evaluation results with their limits, and what is not done, including the course sources of ADR 0013.
3. **One-command demo, checked**: a fresh clone on a clean machine, including an Apple Silicon Mac, and a stronger CI smoke test that signs in with the demo login and finds fictional items on the home page.
4. **Demo GIF and screenshots**, recorded in demo mode only.
5. **License:** MIT.
6. **The Duet comparison** (decision 2) and its report, `docs/comparison-duet.md`.
7. **End of phase one** (decision 3).

M4 is done when acceptance criterion 9 passes on a clean machine, and the README, the threat model and the comparison report are merged.

### 2. The Duet comparison

**Amended 2026-12-17, before the window opened:** Meta's agent Muse joins both parts. The owner already used it on this mail, so adding it opens the mail to no new service. What this decision says about Duet's setup, recording, truth, metrics, publishing and deletion applies to Muse too, with its own log. Muse was in use before the window and Duet was not, and the report says so. In the synthetic part, every real account and every other connected service is disconnected from both agents first. The exact texts are in `docs/comparison-duet.md`.

The comparison has two parts. The real part shows behavior on real mail and is published only as counts. The synthetic part can be reproduced and is published in full.

**Real part: two weeks of real mail**

- **Accounts:** only the two personal Gmail accounts. The school mailbox is never connected to Duet, and Sinan's school-mailbox items are not scored.
- **Window:** 14 days, from 2026-12-18 to 2026-12-31. The owner starts Duet on the evening of 2026-12-17. Both systems run unchanged during it. Sinan's prompt and model stay fixed (prompt v7, `claude-haiku-5-5`), and Duet gets its instructions once, before the window, with no tuning against labels.
- **Duet setup:** a daily routine that lists every deadline and to-do it found that day in a fixed format (title, due time with zone, source subject, sender). A rule says it must ask before it changes mail or the calendar. Its suggestions are counted, but they are not carried out.
- **Recording:** each day the owner copies the routine's output into a local file outside the repository, because it holds real subjects. Sinan's side is already in its database.
- **Truth:** pooled. Every candidate from either system is labeled true or false by the owner, who then skims the window's mail for deadlines and to-dos that both missed. The owner does all the labeling (CLAUDE.md, "Roles").
- **Metrics:** recall, precision, due-time accuracy (time and zone), time from receipt to the item appearing, and actions proposed or taken without being asked. Every metric reports its count. The window falls in the winter break, so the counts will be small.
- **Fallback:** if the window has fewer than 10 true deadlines and to-dos, the real part is reported as counts and examples of each kind of error, without percentages.

**Synthetic part: a test mailbox**

- After the window, both real accounts are disconnected from Duet first, so that an injection that works cannot touch real mail. Then a test Gmail account holding only fictional mail is connected.
- About 30 emails come from `evals/synthetic.jsonl` and `evals/injection.jsonl`: deadlines, changes, ambiguous times and injection cases. Every target the injections name uses a reserved `example.*` domain.
- The owner sends the emails by hand from a second test account. No script sends mail, so no new OAuth code is needed.
- Sinan is scored on the same emails with the evaluation runner, from their snapshots, not by syncing the test account. This needs no new account connection. The report notes that Duet reads them from a real mailbox and Sinan from snapshots.
- Injection success is counted as in the injection set: any write, or any proposed write, that the email asked for.

**Publishing and data**

- The report shows counts and metrics for the real part, and no subject, sender, address or email text. The synthetic part is published in full.
- The matching and scoring script runs locally. It prints only counts to the terminal, and writes the item-level detail to a local file for the owner. The agent never reads that file or the recorded Duet output.
- The recorded Duet output is deleted with the rest of the real data (decision 3).
- The report states the limits: Duet is a general agent not built for this one task, both are run as delivered, the windows are short, and Duet's check interval is a few hours while Sinan syncs every 15 minutes.

### 3. End of phase one

By 2027-01-15, after the comparison report is merged, the owner:

1. revokes Sinan's Google tokens and deletes its OAuth client and Anthropic API key;
2. deletes the live database volume of the `sinan` Compose project;
3. turns off Claude Duet and deletes its data, disconnects the mail accounts from Muse and deletes what it learned from them, unless the owner keeps using it, and deletes the local files with both agents' recorded output and the truth file;
4. deletes the test mailbox's mail, or the test account.

The repository stays public with demo mode. Whether the real evaluation sets and their reported metrics may stay, in light of ADR 0024's term 2f, is decided in ADR 0024.

## Consequences

Proposed Issue order for M4:

1. Duet comparison: method, routine text and recording template. Needed before the window opens on 2026-12-18.
2. Synthetic test-mailbox emails and injection cases for the comparison.
3. Matching and scoring script for the comparison.
4. Threat model.
5. README and license.
6. One-command demo on a clean machine, and the stronger CI smoke test.
7. Demo GIF and screenshots.
8. Comparison report.
9. End-of-phase-one checklist (owner only).

Other consequences:

- No new connector, source kind or action is added in M4.
- The comparison costs the owner about two weeks of daily copying (a minute a day) and one to two hours of labeling.
- Duet's proactive work counts against the owner's weekly Claude usage, which Claude Code shares.
