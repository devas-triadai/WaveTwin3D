import { useState } from 'react';
import { FAULT_KINDS, api, type FaultKind } from '../protocol/api';
import { SystemFlag } from '../protocol/frame';
import { Viewport } from '../scene/Viewport';
import { command, quickStop, replayCommand, select, showTab, useGate, useHmi, useReplaying, useSystemState } from '../state/store';
import { HeatmapPanel } from './HeatmapPanel';
import { ScopePanel } from './ScopePanel';
import { Recorder } from './Sessions';
import { describeSea } from './seaForm';

/** What the operator can do next, in one line. */
const HINTS: Record<string, string> = {
  INIT: 'Starting up.',
  IDLE: 'Drives off.',
  ARMED: 'Drives on, holding vertical.',
  RAMP_UP: 'Waves are building up.',
  RUNNING: 'Waves at full amplitude.',
  RAMP_DOWN: 'Coordinated stop in progress.',
  SAFE_STOP: 'Safety chain open. Clear the cause, then Reset.',
  FAULT: 'Stop latched. Clear the cause, then Reset.',
};

/** Basin view, motion controls and live telemetry. Closed until a preflight is approved. */
export function DriveTab() {
  const replay = useHmi((s) => s.replay);
  return (
    <>
      <GateBanner />
      <MotionBar />
      {replay ? (
        // Every display follows the open recording, so none is shown here as if it were live.
        <section className="panel min-h-0 flex-1 items-center justify-center gap-3 p-6 text-center">
          <p>The recording <strong>{replay.name}</strong> is open. Motion controls and the live view are locked until it is closed.</p>
          <div className="flex gap-2">
            <button className="btn btn-plain" onClick={() => showTab('replay')}>Go to Replay Mode</button>
            <button className="btn btn-cyan" onClick={() => void replayCommand('Exit replay', api.closeReplay)}>Exit replay</button>
          </div>
        </section>
      ) : (
        <>
          <Viewport />
          <div className="flex h-[clamp(200px,27vh,400px)] shrink-0 gap-2">
            <HeatmapPanel />
            <ScopePanel />
          </div>
        </>
      )}
    </>
  );
}

function GateBanner() {
  const { open, newer } = useGate();
  const known = useHmi((s) => s.status !== null);
  const sea = useHmi((s) => s.status?.sea_state ?? null);
  if (!known || (open && !newer)) return null;
  return (
    <div
      role="alert" data-testid={open ? 'newer-preflight' : 'gate-banner'}
      className="flex shrink-0 items-center gap-4 rounded border-2 border-amber-500 bg-amber-950/60 px-3 py-2 text-amber-50"
    >
      <p className="flex-1">
        {open ? (
          <><strong>The settings on Tab 1 are not approved.</strong> Start still runs the approved sea state: {sea && describeSea(sea)}</>
        ) : (
          <><strong>No approved preflight.</strong> Check the spectrum on Tab 1 and approve it. Arm and Start stay disabled until then.</>
        )}
      </p>
      <button className="btn btn-soft shrink-0 px-4!" onClick={() => showTab('preflight')}>Go to Preflight & Spectrum</button>
    </div>
  );
}

function MotionBar() {
  const state = useSystemState();
  const replaying = useReplaying();
  const busy = useHmi((s) => s.busy);
  const envelope = useHmi((s) => s.head?.envelope ?? 0);
  const mode = useHmi((s) => s.head?.mode ?? 'shadow');
  const awa = useHmi((s) => !!((s.head?.flags ?? 0) & SystemFlag.AWA_ACTIVE));
  const runaway = useHmi((s) => s.status?.awa.runaway_detected ?? false);
  const injected = useHmi((s) => s.status?.injected_faults.length ?? 0);
  const { open } = useGate();
  const [confirming, setConfirming] = useState(false);
  const [faults, setFaults] = useState(false);
  const armed = state === 'ARMED';
  const live = mode === 'live';
  const can = (...states: string[]) => state !== null && states.includes(state) && !busy;
  const run = (title: string, call: () => Promise<unknown>) => () => void command(title, call);
  const modeAllowed = can('IDLE');
  const awaAllowed = !live && can('IDLE', 'ARMED');
  const needsGate = open ? undefined : 'Approve a preflight first';

  return (
    <section className="panel shrink-0" aria-label="Motion controls">
      <div className="flex items-center gap-2 px-2.5 py-2 short:py-1.5">
        <div className="min-w-0 flex-1" aria-live="polite">
          <div className="num font-semibold" data-testid="motion-state">
            {replaying ? 'LOCKED · REPLAY' : `${state ?? 'UNKNOWN'} · ${(envelope * 100).toFixed(0)}%`}
          </div>
          <div className="truncate text-[11px] text-slate-300">
            {replaying ? 'Only Quick Stop acts on the live system.' : busy ? `${busy}…` : state ? HINTS[state] : 'No live state. Only Quick Stop is available.'}
          </div>
        </div>
        {armed ? (
          <button className="btn btn-plain w-20" disabled={!can('ARMED')} onClick={run('Disarm', api.disarm)}>Disarm</button>
        ) : (
          <button className="btn btn-plain w-20" title={needsGate} disabled={!can('IDLE') || !open} onClick={run('Arm', api.arm)}>Arm</button>
        )}
        <button className="btn btn-go w-20" title={needsGate} disabled={!can('ARMED') || !open} onClick={run('Start', api.start)}>Start</button>
        <button className="btn btn-soft w-24" disabled={!can('RAMP_UP', 'RUNNING')} onClick={run('Soft Stop', api.softStop)}>Soft Stop</button>
        <button className="btn btn-stop h-9! w-28 text-[13px]!" onClick={() => void quickStop()}>Quick Stop</button>
        <button className="btn btn-plain w-20" disabled={!can('FAULT', 'SAFE_STOP')} onClick={run('Reset', api.reset)}>Reset</button>

        <div
          role="group" aria-label="Operating mode" className="ml-2 grid shrink-0 grid-cols-2 overflow-hidden rounded border border-line"
          title={modeAllowed ? undefined : replaying ? 'Locked during replay' : 'The mode can change only in IDLE'}
        >
          <button
            aria-pressed={!live} disabled={!modeAllowed && (live || replaying)}
            className="h-8 bg-well px-2.5 text-xs disabled:text-slate-500 aria-pressed:bg-cyan-900 aria-pressed:font-semibold"
            onClick={() => { setConfirming(false); if (live) void command('Shadow Mode', () => api.mode('shadow')); }}
          >
            Shadow
          </button>
          <button
            aria-pressed={live} disabled={!modeAllowed && (!live || replaying)}
            className="h-8 bg-well px-2.5 text-xs disabled:text-slate-500 aria-pressed:bg-red-800 aria-pressed:font-semibold"
            onClick={() => !live && setConfirming(true)}
          >
            Live
          </button>
        </div>
        <div className="ml-1 flex shrink-0 items-center gap-2" title={live ? 'Not available in Live Mode: AWA must run in the PLC' : 'Active Wave Absorption: force feedback'}>
          <span className="text-xs">AWA {awa ? 'on' : 'off'}</span>
          <button
            role="switch" aria-checked={awa} aria-label="Active Wave Absorption" disabled={!awaAllowed}
            onClick={() => void command(awa ? 'AWA off' : 'AWA on', () => api.awa(!awa))}
            className="flex h-6 w-11 shrink-0 items-center rounded-full bg-slate-600 p-0.5 transition-colors aria-checked:justify-end aria-checked:bg-cyan-600 disabled:opacity-45"
          >
            <span className="size-5 rounded-full bg-white" />
          </button>
        </div>
        <Recorder />
        <button className="btn btn-plain btn-sm" aria-expanded={faults} onClick={() => setFaults(!faults)}>
          Faults{injected > 0 && ` (${injected})`} {faults ? '▴' : '▾'}
        </button>
      </div>
      {runaway && <p className="border-t border-line px-3 py-1.5 text-xs text-amber-300">AWA switched itself off: runaway detected.</p>}
      {confirming && modeAllowed && (
        <div role="alertdialog" aria-label="Confirm Live Mode" className="flex items-center gap-3 border-t border-amber-500 bg-amber-950/50 px-3 py-2">
          <p className="flex-1">Live Mode connects to the real drives. Arm and Start will then move the paddles.</p>
          <button className="btn btn-plain" onClick={() => setConfirming(false)}>Cancel</button>
          <button
            className="btn btn-soft"
            onClick={() => { setConfirming(false); void command('Live Mode', () => api.mode('live')); }}
          >
            Connect drives
          </button>
        </div>
      )}
      {faults && <FaultInjection locked={busy !== null || replaying} />}
    </section>
  );
}

function FaultInjection({ locked }: { locked: boolean }) {
  const allowed = useHmi((s) => s.head?.mode !== 'live' && !!((s.head?.flags ?? 0) & SystemFlag.SIMULATED));
  const selected = useHmi((s) => s.selected);
  const count = useHmi((s) => s.config?.paddle_count ?? 1);
  const injected = useHmi((s) => s.status?.injected_faults) ?? [];
  const [kind, setKind] = useState<FaultKind>('drive_fault');
  return (
    <div className="flex flex-wrap items-center gap-2 border-t border-line px-3 py-2 text-xs" aria-label="Virtual fault injection" role="group">
      <strong>Virtual Fault Injection</strong>
      {!allowed ? <span className="text-slate-400">Available in Shadow Mode only.</span> : (
        <>
          <input
            className="field w-20!" type="number" min={1} max={count} value={selected} aria-label="Fault paddle"
            onChange={(e) => select(Number(e.target.value))}
          />
          <select aria-label="Fault type" className="field w-44!" value={kind} onChange={(e) => setKind(e.target.value as FaultKind)}>
            {Object.entries(FAULT_KINDS).map(([k, name]) => <option key={k} value={k}>{name}</option>)}
          </select>
          <button className="btn btn-soft btn-sm" disabled={locked} onClick={() => void command('Inject fault', () => api.inject(selected, kind))}>
            Inject P{selected}
          </button>
          <button
            className="btn btn-plain btn-sm" disabled={locked || injected.length === 0}
            onClick={() => void command('Clear faults', () => api.clear(null))}
          >
            Clear all
          </button>
          {injected.length > 0 && (
            <span className="text-amber-200" data-testid="injected">
              Injected: {injected.map((f) => `P${f.paddle_id} ${FAULT_KINDS[f.kind]}`).join(', ')}. Clear, then Reset.
            </span>
          )}
        </>
      )}
    </div>
  );
}
