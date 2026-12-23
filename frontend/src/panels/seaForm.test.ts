import { describe, expect, it } from 'vitest';
import { DEFAULT_FORM, toSeaState, withHeightsOf } from './seaForm';

describe('sea state form', () => {
  it('sends only the fields each spectrum accepts', () => {
    expect(toSeaState({ ...DEFAULT_FORM, spectrum: 'regular' })).toMatchObject({
      spreading_s: null, swell: null, hs_m: 0.2,
    });
    expect(toSeaState({ ...DEFAULT_FORM, spectrum: 'ochi_hubble' })).toMatchObject({
      hs_m: null, tp_s: null, swell: { hs_m: 0.12, tp_s: 3, shape: 3 },
    });
    expect(toSeaState({ ...DEFAULT_FORM, hs: '' }).hs_m).toBeNull();
  });

  it('never rounds a safe height up', () => {
    const sea = { ...toSeaState(DEFAULT_FORM), hs_m: 0.38698 };
    expect(withHeightsOf(DEFAULT_FORM, sea).hs).toBe('0.3869');
    expect(withHeightsOf(DEFAULT_FORM, { ...sea, hs_m: 0.387 }).hs).toBe('0.387');
  });
});
