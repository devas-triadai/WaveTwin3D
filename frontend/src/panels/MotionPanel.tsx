import { api } from '../protocol/api';
import { command, quickStop, useHmi, useReplaying, useSystemState } from '../state/store';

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

export function MotionPanel() {
  const state = useSystemState();
  const replaying = useReplaying();
  const busy = useHmi((s) => s.busy);
  const loaded = useHmi((s) => !!s.status?.sea_state);
  const notice = useHmi((s) => s.notice);
  const envelope = useHmi((s) => s.head?.envelope ?? 0);
  const armed = state === 'ARMED';
  const can = (...states: string[]) => state !== null && states.includes(state) && !busy;
  const run = (title: string, call: () => Promise<unknown>) => () => void command(title, call);
  const needsSea = (state === 'IDLE' || armed) && !loaded;

  return (
    <section className="panel shrink-0" aria-label="Motion controls">
      <header className="panel-title">
        <h2>Motion</h2>
        <span className="num text-xs text-slate-300" data-testid="motion-state">
          {replaying ? 'LOCKED · REPLAY' : `${state ?? 'UNKNOWN'} · ${(envelope * 100).toFixed(0)}%`}
        </span>
      </header>
      <div className="space-y-2 p-3 short:space-y-1.5 short:p-2 short:[&_.btn]:h-8 short:[&_.btn-stop]:h-11">
        <p className="text-xs text-slate-300" aria-live="polite">
          {replaying ? 'Locked while a recording is replayed. Quick Stop still acts on the live system.' : busy ? `${busy}…` : state ? HINTS[state] : 'No live state. Only Quick Stop is available.'}
          {needsSea && !busy && ' Load a sea state before Start.'}
        </p>
        {notice && (
          <div
            role="alert" data-testid="notice"
            className="flex max-h-28 items-start gap-2 overflow-y-auto rounded border border-red-500 bg-red-950/60 p-2 text-xs"
          >
            <p className="flex-1 break-words"><strong className="block">{notice.title}</strong>{notice.text}</p>
            <button aria-label="Dismiss message" className="px-1 text-sm" onClick={() => useHmi.setState({ notice: null })}>×</button>
          </div>
        )}
        <div className="grid grid-cols-2 gap-2">
          {armed ? (
            <button className="btn btn-plain" disabled={!can('ARMED')} onClick={run('Disarm', api.disarm)}>Disarm</button>
          ) : (
            <button className="btn btn-plain" disabled={!can('IDLE')} onClick={run('Arm', api.arm)}>Arm</button>
          )}
          <button className="btn btn-go" disabled={!can('ARMED') || !loaded} onClick={run('Start', api.start)}>Start</button>
          <button className="btn btn-soft" disabled={!can('RAMP_UP', 'RUNNING')} onClick={run('Soft Stop', api.softStop)}>Soft Stop</button>
          <button className="btn btn-plain" disabled={!can('FAULT', 'SAFE_STOP')} onClick={run('Reset', api.reset)}>Reset</button>
        </div>
        <button className="btn btn-stop w-full" onClick={() => void quickStop()}>Quick Stop</button>
        <p className="text-center text-[11px] text-slate-400">Not an emergency stop. Use the hard-wired E-stop for people.</p>
      </div>
    </section>
  );
}
