import type { Correction, CustomKind, Dataset, Method, SeaState, Spectrum, WaveMode } from '../protocol/api';
import { signed } from '../format';

export const SPECTRA: Record<Spectrum, string> = {
  regular: 'Regular',
  jonswap: 'JONSWAP',
  ittc: 'ITTC',
  pierson_moskowitz: 'PM',
  ochi_hubble: 'Ochi-Hubble',
  tma: 'TMA',
  custom_spectrum: 'CSV Spectrum',
  custom_time_series: 'CSV Record',
};
export const ABOUT: Record<Spectrum, string> = {
  regular: 'One sine wave.',
  jonswap: 'Peaked wind sea, scaled to Hs for any γ.',
  ittc: 'ITTC / Bretschneider, two parameters. The same curve as PM, which here also takes Hs and Tp.',
  pierson_moskowitz: 'Pierson-Moskowitz shape, scaled to Hs and Tp.',
  ochi_hubble: 'Two peaks: swell and wind sea.',
  tma: 'JONSWAP for the water depth of this basin.',
  custom_spectrum: 'Your own S(f) from a CSV file.',
  custom_time_series: 'Your own elevation record from a CSV file. Its phases are kept.',
};
export const COLUMNS: Record<CustomKind, string> = {
  custom_spectrum: 'frequency_hz, energy_m2_s',
  custom_time_series: 'time_s, elevation_m',
};
/** Seas made from random numbers: the ones that take a method and frequency bins. */
export const isRandom = (s: Spectrum) => s !== 'regular' && s !== 'custom_time_series';
export const isCustom = (s: Spectrum): s is CustomKind => s in COLUMNS;
/** The summary is missing until a file named by a preset has been looked up. */
export type FileRef = Pick<Dataset, 'id' | 'name'> & Partial<Pick<Dataset, 'summary'>>;

/** Text of each input, so that half-typed numbers are not rewritten. */
export interface SeaForm {
  spectrum: Spectrum;
  hs: string;
  tp: string;
  direction: string;
  gamma: string;
  spreading: string; // empty = long-crested
  correction: Correction;
  duration: string;
  seed: string;
  swell: ModeForm;
  windSea: ModeForm;
  files: Partial<Record<CustomKind, FileRef>>;
  waveScale: string;
  method: Method;
  bins: string; // empty = as many as the duration needs
  sampleRate: string; // empty = the knot rate
}
export interface ModeForm {
  hs: string;
  tp: string;
  shape: string;
}

export const DEFAULT_FORM: SeaForm = {
  spectrum: 'jonswap',
  hs: '0.20',
  tp: '2.5',
  direction: '25',
  gamma: '3.3',
  spreading: '4',
  correction: 'none',
  duration: '300',
  seed: '12345',
  swell: { hs: '0.12', tp: '3.0', shape: '3' },
  windSea: { hs: '0.10', tp: '2.0', shape: '1.5' },
  files: {},
  waveScale: '1',
  method: 'phase',
  bins: '512',
  sampleRate: '100',
};

// An empty or malformed number becomes null, which the backend refuses by field name.
const number = (text: string) => {
  const value = Number(text);
  return (text.trim() === '' || !Number.isFinite(value) ? null : value) as number;
};
const mode = (m: ModeForm): WaveMode => ({ hs_m: number(m.hs), tp_s: number(m.tp), shape: number(m.shape) });

export function toSeaState(f: SeaForm): SeaState {
  const bimodal = f.spectrum === 'ochi_hubble';
  const file = isCustom(f.spectrum) ? f.files[f.spectrum] : undefined;
  const noHeight = bimodal || isCustom(f.spectrum);
  return {
    spectrum: f.spectrum,
    duration_s: number(f.duration),
    hs_m: noHeight ? null : number(f.hs),
    tp_s: noHeight ? null : number(f.tp),
    direction_deg: number(f.direction),
    gamma: f.spectrum === 'jonswap' || f.spectrum === 'tma' ? number(f.gamma) : 3.3,
    spreading_s: f.spectrum === 'regular' ? null : number(f.spreading),
    correction: f.correction,
    seed: number(f.seed),
    swell: bimodal ? mode(f.swell) : null,
    wind_sea: bimodal ? mode(f.windSea) : null,
    dataset_id: file?.id ?? null,
    dataset_name: file?.name ?? null,
    wave_scale: isCustom(f.spectrum) ? number(f.waveScale) : 1,
    method: isRandom(f.spectrum) ? f.method : 'phase',
    frequency_bins: isRandom(f.spectrum) ? number(f.bins) : null,
    sample_rate_hz: number(f.sampleRate),
  };
}

/** The form that gives back this sea state. Inputs it does not use keep their value. */
export function fromSeaState(sea: SeaState, f: SeaForm): SeaForm {
  const modeForm = (m: WaveMode | null, old: ModeForm): ModeForm =>
    m ? { hs: String(m.hs_m), tp: String(m.tp_s), shape: String(m.shape) } : old;
  return {
    spectrum: sea.spectrum,
    hs: sea.hs_m === null ? f.hs : String(sea.hs_m),
    tp: sea.tp_s === null ? f.tp : String(sea.tp_s),
    direction: String(sea.direction_deg),
    gamma: String(sea.gamma),
    spreading: sea.spectrum === 'regular' ? f.spreading : sea.spreading_s === null ? '' : String(sea.spreading_s),
    correction: sea.correction,
    duration: String(sea.duration_s),
    seed: String(sea.seed),
    swell: modeForm(sea.swell, f.swell),
    windSea: modeForm(sea.wind_sea, f.windSea),
    files: isCustom(sea.spectrum) && sea.dataset_id
      ? { ...f.files, [sea.spectrum]: { id: sea.dataset_id, name: sea.dataset_name ?? sea.dataset_id } }
      : f.files,
    waveScale: isCustom(sea.spectrum) ? String(sea.wave_scale ?? 1) : f.waveScale,
    // Presets saved before these options existed mean the automatic values.
    method: isRandom(sea.spectrum) ? (sea.method ?? 'phase') : f.method,
    bins: isRandom(sea.spectrum) ? String(sea.frequency_bins ?? '') : f.bins,
    sampleRate: String(sea.sample_rate_hz ?? ''),
  };
}

/** Heights are rounded down only, so a suggested safe height never grows. */
const height = (value: number) => String(Math.floor(value * 1e4 + 1e-6) / 1e4);

export function withHeightsOf(f: SeaForm, sea: SeaState): SeaForm {
  return {
    ...f,
    hs: sea.hs_m === null ? f.hs : height(sea.hs_m),
    swell: sea.swell ? { ...f.swell, hs: height(sea.swell.hs_m) } : f.swell,
    windSea: sea.wind_sea ? { ...f.windSea, hs: height(sea.wind_sea.hs_m) } : f.windSea,
    // Six digits: the suggestion keeps a margin of 1 %.
    waveScale: isCustom(sea.spectrum) ? String(+(sea.wave_scale ?? 1).toPrecision(6)) : f.waveScale,
  };
}

export function describeSea(sea: SeaState): string {
  const name = SPECTRA[sea.spectrum];
  const direction = `${signed(sea.direction_deg, 1)}°`;
  if (isCustom(sea.spectrum)) {
    return `${name} ${sea.dataset_name ?? ''} ×${+(sea.wave_scale ?? 1).toPrecision(3)}, ${direction}`;
  }
  if (sea.swell && sea.wind_sea) {
    return `${name} ${sea.swell.hs_m} m / ${sea.swell.tp_s} s + ${sea.wind_sea.hs_m} m / ${sea.wind_sea.tp_s} s, ${direction}`;
  }
  const h = sea.spectrum === 'regular' ? 'H' : 'Hs';
  const t = sea.spectrum === 'regular' ? 'T' : 'Tp';
  return `${name} ${h}=${sea.hs_m} m, ${t}=${sea.tp_s} s, ${direction}`;
}
