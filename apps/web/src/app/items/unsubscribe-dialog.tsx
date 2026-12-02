"use client";

// Unsubscribe (ADR 0021, decision 8). Step one shows exactly what will be
// sent: one request to this URL, signed by this domain, for this sender.
// Confirming is the one-time approval; the Executor checks the email again
// and sends it once. There is no undo.
import { useActionState } from "react";
import styles from "../digest.module.css";
import { type UnsubscribeState, unsubscribeStep } from "./unsubscribe-actions";

const START: UnsubscribeState = { offer: null, message: "", requested: false };

export function UnsubscribeDialog({ id }: { id: string }) {
  const [state, action, pending] = useActionState(unsubscribeStep, START);
  if (state.requested) {
    return <span className={styles.closed}>Unsubscribing…</span>;
  }
  const offer = state.offer;
  return (
    <details className={styles.dueForm}>
      <summary>Unsubscribe</summary>
      <form action={action}>
        <input type="hidden" name="id" value={id} readOnly />
        {offer ? (
          <>
            <input type="hidden" name="payload_hash" value={offer.payload_hash} readOnly />
            <button type="submit" name="step" value="confirm" disabled={pending}>
              Unsubscribe from this sender
            </button>
          </>
        ) : (
          <button type="submit" name="step" value="preview" disabled={pending}>
            Show what will be sent
          </button>
        )}
      </form>
      {offer ? (
        <dl className={styles.suggested}>
          <dt>Sender</dt>
          <dd>{offer.sender}</dd>
          <dt>Signed by</dt>
          <dd>{offer.domain}</dd>
          <dt>Request</dt>
          <dd>One POST to {offer.url}</dd>
          <dt>Note</dt>
          <dd>
            This cannot be undone. If Sinan has not sent it within {offer.expires_in_days}{" "}
            {offer.expires_in_days === 1 ? "day" : "days"}, it lapses.
          </dd>
        </dl>
      ) : null}
      {state.message ? (
        <p role="status" className={styles.bad}>
          {state.message}
        </p>
      ) : null}
    </details>
  );
}
