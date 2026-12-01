import type { Metadata } from "next";
import Link from "next/link";
import { redirect } from "next/navigation";
import { Suspense } from "react";
import { apiFetch } from "@/lib/session";
import styles from "../accounts/accounts.module.css";
import { changeGrant } from "./actions";
import { type AccountChoice, GrantForm } from "./grant-form";

export const metadata: Metadata = { title: "Grants · Sinan" };

type Grant = {
  id: string;
  account_email: string;
  senders: string[];
  kinds: string[];
  label: string | null;
  cycle_cap: number;
  created_at: string;
  expires_at: string;
  state: "active" | "paused" | "expired" | "revoked";
  paused_reason: string | null;
  succeeded: number;
  pending: number;
};

type Account = { id: string; email: string; write: { status: string } | null };

const KIND_TEXT: Record<string, string> = {
  mark_read: "mark read",
  archive: "archive",
  label: "label",
};

const STATE_TEXT: Record<Grant["state"], string> = {
  active: "Active",
  paused: "Paused",
  expired: "Expired",
  revoked: "Revoked",
};

function day(value: string): string {
  return new Date(value).toISOString().slice(0, 10);
}

function Move({ id, move, label }: { id: string; move: string; label: string }) {
  return (
    <form action={changeGrant}>
      <input type="hidden" name="id" value={id} />
      <input type="hidden" name="move" value={move} />
      <button type="submit">{label}</button>
    </form>
  );
}

function GrantCard({ grant }: { grant: Grant }) {
  const kinds = grant.kinds.map((k) => KIND_TEXT[k] ?? k).join(", ");
  const live = grant.state === "active" || grant.state === "paused";
  return (
    <li className={styles.card}>
      <div className={styles.row}>
        <strong>{STATE_TEXT[grant.state]}</strong>
        <span className={styles.role}>{grant.account_email}</span>
        <span>{kinds}</span>
        {grant.label ? <code>{grant.label}</code> : null}
      </div>
      {grant.state === "paused" && grant.paused_reason === "over_cap" ? (
        <p className={styles.bad}>
          Paused: more than {grant.cycle_cap} emails matched in one sync. Check the senders, then
          resume.
        </p>
      ) : null}
      <dl className={styles.meta}>
        <dt>Senders</dt>
        <dd>{grant.senders.join(", ")}</dd>
        <dt>From</dt>
        <dd>{day(grant.created_at)}</dd>
        <dt>Until</dt>
        <dd>{day(grant.expires_at)}</dd>
        <dt>Done</dt>
        <dd>
          {grant.succeeded} actions, {grant.pending} waiting
        </dd>
      </dl>
      {live ? (
        <div className={styles.row}>
          {grant.state === "active" ? (
            <Move id={grant.id} move="pause" label="Pause" />
          ) : (
            <Move id={grant.id} move="resume" label="Resume" />
          )}
          <Move id={grant.id} move="revoke" label="Revoke (final)" />
        </div>
      ) : null}
    </li>
  );
}

async function Grants() {
  const [grantsResp, accountsResp] = await Promise.all([
    apiFetch("/grants"),
    apiFetch("/accounts"),
  ]);
  if (grantsResp.status === 401 || accountsResp.status === 401) {
    redirect("/login");
  }
  if (!grantsResp.ok || !accountsResp.ok) {
    return <p className={styles.bad}>Could not load grants.</p>;
  }
  const grants: Grant[] = await grantsResp.json();
  const accounts: Account[] = await accountsResp.json();
  const choices: AccountChoice[] = accounts.map((a) => ({
    id: a.id,
    email: a.email,
    actions: a.write !== null && a.write.status !== "needs_reauth" && a.write.status !== "expired",
  }));
  return (
    <>
      <h2>New grant</h2>
      <GrantForm accounts={choices} />
      <h2>Grants</h2>
      {grants.length === 0 ? (
        <p>No grants yet.</p>
      ) : (
        <ul className={styles.list}>
          {grants.map((g) => (
            <GrantCard key={g.id} grant={g} />
          ))}
        </ul>
      )}
    </>
  );
}

export default function GrantsPage() {
  return (
    <main className={styles.main}>
      <p>
        <Link href="/">← Sinan</Link>
      </p>
      <h1>Grants</h1>
      <p>
        A grant lets Sinan mark read, label or archive mail from senders you list, without asking
        each time. Only you create, pause or revoke one, here. Sinan checks each email again right
        before acting.
      </p>
      <Suspense fallback={<p>Loading grants…</p>}>
        <Grants />
      </Suspense>
    </main>
  );
}
