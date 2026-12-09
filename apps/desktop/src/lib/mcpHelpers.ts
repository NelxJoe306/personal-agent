export interface McpKvRow {
  key: string;
  value: string;
}

const SECRET_PLACEHOLDER_RE = /\$\{secret:([A-Za-z][A-Za-z0-9_]{0,63})\}/g;

export function extractPlaceholderSecretNames(rows: McpKvRow[]): string[] {
  const found = new Set<string>();
  for (const row of rows) {
    if (!row.key.trim() || !row.value) continue;
    SECRET_PLACEHOLDER_RE.lastIndex = 0;
    let match: RegExpExecArray | null = SECRET_PLACEHOLDER_RE.exec(row.value);
    while (match !== null) {
      found.add(match[1]);
      match = SECRET_PLACEHOLDER_RE.exec(row.value);
    }
  }
  return Array.from(found).sort();
}

export function mapToKvRows(rec: Record<string, string> | undefined): McpKvRow[] {
  const entries = Object.entries(rec || {});
  if (entries.length === 0) return [];
  return entries.map(([key, value]) => ({ key, value }));
}

export function kvRowsToMap(rows: McpKvRow[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const row of rows) {
    const k = row.key.trim();
    if (!k) continue;
    out[k] = row.value;
  }
  return out;
}
