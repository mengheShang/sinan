"use server";

// Standing grants (ADR 0021, decision 5): only these actions, run by the
// signed-in owner, create or change one. Local database only; the Executor
// later rechecks each action a grant allows before acting.
import { refresh } from "next/cache";
import { redirect } from "next/navigation";
import { apiFetch } from "@/lib/session";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const KINDS = new Set(["mark_read", "label", "archive"]);
const MOVES = new Set(["pause", "resume", "revoke"]);

export type GrantState = { message: string };

async function detail(resp: Response): Promise<string> {
  try {
    const body = (await resp.json()) as { detail?: unknown };
    if (typeof body.detail === "string") {
      return body.detail;
    }
  } catch {
    // Fall through
  }
  return "The grant was not saved. Check the fields and try again.";
}

export async function createGrant(_prev: GrantState, form: FormData): Promise<GrantState> {
  const account = String(form.get("account_id") ?? "");
  const senders = String(form.get("senders") ?? "")
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter((s) => s !== "");
  const kinds = form.getAll("kinds").map(String);
  const label = String(form.get("label") ?? "").trim();
  const days = Number(form.get("days") ?? "");
  if (!UUID.test(account)) {
    return { message: "Choose an account." };
  }
  if (senders.length === 0) {
    return { message: "Give at least one sender address." };
  }
  if (kinds.length === 0 || !kinds.every((k) => KINDS.has(k))) {
    return { message: "Choose at least one action." };
  }
  const body = {
    account_id: account,
    senders,
    kinds,
    days: Number.isInteger(days) ? days : 0,
    label: kinds.includes("label") ? label : null,
  };
  const resp = await apiFetch("/grants", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  if (resp.status === 401) {
    redirect("/login");
  }
  if (!resp.ok) {
    return { message: await detail(resp) };
  }
  refresh();
  return { message: "" };
}

export async function changeGrant(form: FormData): Promise<void> {
  const id = String(form.get("id") ?? "");
  const move = String(form.get("move") ?? "");
  if (!UUID.test(id) || !MOVES.has(move)) {
    throw new Error("Bad grant change");
  }
  const resp = await apiFetch(`/grants/${encodeURIComponent(id)}/${move}`, { method: "POST" });
  if (resp.status === 401) {
    redirect("/login");
  }
  // 409 means it was already revoked, e.g. a double click; the refresh shows its state
  if (!resp.ok && resp.status !== 409) {
    throw new Error(`Grant change failed (${resp.status})`);
  }
  refresh();
}
