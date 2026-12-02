"use server";

// Undo of one automatic action (Issue #103), and the owner's answer for a
// calendar add Sinan could not confirm. Undo only asks for an undo; the
// Executor rechecks and runs it, usually within seconds.
import { refresh } from "next/cache";
import { redirect } from "next/navigation";
import { apiFetch } from "@/lib/session";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export async function undoAction(form: FormData): Promise<void> {
  const id = String(form.get("id") ?? "");
  if (!UUID.test(id)) {
    throw new Error("Bad action");
  }
  const resp = await apiFetch(`/actions/${encodeURIComponent(id)}/undo`, { method: "POST" });
  if (resp.status === 401) {
    redirect("/login");
  }
  // 409: already undone or not undoable; the refresh shows its real state
  if (!resp.ok && resp.status !== 409) {
    throw new Error(`Undo failed (${resp.status})`);
  }
  refresh();
}

// The owner's answer for a calendar add Sinan could not confirm (Issue
// #140): the event is in Google Calendar, or it is not.
export async function settleAction(form: FormData): Promise<void> {
  const id = String(form.get("id") ?? "");
  const answer = String(form.get("present") ?? "");
  if (!UUID.test(id) || (answer !== "yes" && answer !== "no")) {
    throw new Error("Bad action");
  }
  const resp = await apiFetch(`/actions/${encodeURIComponent(id)}/settle`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ present: answer === "yes" }),
  });
  if (resp.status === 401) {
    redirect("/login");
  }
  // 409: already answered; the refresh shows its real state
  if (!resp.ok && resp.status !== 409) {
    throw new Error(`Could not record the answer (${resp.status})`);
  }
  refresh();
}
