"use server";

// Unsubscribe from a notice's sender (ADR 0021, decision 8; Issue #106). The
// preview shows the sender, the signing domain and the URL; confirming sends
// its hash back, and the API stores an approved proposal only if the request
// is still exactly that. The Executor sends it.
import { refresh } from "next/cache";
import { redirect } from "next/navigation";
import { apiFetch } from "@/lib/session";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const HASH = /^[0-9a-f]{64}$/;

export type UnsubscribeOffer = {
  sender: string;
  domain: string;
  url: string;
  expires_in_days: number;
  payload_hash: string;
};

export type UnsubscribeState = {
  offer: UnsubscribeOffer | null;
  message: string;
  requested: boolean;
};

async function detail(resp: Response, fallback: string): Promise<string> {
  try {
    const body = (await resp.json()) as { detail?: unknown };
    return typeof body.detail === "string" ? body.detail : fallback;
  } catch {
    return fallback;
  }
}

// "preview" asks what would be sent; "confirm" approves exactly that
export async function unsubscribeStep(
  prev: UnsubscribeState,
  form: FormData,
): Promise<UnsubscribeState> {
  const id = String(form.get("id") ?? "");
  const step = String(form.get("step") ?? "");
  if (!UUID.test(id)) {
    return { ...prev, message: "Nothing to unsubscribe from." };
  }
  const path = `/items/${encodeURIComponent(id)}/unsubscribe`;
  if (step === "confirm") {
    const hash = String(form.get("payload_hash") ?? "");
    if (!HASH.test(hash)) {
      return { ...prev, message: "Open the dialog again." };
    }
    const resp = await apiFetch(path, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ payload_hash: hash }),
    });
    if (resp.status === 401) {
      redirect("/login");
    }
    if (!resp.ok) {
      return { ...prev, message: await detail(resp, "Could not unsubscribe.") };
    }
    refresh();
    return { offer: null, message: "", requested: true };
  }
  const resp = await apiFetch(path);
  if (resp.status === 401) {
    redirect("/login");
  }
  if (!resp.ok) {
    return { offer: null, message: await detail(resp, "Could not prepare it."), requested: false };
  }
  const offer = (await resp.json()) as UnsubscribeOffer;
  return { offer, message: "", requested: false };
}
