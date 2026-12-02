// What the Add to calendar dialog sends (ADR 0021, decision 7). Pure, so
// `npm test` can check it without a server.

const HASH = /^[0-9a-f]{64}$/;

export type AddBody = {
  template: "exam" | "deadline";
  reminders: number[];
  payload_hash: string;
};

// "2880, 180" -> [2880, 180]; null when a part is not a whole minute count
export function readReminders(text: string): number[] | null {
  const parts = text
    .split(/[\s,]+/)
    .map((p) => p.trim())
    .filter((p) => p !== "");
  const found = parts.map(Number);
  if (found.some((n) => !Number.isInteger(n) || n < 0)) {
    return null;
  }
  return found;
}

// Confirming sends exactly what the preview showed, from its hidden fields.
// The visible fields may hold something else (React resets the form after
// each step); the API rebuilds the event from these and checks the hash.
export function addBody(form: FormData): AddBody | null {
  const hash = String(form.get("payload_hash") ?? "");
  const template = String(form.get("shown_template") ?? "");
  const reminders = readReminders(String(form.get("shown_reminders") ?? ""));
  if (!HASH.test(hash) || reminders === null) {
    return null;
  }
  if (template !== "exam" && template !== "deadline") {
    return null;
  }
  return { template, reminders, payload_hash: hash };
}
