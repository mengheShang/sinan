// What Add to calendar confirms (ADR 0021, decision 7). Run with `npm test`.
import assert from "node:assert/strict";
import { test } from "node:test";

import { addBody, readReminders } from "./calendar.ts";

const HASH = "a".repeat(64);

function form(fields) {
  const data = new FormData();
  for (const [name, value] of Object.entries(fields)) {
    data.set(name, value);
  }
  return data;
}

test("confirming sends what the preview showed, not the visible fields", () => {
  // After a "Pick for me" preview the form resets: the select is back on
  // "Pick for me" and the reminders field may be empty
  const sent = addBody(
    form({
      template: "",
      reminders: "",
      shown_template: "deadline",
      shown_reminders: "2880,180",
      payload_hash: HASH,
    }),
  );
  assert.deepEqual(sent, { template: "deadline", reminders: [2880, 180], payload_hash: HASH });
});

test("a preview with no reminders sends none", () => {
  const sent = addBody(form({ shown_template: "exam", shown_reminders: "", payload_hash: HASH }));
  assert.deepEqual(sent, { template: "exam", reminders: [], payload_hash: HASH });
});

test("anything malformed asks to open the dialog again", () => {
  const good = { shown_template: "exam", shown_reminders: "60", payload_hash: HASH };
  assert.equal(addBody(form({ ...good, payload_hash: "short" })), null);
  assert.equal(addBody(form({ ...good, shown_template: "" })), null);
  assert.equal(addBody(form({ ...good, shown_reminders: "soon" })), null);
  assert.equal(addBody(form({})), null);
});

test("reminders are whole minutes", () => {
  assert.deepEqual(readReminders("2880, 180"), [2880, 180]);
  assert.deepEqual(readReminders(""), []);
  assert.equal(readReminders("1.5"), null);
  assert.equal(readReminders("-5"), null);
});
