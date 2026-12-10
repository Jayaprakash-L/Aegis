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

export function buildDiffLines(
  diffText: string | undefined,
  edits: DiagnosisEdit[] | undefined,
): DiffGroup[] {
  if (diffText && diffText.trim()) {
    const lines: DiffLine[] = diffText.split("\n").map((ln) => {
      if (ln.startsWith("+++") || ln.startsWith("---") || ln.startsWith("@@") || ln.startsWith("diff ")) {
        return { kind: "hdr", text: ln };
      }
      if (ln.startsWith("+")) return { kind: "add", text: ln };
      if (ln.startsWith("-")) return { kind: "del", text: ln };
      return { kind: "ctx", text: ln };
    });
    return [{ path: edits?.[0]?.path ?? "patch.diff", lines }];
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
