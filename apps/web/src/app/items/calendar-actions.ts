"use server";

// Add to calendar (ADR 0021, decision 7; Issue #104). The preview shows
// exactly what will be written; confirming sends its hash back, and the API
// stores an approved proposal only if the event is still exactly that.
import { refresh } from "next/cache";
import { redirect } from "next/navigation";
import { addBody, readReminders } from "@/lib/calendar";
import { apiFetch } from "@/lib/session";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export type CalendarPreview = {
  template: "exam" | "deadline";
  summary: string;
  description: string;
  start: string;
  end: string;
  reminders: number[];
  payload_hash: string;
};

export type CalendarState = {
  preview: CalendarPreview | null;
  message: string;
  added: boolean;
};

async function detail(resp: Response, fallback: string): Promise<string> {
  try {
    const body = (await resp.json()) as { detail?: unknown };
    return typeof body.detail === "string" ? body.detail : fallback;
  } catch {
    return fallback;
  }
}

// "preview" asks for what would be written; "add" confirms exactly that
export async function calendarStep(
  prev: CalendarState,
  form: FormData,
): Promise<CalendarState> {
  const id = String(form.get("id") ?? "");
  const step = String(form.get("step") ?? "");
  const template = String(form.get("template") ?? "");
  const reminders = readReminders(String(form.get("reminders") ?? ""));
  if (!UUID.test(id)) {
    return { ...prev, message: "Nothing to add." };
  }
  if (step === "add") {
    // Exactly what the preview showed, whatever the visible fields hold
    const body = addBody(form);
    if (body === null) {
      return { ...prev, message: "Open the dialog again." };
    }
    const resp = await apiFetch(`/items/${encodeURIComponent(id)}/calendar`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
    if (resp.status === 401) {
      redirect("/login");
    }
    if (!resp.ok) {
      return { ...prev, message: await detail(resp, "Could not add it.") };
    }
    refresh();
    return { preview: null, message: "", added: true };
  }
  if (reminders === null) {
    return { ...prev, message: "Reminders are minutes before the start, like 2880, 180." };
  }
  const query = new URLSearchParams();
  if (template === "exam" || template === "deadline") {
    query.set("template", template);
  }
  for (const minutes of reminders) {
    query.append("reminders", String(minutes));
  }
  const resp = await apiFetch(`/items/${encodeURIComponent(id)}/calendar?${query.toString()}`);
  if (resp.status === 401) {
    redirect("/login");
  }
  if (!resp.ok) {
    return { preview: null, message: await detail(resp, "Could not prepare the event."), added: false };
  }
  const preview = (await resp.json()) as CalendarPreview;
  return { preview, message: "", added: false };
}

// The Sinan calendar ID on the Accounts page
export async function saveCalendarId(form: FormData): Promise<void> {
  const id = String(form.get("id") ?? "");
  const value = String(form.get("calendar_id") ?? "").trim();
  if (!UUID.test(id)) {
    redirect("/accounts?oauth=error");
  }
  const resp = await apiFetch(`/accounts/${encodeURIComponent(id)}/calendar-id`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ calendar_id: value || null }),
  });
  if (resp.status === 401) {
    redirect("/login");
  }
  redirect(resp.ok ? "/accounts?oauth=calendar_id_saved" : "/accounts?oauth=calendar_id_bad");
}
