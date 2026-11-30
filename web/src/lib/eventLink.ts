import { publicId } from "./evidenceId";

export function eventSequence(value: string | null): number | undefined {
  if (!value || !/^[1-9]\d*$/.test(value)) return;
  const sequence = Number(value);
  if (Number.isSafeInteger(sequence)) return sequence;
}

export function eventLink(runId: string | null, sequence: number): string | undefined {
  if (!publicId(runId) || !Number.isSafeInteger(sequence) || sequence < 1) return;
  const url = new URL(window.location.href);
  if (url.protocol !== "http:" && url.protocol !== "https:") return;
  url.username = "";
  url.password = "";
  url.search = "";
  url.searchParams.set("run", runId);
  url.searchParams.set("event", String(sequence));
  url.hash = "events";
  return url.href;
}
