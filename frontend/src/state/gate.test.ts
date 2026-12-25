import { describe, expect, it } from 'vitest';
import { DEFAULT_FORM, toSeaState } from '../panels/seaForm';
import type { Preflight } from '../protocol/api';
import { gateOf } from './gate';

const sea = toSeaState(DEFAULT_FORM);
const run = (accepted: boolean, id = 'a') => ({ sea, running: false, result: { accepted, preflight_id: id } as Preflight });

describe('preflight gate', () => {
  it('is closed until a sea state is loaded', () => {
    expect(gateOf({ preflight: null, sea, approvedId: null, loaded: false })).toMatchObject({ passed: false, open: false });
    expect(gateOf({ preflight: run(true), sea, approvedId: null, loaded: false })).toMatchObject({ passed: true, approved: false, open: false });
    expect(gateOf({ preflight: run(true), sea, approvedId: 'a', loaded: true })).toMatchObject({ approved: true, open: true, newer: false });
  });

  it('does not pass a rejected, refused or running preflight', () => {
    expect(gateOf({ preflight: run(false), sea, approvedId: null, loaded: false }).passed).toBe(false);
    expect(gateOf({ preflight: { sea, running: false, error: 'no' }, sea, approvedId: null, loaded: false }).passed).toBe(false);
    expect(gateOf({ preflight: { sea, running: true }, sea, approvedId: null, loaded: false }).passed).toBe(false);
  });

  it('needs a new preflight after any change of the settings', () => {
    const changed = toSeaState({ ...DEFAULT_FORM, seed: '6' });
    expect(gateOf({ preflight: run(true), sea: changed, approvedId: null, loaded: false })).toMatchObject({ outdated: true, passed: false });
    expect(gateOf({ preflight: run(true), sea: changed, approvedId: 'a', loaded: true })).toMatchObject({ open: true, newer: true });
  });

  it('closes when the backend unloads the sea state, and warns of a newer check', () => {
    expect(gateOf({ preflight: run(true), sea, approvedId: 'a', loaded: false })).toMatchObject({ approved: false, open: false });
    expect(gateOf({ preflight: run(true, 'b'), sea, approvedId: 'a', loaded: true })).toMatchObject({ approved: false, open: true, newer: true });
  });
});
