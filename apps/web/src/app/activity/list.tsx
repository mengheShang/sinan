// The home page's "Sinan did this" list (ADR 0022, decision 2; Issue #103):
// every automatic action of the last 7 days, with one-click undo.
import Link from "next/link";
import { localTime } from "@/lib/format";
import styles from "../digest.module.css";
import { settleAction, undoAction } from "./actions";

export type ActivityAction = {
  id: string;
  kind: string;
  status: "succeeded" | "failed" | "needs_confirmation";
  error: string | null;
  source: "grant" | "notice" | "proposal";
  grant_senders: string[];
  grant_label: string | null;
  subject: string | null;
  sender: string | null;
  at: string;
  undo_status: string | null;
  can_undo: boolean;
  can_settle: boolean;
};

export type PausedGrant = {
  id: string;
  senders: string[];
  paused_at: string;
  reason: string;
};

export type Activity = { actions: ActivityAction[]; paused_grants: PausedGrant[] };

const DID: Record<string, string> = {
  mark_read: "Marked read",
  mark_unread: "Marked unread",
  archive: "Archived",
  unarchive: "Moved back to the inbox",
  label_add: "Labelled",
  label_remove: "Removed the label",
  calendar_create: "Added to the calendar",
  calendar_update: "Updated the calendar event",
  calendar_delete: "Removed the calendar event",
  unsubscribe: "Unsubscribed",
};

const UNDO_TEXT: Record<string, string> = {
  pending: "Undo waiting",
  running: "Undoing",
  succeeded: "Undone",
  failed: "Undo failed",
  needs_confirmation: "Undo needs checking",
  refused: "Undo refused",
};

function why(action: ActivityAction): string {
  if (action.source === "grant") {
    return `grant for ${action.grant_senders.join(", ")}`;
  }
  if (action.source === "notice") {
    return "you dismissed its notice";
  }
  return "you approved it";
}

// Issue #140: the owner checks Google Calendar and answers
function SettleForm({ action }: { action: ActivityAction }) {
  return (
    <div className={styles.flag}>
      Sinan could not confirm this event ({action.error ?? "unknown"}). Is it in Google Calendar?{" "}
      <form action={settleAction}>
        <input type="hidden" name="id" value={action.id} />
        <button type="submit" name="present" value="yes">
          It&apos;s there
        </button>{" "}
        <button type="submit" name="present" value="no">
          It&apos;s not there
        </button>
      </form>
    </div>
  );
}

function Outcome({ action }: { action: ActivityAction }) {
  if (action.status === "failed" && action.error === "owner_not_found") {
    return <span className={styles.closed}>Not in the calendar, you said; you can add it again</span>;
  }
  if (action.status === "failed") {
    return <span className={styles.flag}>Failed: {action.error ?? "unknown error"}</span>;
  }
  if (action.can_settle) {
    return <SettleForm action={action} />;
  }
  if (action.status === "needs_confirmation") {
    const where = action.kind.startsWith("calendar_") ? "Google Calendar" : "Gmail";
    return (
      <span className={styles.flag}>
        Check it in {where}: Sinan could not confirm the result ({action.error ?? "unknown"})
      </span>
    );
  }
  if (action.undo_status) {
    return <span className={styles.closed}>{UNDO_TEXT[action.undo_status] ?? action.undo_status}</span>;
  }
  if (action.can_undo) {
    return (
      <form action={undoAction}>
        <input type="hidden" name="id" value={action.id} />
        <button type="submit">Undo</button>
      </form>
    );
  }
  return null;
}

function ActionLine({ action, zone }: { action: ActivityAction; zone: string }) {
  const label = action.kind === "label_add" && action.grant_label ? ` ${action.grant_label}` : "";
  return (
    <li className={styles.notice}>
      <strong>
        {DID[action.kind] ?? action.kind}
        {label}
      </strong>
      <span>{action.subject ?? "(no subject)"}</span>
      {action.sender ? <span className={styles.muted}>{action.sender}</span> : null}
      <span className={styles.muted}>
        {localTime(action.at, zone)} · {why(action)}
      </span>
      <Outcome action={action} />
    </li>
  );
}

export function ActivityList({ activity, zone }: { activity: Activity | "error"; zone: string }) {
  if (activity === "error") {
    return <p className={styles.bad}>Could not load what Sinan did.</p>;
  }
  const { actions, paused_grants: paused } = activity;
  return (
    <section className={styles.section}>
      <h2>
        Sinan did this <span className={styles.count}>{actions.length}</span>
      </h2>
      {paused.map((g) => (
        <p key={g.id} role="status" className={styles.bad}>
          {g.reason === "over_cap"
            ? `A grant for ${g.senders.join(", ")} was paused: too many emails matched at once.`
            : `The grant for ${g.senders.join(", ")} is paused.`}{" "}
          <Link href="/grants">Check it on the Grants page</Link>
        </p>
      ))}
      {actions.length === 0 ? (
        <p className={styles.empty}>Nothing in the last 7 days.</p>
      ) : (
        <ul className={styles.notices}>
          {actions.map((a) => (
            <ActionLine key={a.id} action={a} zone={zone} />
          ))}
        </ul>
      )}
    </section>
  );
}
