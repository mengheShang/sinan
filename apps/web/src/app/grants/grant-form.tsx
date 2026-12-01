"use client";

// The form that creates a standing grant (ADR 0021, decision 5)
import { useActionState } from "react";
import styles from "../accounts/accounts.module.css";
import { createGrant, type GrantState } from "./actions";

const START: GrantState = { message: "" };

export type AccountChoice = { id: string; email: string; actions: boolean };

export function GrantForm({ accounts }: { accounts: AccountChoice[] }) {
  const [state, action, pending] = useActionState(createGrant, START);
  const usable = accounts.filter((a) => a.actions);
  if (usable.length === 0) {
    return (
      <p>
        No account has actions enabled. Use Enable actions on the Accounts page first.
      </p>
    );
  }
  return (
    <form action={action} className={styles.card}>
      <label>
        Account{" "}
        <select name="account_id" defaultValue={usable[0].id}>
          {usable.map((a) => (
            <option key={a.id} value={a.id}>
              {a.email}
            </option>
          ))}
        </select>
      </label>
      <label>
        Exact sender addresses, one per line (no domains)
        <textarea name="senders" rows={3} required placeholder="news@lists.example.org" />
      </label>
      <fieldset className={styles.row}>
        <legend>Actions</legend>
        <label>
          <input type="checkbox" name="kinds" value="mark_read" /> Mark read
        </label>
        <label>
          <input type="checkbox" name="kinds" value="archive" /> Archive
        </label>
        <label>
          <input type="checkbox" name="kinds" value="label" /> Label
        </label>
        <label>
          Label name <input name="label" placeholder="Sinan/Newsletters" />
        </label>
      </fieldset>
      <label>
        Lasts <input type="number" name="days" min={1} max={90} defaultValue={30} /> days (at
        most 90)
      </label>
      <p>
        Acts only on mail that arrives from now on, and never on an email that gave Sinan a
        deadline, to-do or notice. At most 20 actions per sync; more pauses the grant.
      </p>
      <button type="submit" disabled={pending}>
        Create grant
      </button>
      {state.message ? (
        <p role="status" className={styles.bad}>
          {state.message}
        </p>
      ) : null}
    </form>
  );
}
