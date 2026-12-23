import { useState } from 'react';
import { FAULT_KINDS, api, type FaultKind } from '../protocol/api';
import { SystemFlag } from '../protocol/frame';
import { command, select, useHmi, useReplaying, useSystemState } from '../state/store';

/** AWA, operating mode and virtual faults. */
export function SafetyPanel() {
  const state = useSystemState();
  const mode = useHmi((s) => s.head?.mode ?? 'shadow');
  const awa = useHmi((s) => !!((s.head?.flags ?? 0) & SystemFlag.AWA_ACTIVE));
  const simulated = useHmi((s) => !!((s.head?.flags ?? 0) & SystemFlag.SIMULATED));
  const runaway = useHmi((s) => s.status?.awa.runaway_detected ?? false);
  const replaying = useReplaying();
  const busy = useHmi((s) => s.busy !== null);
  const [confirming, setConfirming] = useState(false);
  const live = mode === 'live';
  const awaAllowed = !live && (state === 'IDLE' || state === 'ARMED') && !busy;
  const modeAllowed = state === 'IDLE' && !busy;
  const awaNote = live
    ? 'Not available in Live Mode: AWA must run in the PLC.'
    : awa ? 'ON: force feedback active' : 'OFF';

  return (
    <>
      <div className="flex items-center justify-between gap-2 border-t border-line px-3 py-2.5">
        <div>
          <div className="font-semibold">Active Wave Absorption (AWA)</div>
          <div className={`text-xs ${awa ? 'text-cyan-300' : 'text-slate-400'}`}>{awaNote}</div>
          {runaway && <div className="text-xs text-amber-300">Switched itself off: runaway detected.</div>}
        </div>
        <button
          role="switch" aria-checked={awa} aria-label="Active Wave Absorption" disabled={!awaAllowed}
          onClick={() => void command(awa ? 'AWA off' : 'AWA on', () => api.awa(!awa))}
          className="flex h-6 w-11 shrink-0 items-center rounded-full bg-slate-600 p-0.5 transition-colors aria-checked:justify-end aria-checked:bg-cyan-600 disabled:opacity-45"
        >
          <span className="size-5 rounded-full bg-white" />
        </button>
      </div>

      <div className="border-t border-line px-3 py-2.5">
        <div className="mb-1.5 font-semibold">Operating Mode</div>
        <div role="group" aria-label="Operating mode" className="grid grid-cols-2 overflow-hidden rounded border border-line">
          <button
            aria-pressed={!live} disabled={!modeAllowed && (live || replaying)}
            className="h-8 bg-well text-xs aria-pressed:bg-cyan-900 aria-pressed:font-semibold"
            onClick={() => { setConfirming(false); if (live) void command('Shadow Mode', () => api.mode('shadow')); }}
          >
            Shadow Mode
          </button>
          <button
            aria-pressed={live} disabled={!modeAllowed && (!live || replaying)}
            className="h-8 bg-well text-xs disabled:text-slate-500 aria-pressed:bg-red-800 aria-pressed:font-semibold"
            onClick={() => !live && setConfirming(true)}
          >
            Live Mode
          </button>
        </div>
        {!modeAllowed && <p className="mt-1 text-[11px] text-slate-400">{replaying ? 'Locked during replay.' : 'The mode can change only in IDLE.'}</p>}
        {confirming && modeAllowed && (
          <div role="alertdialog" aria-label="Confirm Live Mode" className="mt-2 space-y-2 rounded border border-amber-500 bg-amber-950/50 p-2">
            <p>Live Mode connects to the real drives. Arm and Start will then move the paddles.</p>
            <div className="grid grid-cols-2 gap-2">
              <button className="btn btn-plain" onClick={() => setConfirming(false)}>Cancel</button>
              <button
                className="btn btn-soft"
                onClick={() => { setConfirming(false); void command('Live Mode', () => api.mode('live')); }}
              >
                Connect drives
              </button>
            </div>
          </div>
        )}
      </div>

      <details className="border-t border-line px-3 py-2.5">
        <summary className="cursor-pointer font-semibold">Virtual Fault Injection</summary>
        {!live && simulated ? <Faults busy={busy || replaying} /> : <p className="mt-2 text-slate-400">Available in Shadow Mode only.</p>}
      </details>
    </>
  );
}

function Faults({ busy }: { busy: boolean }) {
  const selected = useHmi((s) => s.selected);
  const count = useHmi((s) => s.config?.paddle_count ?? 1);
  const injected = useHmi((s) => s.status?.injected_faults) ?? [];
  const [kind, setKind] = useState<FaultKind>('drive_fault');
  return (
    <div className="mt-2 space-y-2">
      <div className="grid grid-cols-[84px_1fr] gap-2">
        <label className="text-[11px] text-slate-400">
          Paddle
          <input
            className="field text-[13px]" type="number" min={1} max={count} value={selected} aria-label="Fault paddle"
            onChange={(e) => select(Number(e.target.value))}
          />
        </label>
        <label className="text-[11px] text-slate-400">
          Fault
          <select aria-label="Fault type" className="field text-[13px]" value={kind} onChange={(e) => setKind(e.target.value as FaultKind)}>
            {Object.entries(FAULT_KINDS).map(([k, name]) => <option key={k} value={k}>{name}</option>)}
          </select>
        </label>
      </div>
      <div className="grid grid-cols-2 gap-2">
        <button className="btn btn-soft" disabled={busy} onClick={() => void command('Inject fault', () => api.inject(selected, kind))}>
          Inject P{selected}
        </button>
        <button
          className="btn btn-plain" disabled={busy || injected.length === 0}
          onClick={() => void command('Clear faults', () => api.clear(null))}
        >
          Clear all
        </button>
      </div>
      {injected.length > 0 && (
        <p className="text-amber-200" data-testid="injected">
          Injected: {injected.map((f) => `P${f.paddle_id} ${FAULT_KINDS[f.kind]}`).join(', ')}. Clear, then Reset.
        </p>
      )}
    </div>
  );
}
