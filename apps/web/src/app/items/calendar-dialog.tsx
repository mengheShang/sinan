"use client";

// Add to calendar (ADR 0021, decision 7). Step one shows exactly what will
// be written: title, course, start, end and reminders. Confirming is the
// one-time approval; the Executor then writes it to the Sinan calendar only.
import { useActionState } from "react";
import { localTime } from "@/lib/format";
import styles from "../digest.module.css";
import { type CalendarState, calendarStep } from "./calendar-actions";

const START: CalendarState = { preview: null, message: "", added: false };

function minutesText(minutes: number): string {
  if (minutes % 1440 === 0) {
    const days = minutes / 1440;
    return `${days} ${days === 1 ? "day" : "days"} before`;
  }
  if (minutes % 60 === 0) {
    const hours = minutes / 60;
    return `${hours} ${hours === 1 ? "hour" : "hours"} before`;
  }
  return `${minutes} minutes before`;
}

export function CalendarDialog({ id, zone }: { id: string; zone: string }) {
  const [state, action, pending] = useActionState(calendarStep, START);
  if (state.added) {
    return <span className={styles.closed}>Adding to the calendar…</span>;
  }
  const preview = state.preview;
  return (
    <details className={styles.dueForm}>
      <summary>Add to calendar</summary>
      <form action={action}>
        <input type="hidden" name="id" value={id} readOnly />
        <label>
          Template{" "}
          {/* A field applies defaultValue only when it mounts, so the keys
              remount the fields with what the preview picked */}
          <select
            key={preview ? `${preview.template}:${preview.payload_hash}` : "start"}
            name="template"
            defaultValue={preview?.template ?? ""}
          >
            <option value="">Pick for me</option>
            <option value="deadline">Deadline: 30 minutes</option>
            <option value="exam">Exam: 2 hours</option>
          </select>
        </label>
        <label>
          Reminders (minutes before){" "}
          <input
            key={preview ? preview.payload_hash : "start"}
            name="reminders"
            defaultValue={preview ? preview.reminders.join(", ") : ""}
            placeholder="template's"
          />
        </label>
        <button type="submit" name="step" value="preview" disabled={pending}>
          {preview ? "Update preview" : "Preview"}
        </button>
        {preview ? (
          <>
            <input type="hidden" name="payload_hash" value={preview.payload_hash} readOnly />
            {/* "Add this event" confirms exactly what the preview shows, not
                whatever the fields hold after the form resets */}
            <input type="hidden" name="shown_template" value={preview.template} readOnly />
            <input
              type="hidden"
              name="shown_reminders"
              value={preview.reminders.join(",")}
              readOnly
            />
            <button type="submit" name="step" value="add" disabled={pending}>
              Add this event
            </button>
          </>
        ) : null}
      </form>
      {preview ? (
        <dl className={styles.suggested}>
          <dt>Title</dt>
          <dd>{preview.summary}</dd>
          <dt>When</dt>
          <dd>
            {localTime(preview.start, zone)} to {localTime(preview.end, zone)}
          </dd>
          <dt>Reminders</dt>
          <dd>
            {preview.reminders.length === 0
              ? "none"
              : preview.reminders.map(minutesText).join(", ")}{" "}
            (pop-up)
          </dd>
          <dt>Notes</dt>
          <dd>{preview.description}</dd>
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
