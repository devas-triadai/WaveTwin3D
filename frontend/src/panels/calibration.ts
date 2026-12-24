import type { BasinConfig, Overrides, PaddleConfig } from '../protocol/api';

/** Text of one table row, so that half-typed numbers are not rewritten. */
export interface Row {
  angle: string;
  counts: string;
}
export interface Point {
  angle: number;
  counts: number;
}

const parse = (text: string) => (text.trim() === '' ? NaN : Number(text));

/** The rows that hold two numbers, for the preview. */
export const points = (rows: Row[]): Point[] =>
  rows
    .map((r) => ({ angle: parse(r.angle), counts: parse(r.counts) }))
    .filter((p) => Number.isFinite(p.angle) && Number.isFinite(p.counts));

export const toRows = (angles: number[], counts: number[]): Row[] =>
  angles.map((a, i) => ({ angle: String(a), counts: String(counts[i]) }));

/** The first problem of a table, or null. The backend checks again when it is saved. */
export function tableProblem(rows: Row[], maxAngle: number): string | null {
  if (rows.length < 2) return 'At least 2 rows are needed.';
  const p = rows.map((r) => ({ angle: parse(r.angle), counts: parse(r.counts) }));
  for (const [i, { angle, counts }] of p.entries()) {
    if (!Number.isFinite(angle)) return `Row ${i + 1}: the angle is not a number.`;
    if (!Number.isInteger(counts)) return `Row ${i + 1}: the drive counts must be a whole number.`;
  }
  const direction = Math.sign(p[1]!.counts - p[0]!.counts);
  for (let i = 1; i < p.length; i++) {
    if (p[i]!.angle <= p[i - 1]!.angle) return `Row ${i + 1}: angles must rise from row to row.`;
    const step = p[i]!.counts - p[i - 1]!.counts;
    if (step === 0 || Math.sign(step) !== direction) {
      return `Row ${i + 1}: drive counts must only rise or only fall.`;
    }
  }
  if (p[0]!.angle > -maxAngle || p.at(-1)!.angle < maxAngle) {
    return `The table must reach from −${maxAngle}° to +${maxAngle}°, the largest angle limit of the selection.`;
  }
  return null;
}

export const toCsv = (rows: Row[]) =>
  `angle_deg,position_counts\n${rows.map((r) => `${r.angle},${r.counts}`).join('\n')}\n`;

export type LimitKey = 'max_angle_deg' | 'max_angular_velocity_deg_s' | 'max_angular_acceleration_deg_s2';

export const isEnabled = (p: PaddleConfig) => p.overrides?.enabled !== false;

export function largestAngle(config: BasinConfig, first: number, last: number): number {
  return Math.max(
    ...config.paddles.slice(first - 1, last).map((p) => p.overrides?.max_angle_deg ?? config.paddle_defaults.max_angle_deg),
  );
}

/** One value for all paddles: '' if none overrides it, null if they differ. */
export function sharedOverride(paddles: PaddleConfig[], key: LimitKey): string | null {
  const values = new Set(paddles.map((p) => p.overrides?.[key]));
  if (values.size !== 1) return null;
  const [value] = values;
  return value === undefined ? '' : String(value);
}

/** The request for the inputs that were touched; an emptied one goes back to the default. */
export function toOverrides(draft: Partial<Record<LimitKey, string>>, enabled?: boolean): Overrides {
  const out: Overrides = {};
  for (const [key, text] of Object.entries(draft) as [LimitKey, string][]) {
    out[key] = text.trim() === '' ? null : Number(text);
  }
  if (enabled !== undefined) out.enabled = enabled;
  return out;
}

export const rangeName = (first: number, last: number) => (first === last ? `P${first}` : `P${first}–P${last}`);
