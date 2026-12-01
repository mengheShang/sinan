"use server";

// Undo of one automatic action (Issue #103). It only asks for an undo; the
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
