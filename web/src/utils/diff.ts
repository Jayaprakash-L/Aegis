import type { DiagnosisEdit } from "../api";

export interface DiffLine {
  kind: "add" | "del" | "ctx" | "hdr";
  text: string;
}

export interface DiffGroup {
  path: string;
  lines: DiffLine[];
}

export function isTestPath(path: string): boolean {
  const lower = path.toLowerCase();
  return (
    lower.includes("/tests/") ||
    lower.startsWith("tests/") ||
    lower.includes("test_") ||
    lower.includes("_test.") ||
    lower.includes(".test.") ||
    lower.includes(".spec.")
  );
}

export function isCiPath(path: string): boolean {
  const lower = path.toLowerCase();
  return (
    lower.startsWith(".github/workflows/") ||
    lower.includes("/.github/workflows/") ||
    lower === ".gitlab-ci.yml" ||
    lower === "jenkinsfile" ||
    lower.endsWith(".circleci/config.yml")
  );
}

function parseLines(raw: string[]): DiffLine[] {
  return raw.map((ln) => {
    if (ln.startsWith("+++") || ln.startsWith("---") || ln.startsWith("@@") || ln.startsWith("diff ")) {
      return { kind: "hdr" as const, text: ln };
    }
    if (ln.startsWith("+")) return { kind: "add" as const, text: ln };
    if (ln.startsWith("-")) return { kind: "del" as const, text: ln };
    return { kind: "ctx" as const, text: ln };
  });
}

/** Split a unified diff into one group per file so the UI can label each hunk. */
export function buildDiffLines(
  diffText: string | undefined,
  edits: DiagnosisEdit[] | undefined,
): DiffGroup[] {
  if (diffText && diffText.trim()) {
    const groups: DiffGroup[] = [];
    let buf: string[] = [];
    const flush = () => {
      if (buf.length === 0) return;
      const plus = buf.find((ln) => ln.startsWith("+++ b/"));
      const path = plus ? plus.slice(6).trim() : edits?.[0]?.path ?? "patch.diff";
      groups.push({ path, lines: parseLines(buf) });
      buf = [];
    };
    for (const ln of diffText.split("\n")) {
      if (ln.startsWith("diff --git ") && buf.length > 0) flush();
      buf.push(ln);
    }
    flush();
    return groups;
  }
  if (!edits || edits.length === 0) return [];

  return edits.map((ed) => {
    const lines: DiffLine[] = [
      { kind: "hdr", text: `--- a/${ed.path}` },
      { kind: "hdr", text: `+++ b/${ed.path}` },
    ];
    for (const ln of (ed.old || "").split("\n")) {
      if (ln !== "") lines.push({ kind: "del", text: `- ${ln}` });
    }
    for (const ln of (ed.new || "").split("\n")) {
      if (ln !== "") lines.push({ kind: "add", text: `+ ${ln}` });
    }
    return { path: ed.path, lines };
  });
}

export function countChanges(group: DiffGroup): { added: number; removed: number } {
  let added = 0;
  let removed = 0;
  for (const ln of group.lines) {
    if (ln.kind === "add") added += 1;
    if (ln.kind === "del") removed += 1;
  }
  return { added, removed };
}
