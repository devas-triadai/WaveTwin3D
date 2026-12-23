import type { Correction, SeaState, Spectrum, WaveMode } from '../protocol/api';
import { signed } from '../format';

export const SPECTRA: Record<Spectrum, string> = {
  regular: 'Regular',
  jonswap: 'JONSWAP',
  pierson_moskowitz: 'PM',
  ochi_hubble: 'Ochi-Hubble',
};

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
};

// An empty or malformed number becomes null, which the backend refuses by field name.
const number = (text: string) => {
  const value = Number(text);
  return (text.trim() === '' || !Number.isFinite(value) ? null : value) as number;
};
const mode = (m: ModeForm): WaveMode => ({ hs_m: number(m.hs), tp_s: number(m.tp), shape: number(m.shape) });

export function toSeaState(f: SeaForm): SeaState {
  const bimodal = f.spectrum === 'ochi_hubble';
  return {
    spectrum: f.spectrum,
    duration_s: number(f.duration),
    hs_m: bimodal ? null : number(f.hs),
    tp_s: bimodal ? null : number(f.tp),
    direction_deg: number(f.direction),
    gamma: f.spectrum === 'jonswap' ? number(f.gamma) : 3.3,
    spreading_s: f.spectrum === 'regular' ? null : number(f.spreading),
    correction: f.correction,
    seed: number(f.seed),
    swell: bimodal ? mode(f.swell) : null,
    wind_sea: bimodal ? mode(f.windSea) : null,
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
  };
}

export function describeSea(sea: SeaState): string {
  const name = SPECTRA[sea.spectrum];
  const direction = `${signed(sea.direction_deg, 1)}°`;
  if (sea.swell && sea.wind_sea) {
    return `${name} ${sea.swell.hs_m} m / ${sea.swell.tp_s} s + ${sea.wind_sea.hs_m} m / ${sea.wind_sea.tp_s} s, ${direction}`;
  }
  const h = sea.spectrum === 'regular' ? 'H' : 'Hs';
  const t = sea.spectrum === 'regular' ? 'T' : 'Tp';
  return `${name} ${h}=${sea.hs_m} m, ${t}=${sea.tp_s} s, ${direction}`;
}
