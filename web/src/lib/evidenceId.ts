const privateLabel = /(?:sk-|gh[pousr]_|github_pat_|akia[0-9a-z]{16}|aiza[0-9a-z_-]{35}|xox[baprs]-|api[ _-]?key|authorization|bearer|password|secret|token[ :=_-])/i;

/** Short identifiers suitable for evidence views; exclude free text and credential-shaped strings. */
export function publicId(id: unknown): id is string {
  return typeof id === "string" && /^[\p{L}\p{N}_.-]{1,96}$/u.test(id) && !privateLabel.test(id);
}

export function publicActor(value: unknown): string | undefined {
  if (typeof value === "string" && value.length <= 128 && value.split(":").every(publicId)) return value;
}

/** Keep short swimlane summaries that read as plain text. */
export function publicEvidenceSummary(value: unknown): string | undefined {
  if (typeof value !== "string" || privateLabel.test(value) || /www\.|[a-z\d_-]{24,}/i.test(value)) return;
  const summary = value.trim();
  if (/^[\p{L}\p{N} .,!?()[\]_'*，。！？、（）“”‘’\-]{1,180}$/u.test(summary)) return summary;
}
