import { describe, expect, it } from 'vitest';
import type { PaddleConfig } from '../protocol/api';
import { points, sharedOverride, tableProblem, toCsv, toOverrides, toRows } from './calibration';

const good = toRows([-20, 0, 20], [-900, 0, 1000]);
const paddle = (overrides?: PaddleConfig['overrides']) => ({ overrides }) as PaddleConfig;

describe('calibration table', () => {
  it('accepts rising and falling counts', () => {
    expect(tableProblem(good, 15)).toBeNull();
    expect(tableProblem(toRows([-20, 0, 20], [900, 0, -1000]), 15)).toBeNull();
  });
  it.each([
    [toRows([0], [0]), 'At least 2'],
    [[...good, { angle: '', counts: '5' }], 'Row 4: the angle'],
    [toRows([-20, 0, 20], [-900, 0.5, 1000]), 'Row 2: the drive counts'],
    [toRows([-20, 5, 5], [-900, 0, 1000]), 'Row 3: angles'],
    [toRows([-20, 0, 20], [-900, 0, -5]), 'Row 3: drive counts'],
    [toRows([-10, 0, 20], [-900, 0, 1000]), 'must reach'],
  ])('names the first problem', (rows, text) => {
    expect(tableProblem(rows, 15)).toContain(text);
  });
  it('previews only complete rows and exports what it can import', () => {
    expect(points([...good, { angle: '25', counts: '' }])).toHaveLength(3);
    expect(toCsv(good)).toBe('angle_deg,position_counts\n-20,-900\n0,0\n20,1000\n');
  });
});

describe('overrides', () => {
  it('shows a value only if the whole range shares it', () => {
    expect(sharedOverride([paddle(), paddle()], 'max_angle_deg')).toBe('');
    expect(sharedOverride([paddle({ max_angle_deg: 9 }), paddle({ max_angle_deg: 9 })], 'max_angle_deg')).toBe('9');
    expect(sharedOverride([paddle({ max_angle_deg: 9 }), paddle()], 'max_angle_deg')).toBeNull();
  });
  it('sends only what was touched', () => {
    expect(toOverrides({ max_angle_deg: ' ' }, false)).toEqual({ max_angle_deg: null, enabled: false });
    expect(toOverrides({ max_angular_velocity_deg_s: '30' })).toEqual({ max_angular_velocity_deg_s: 30 });
  });
});
