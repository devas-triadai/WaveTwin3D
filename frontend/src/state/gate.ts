// The gate between preflight and drive. The backend enforces the important half:
// Start needs a loaded sea state, and only a passed preflight can be loaded.
import type { SeaState } from '../protocol/api';
import type { PreflightRun } from './store';

export interface Gate {
  /** The preflight result on screen no longer belongs to the settings on screen. */
  outdated: boolean;
  /** Within limits and up to date: ready for the engineer's approval. */
  passed: boolean;
  /** This very preflight is the loaded one. */
  approved: boolean;
  /** Some approved sea state is loaded, so Arm and Start may be offered. */
  open: boolean;
  /** Settings or results on the preflight tab differ from what Start would run. */
  newer: boolean;
}

export function gateOf(p: {
  preflight: PreflightRun | null;
  sea: SeaState;
  approvedId: string | null;
  loaded: boolean;
}): Gate {
  const result = p.preflight?.result;
  const outdated = !!p.preflight && JSON.stringify(p.preflight.sea) !== JSON.stringify(p.sea);
  const approved = p.loaded && !!result && result.preflight_id === p.approvedId;
  return {
    outdated,
    passed: !!result?.accepted && !outdated,
    approved,
    open: p.loaded,
    newer: p.loaded && !!p.preflight && (!approved || outdated),
  };
}
