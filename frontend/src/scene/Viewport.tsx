import { useEffect, useRef, useState } from 'react';
import { degrees, signed } from '../format';
import { api, type SeaState } from '../protocol/api';
import { describeSea } from '../panels/seaForm';
import { select, useHmi, useReplaying, useShownHead, useSystemState } from '../state/store';
import { telemetry } from '../state/telemetry';
import { BasinScene, CAMERAS } from './BasinScene';

const REASONS: Record<string, string> = {
  quick_stop: 'Quick stop. Coordinated stop, then drives off.',
  paddle_fault: 'Paddle fault. All paddles were stopped together.',
  limit_exceeded: 'A motion limit was reached at run time.',
  target_invalid: 'The trajectory became invalid.',
  internal_error: 'The control loop has failed. Restart the backend.',
};

export function Viewport() {
  const host = useRef<HTMLDivElement>(null);
  const scene = useRef<BasinScene | null>(null);
  const config = useHmi((s) => s.config);
  const replaying = useReplaying();
  const sea = useHmi((s) =>
    s.replay
      ? (s.replay.events.filter(
          (e) => e.type === 'sea_state' && e.time_s <= (s.replayHead?.timeS ?? 0) + 1e-6,
        ).at(-1)?.data as { sea_state: SeaState | null } | undefined)?.sea_state ?? null
      : (s.status?.sea_state ?? null),
  );
  const seaKey = JSON.stringify(sea);
  const [grid, setGrid] = useState(true);
  const [failure, setFailure] = useState<string | null>(null);
  const fps = useHmi((s) => s.fps);
  const rate = useShownHead()?.rateHz ?? 0;

  useEffect(() => {
    if (!config || !host.current) return;
    try {
      scene.current = new BasinScene(
        host.current,
        config,
        () => ({
          frame: telemetry.frame, epoch: telemetry.epoch, past: telemetry.past,
          selected: useHmi.getState().selected,
        }),
        (value) => useHmi.setState({ fps: value }),
        (index) => select(index + 1),
      );
      setFailure(null);
      if (import.meta.env.DEV) Object.assign(window, { __basinScene: scene.current });
    } catch (error) {
      setFailure(error instanceof Error ? error.message : String(error));
    }
    return () => {
      scene.current?.dispose();
      useHmi.setState({ fps: 0 });
      scene.current = null;
    };
  }, [config]);

  useEffect(() => {
    const loaded = JSON.parse(seaKey) as SeaState | null;
    scene.current?.setSea(loaded);
    if (!loaded?.dataset_id) return;
    let current = true;
    api.dataset(loaded.dataset_id).then(
      (data) => { if (current) scene.current?.setSea(loaded, data.summary.tp_s); },
      () => undefined, // a recording from another PC: the water keeps its neutral period
    );
    return () => { current = false; };
  }, [seaKey, config]);
  useEffect(() => scene.current?.setGrid(grid), [grid, config]);

  return (
    <section className="panel relative min-h-0 flex-1">
      <header className="panel-title">
        <h2>3D Digital Twin · {replaying ? 'Recorded Session' : 'Live Basin'}</h2>
        <div className="flex gap-1">
          {CAMERAS.map((name) => (
            <button key={name} className="chip" onClick={() => scene.current?.view(name)}>
              {name}
            </button>
          ))}
          <button className="chip" aria-pressed={grid} onClick={() => setGrid(!grid)}>
            Grid
          </button>
        </div>
      </header>
      <div className="relative min-h-0 flex-1">
        <div ref={host} className="absolute inset-0" />
        <div className="overlay left-3 top-3 space-y-1">
          <div>
            <span className="text-slate-400">Loaded sea: </span>
            {sea ? describeSea(sea) : 'none'}
          </div>
          <VesselReadout scene={scene} />
          <div className="text-slate-400">Paddles: {replaying ? 'recorded' : 'live'} actual angles. Water: visual estimate.</div>
        </div>
        <div className="overlay right-3 top-3 num" data-testid="viewport-rates">
          FPS {fps.toFixed(0)} <span className="text-slate-500">|</span> {replaying ? 'Recorded at' : 'Telemetry'} {rate.toFixed(0)} Hz
        </div>
        <Alarm />
        {failure && (
          <p role="alert" className="absolute inset-0 grid place-items-center p-8 text-center text-amber-200">
            The 3D view could not start: {failure}. Controls and telemetry still work.
          </p>
        )}
      </div>
    </section>
  );
}

function VesselReadout({ scene }: { scene: React.RefObject<BasinScene | null> }) {
  const [, tick] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => tick((n) => n + 1), 200);
    return () => clearInterval(timer);
  }, []);
  const [surge, sway, heave, roll, pitch, yaw] = scene.current?.vessel.motion ?? [0, 0, 0, 0, 0, 0];
  const source = ['visual estimate', 'simulated', 'measured'][telemetry.frame?.vesselSource ?? 0];
  const metres = (v: number) => `${signed(v, 2)} m`;
  return (
    <div>
      <div>
        <span className="text-slate-400">Submarine 6-DOF </span>
        <span className="text-amber-300">({source})</span>
      </div>
      <div className="num grid grid-cols-3 gap-x-4" data-testid="vessel">
        <span>Surge {metres(surge)}</span>
        <span>Sway {metres(sway)}</span>
        <span>Heave {metres(heave)}</span>
        <span>Roll {degrees(roll, 1)}</span>
        <span>Pitch {degrees(pitch, 1)}</span>
        <span>Yaw {degrees(yaw, 1)}</span>
      </div>
    </div>
  );
}

function Alarm() {
  const link = useHmi((s) => s.link);
  const linkError = useHmi((s) => s.linkError);
  const state = useSystemState();
  const status = useHmi((s) => s.status);
  if (link !== 'live') {
    return (
      <div role="alert" className="alarm border-amber-500 bg-amber-950/90">
        <strong>{link === 'connecting' ? 'CONNECTING TO BACKEND' : 'TELEMETRY LOST'}</strong>
        <span>
          {linkError ?? (link === 'connecting' ? '' : 'The picture is frozen and may not match the paddles. Reconnecting.')}
        </span>
      </div>
    );
  }
  if (state !== 'FAULT' && state !== 'SAFE_STOP') return null;
  const faulted = status?.faults ?? [];
  return (
    <div role="alert" className="alarm border-red-500 bg-red-950/90">
      <strong>{state === 'FAULT' ? 'STOP LATCHED' : 'SAFE STOP · SAFETY CHAIN OPEN'}</strong>
      <span>{REASONS[status?.reason ?? ''] ?? status?.reason}</span>
      {faulted.slice(0, 3).map((f) => (
        <button key={f.paddle_id} className="underline" onClick={() => select(f.paddle_id)}>
          P{f.paddle_id}: {f.names.join(', ')}
        </button>
      ))}
      {faulted.length > 3 && <span>and {faulted.length - 3} more paddles</span>}
      <span className="text-slate-300">Reset returns to IDLE. It never starts motion.</span>
    </div>
  );
}
