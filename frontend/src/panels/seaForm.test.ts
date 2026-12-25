import { describe, expect, it } from 'vitest';
import { DEFAULT_FORM, fromSeaState, toSeaState, withHeightsOf } from './seaForm';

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

  it.each(['regular', 'jonswap', 'tma', 'pierson_moskowitz', 'ittc', 'ochi_hubble', 'custom_spectrum', 'custom_time_series'] as const)(
    'a loaded %s preset gives back the same sea state', (spectrum) => {
      const other = { ...DEFAULT_FORM, spectrum, hs: '0.11', tp: '1.9', seed: '7', spreading: '', duration: '90', gamma: '2',
        files: { custom_spectrum: { id: 'a', name: 'a.csv' }, custom_time_series: { id: 'b', name: 'b.csv' } }, waveScale: '0.4',
        method: 'noise' as const, bins: '256', sampleRate: '50' };
      const sea = toSeaState(other);
      expect(toSeaState(fromSeaState(sea, DEFAULT_FORM))).toEqual(sea);
    },
  );

  it('sends method and bins only for random seas', () => {
    const form = { ...DEFAULT_FORM, method: 'noise' as const, bins: '256' };
    expect(toSeaState({ ...form, spectrum: 'ittc' })).toMatchObject({ method: 'noise', frequency_bins: 256 });
    expect(toSeaState({ ...form, spectrum: 'ittc', bins: '' }).frequency_bins).toBeNull();
    for (const spectrum of ['regular', 'custom_time_series'] as const) {
      expect(toSeaState({ ...form, spectrum })).toMatchObject({ method: 'phase', frequency_bins: null });
    }
  });

  it('a preset from before these options keeps its old waves', () => {
    const { method: _m, frequency_bins: _b, sample_rate_hz: _s, ...old } = toSeaState(DEFAULT_FORM);
    expect(toSeaState(fromSeaState(old, { ...DEFAULT_FORM, method: 'noise' }))).toMatchObject({
      method: 'phase', frequency_bins: null, sample_rate_hz: null,
    });
  });

  it('scales an uploaded file instead of a height', () => {
    const form = { ...DEFAULT_FORM, spectrum: 'custom_spectrum' as const, files: { custom_spectrum: { id: 'a', name: 'a.csv' } } };
    const sea = toSeaState(form);
    expect(sea).toMatchObject({ hs_m: null, tp_s: null, dataset_id: 'a', wave_scale: 1 });
    expect(withHeightsOf(form, { ...sea, wave_scale: 0.1 + 0.2 }).waveScale).toBe('0.3');
    expect(toSeaState({ ...form, spectrum: 'jonswap' })).toMatchObject({ dataset_id: null, wave_scale: 1 });
  });

  it('never rounds a safe height up', () => {
    const sea = { ...toSeaState(DEFAULT_FORM), hs_m: 0.38698 };
    expect(withHeightsOf(DEFAULT_FORM, sea).hs).toBe('0.3869');
    expect(withHeightsOf(DEFAULT_FORM, { ...sea, hs_m: 0.387 }).hs).toBe('0.387');
  });
});
