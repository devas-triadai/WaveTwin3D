import { useEffect, useState } from 'react';
import { api, type ReplayDetails, type Session, type Sessions } from '../protocol/api';
import { replayCommand, seekTo, useHmi } from '../state/store';
import { describeSea } from './seaForm';

const SPEEDS = [0.25, 0.5, 1, 2, 4];
const MARKS: Record<string, string> = { FAULT: '#ff2d55', SAFE_STOP: '#ff2d55', RAMP_UP: '#4fc26b', RAMP_DOWN: '#f2c230' };

export function clock(seconds: number, digits = 2): string {
  const unit = 10 ** digits;
  const total = Math.round(seconds * unit) / unit; // first, so 59.999 does not become 0:60
  const minutes = Math.floor(total / 60);
  return `${minutes}:${(total - minutes * 60).toFixed(digits).padStart(digits ? digits + 3 : 2, '0')}`;
}

/** Recording and replay. In replay it turns into the scrubber. */
export function SessionBar() {
  const replay = useHmi((s) => s.replay);
  const [choosing, setChoosing] = useState(false);
  return (
    <div className="relative shrink-0">
      {replay ? (
        <Player replay={replay} onChoose={() => setChoosing(!choosing)} />
      ) : (
        <Recorder choosing={choosing} onChoose={() => setChoosing(!choosing)} />
      )}
      {choosing && <Picker onClose={() => setChoosing(false)} />}
    </div>
  );
}

function Recorder({ choosing, onChoose }: { choosing: boolean; onChoose: () => void }) {
  const recording = useHmi((s) => s.recording);
  const connected = useHmi((s) => s.link === 'live');
  const state = useHmi((s) => s.head?.state);
  const [, tick] = useState(0);
  const [pending, setPending] = useState(false);
  useEffect(() => {
    if (!recording) return;
    const timer = setInterval(() => tick((n) => n + 1), 250);
    return () => clearInterval(timer);
  }, [recording]);
  const atRest = state === 'IDLE' || state === 'FAULT' || state === 'SAFE_STOP';
  const toggle = async () => {
    setPending(true);
    await (recording
      ? replayCommand('Stop recording', api.stopRecording)
      : replayCommand('Record', api.record));
    setPending(false);
  };
  return (
    <section className="panel flex-row! items-center gap-3 px-3 py-1.5" aria-label="Recording">
      <button className={`btn btn-sm ${recording ? 'btn-soft' : 'btn-plain'}`} disabled={!connected || pending} onClick={() => void toggle()}>
        {recording ? 'Stop recording' : 'Record'}
      </button>
      {recording ? (
        <span data-testid="recording" className="flex items-center gap-2">
          <span className="size-2.5 rounded-full bg-red-500" />
          Recording <strong>{recording.name}</strong>
          <span className="num">{clock(Math.max(0, (Date.now() - Date.parse(recording.started_at)) / 1000), 0)}</span>
        </span>
      ) : (
        <span className="text-slate-400">Saves all channels of every paddle at the telemetry rate.</span>
      )}
      <span className="ml-auto text-xs text-slate-400">
        {recording ? 'Stop the recording to replay.' : connected && !atRest ? 'Disarm to replay.' : ''}
      </span>
      <button
        className="btn btn-cyan btn-sm" aria-expanded={choosing}
        disabled={!connected || !!recording || !atRest} onClick={onChoose}
      >
        Replay Mode
      </button>
    </section>
  );
}

function Player({ replay, onChoose }: { replay: ReplayDetails; onChoose: () => void }) {
  const shown = useHmi((s) => s.replayHead?.timeS ?? s.replay?.position_s ?? 0);
  const liveState = useHmi((s) => s.head?.state ?? 'UNKNOWN');
  const [drag, setDrag] = useState<number | null>(null);
  const playing = replay.state === 'playing';
  const end = replay.duration_s;
  const position = Math.min(drag ?? shown, end);
  const run = (title: string, call: () => Promise<unknown>) => () => void replayCommand(title, call);
  const alarm = liveState === 'FAULT' || liveState === 'SAFE_STOP';
  const step = 1 / replay.config.control.telemetry_rate_hz;

  const scrub = (time: number) => {
    setDrag(time);
    void seekTo(time).then(() => setDrag(null));
  };

  return (
    <section className="panel border-violet-500! px-3 py-2" aria-label="Replay" data-testid="replay-bar">
      <div className="flex items-center gap-3">
        <span className="replay-tag py-0.5 text-xs">Replay</span>
        <strong className="max-w-60 truncate" title={replay.name}>{replay.name}</strong>
        <span className="text-xs text-slate-400">
          {new Date(replay.started_at).toLocaleString()} · {replay.mode === 'live' ? 'Live Mode' : 'Shadow Mode'}
        </span>
        {!replay.complete && <span className="text-xs text-amber-300">Recording was cut short</span>}
        {replay.dropped_frames > 0 && <span className="text-xs text-amber-300">{replay.dropped_frames} frames lost while recording</span>}
        {replay.error && <span role="alert" className="text-xs text-red-300">{replay.error}</span>}
        <span
          data-testid="live-state" role={alarm ? 'alert' : undefined}
          className={`ml-auto text-xs ${alarm ? 'rounded bg-red-700 px-2 py-0.5 font-semibold text-white' : 'text-slate-300'}`}
        >
          Live system: {liveState} · controls locked
        </span>
        <button className="btn btn-plain btn-sm" onClick={onChoose}>Sessions</button>
        <button className="btn btn-cyan btn-sm" onClick={run('Exit replay', api.closeReplay)}>Exit replay</button>
      </div>
      <div className="mt-2 flex items-center gap-2">
        <button className="btn btn-plain btn-sm" aria-label="Back one frame" disabled={shown <= 0} onClick={run('Step', () => api.step(-1))}>−1</button>
        <button className="btn btn-go btn-sm w-16" onClick={run(playing ? 'Pause' : 'Play', playing ? api.pause : () => api.play())}>
          {playing ? 'Pause' : 'Play'}
        </button>
        <button className="btn btn-plain btn-sm" aria-label="Forward one frame" disabled={shown >= end - step / 2} onClick={run('Step', () => api.step(1))}>+1</button>
        <div className="relative flex-1 pb-1.5">
          <input
            type="range" aria-label="Replay position" className="block w-full accent-violet-400"
            min={0} max={end} step={step} value={position}
            aria-valuetext={`${clock(position)} of ${clock(end)}`}
            onChange={(e) => scrub(Number(e.target.value))}
          />
          {/* The thumb's centre travels 8 px inside each end of the track. */}
          <div className="pointer-events-none absolute inset-x-2 bottom-0 h-1.5" data-testid="marks">
            {replay.events.map((e, i) =>
              e.type === 'state' && MARKS[e.data.state] ? (
                <span
                  key={i} title={e.data.state} className="absolute h-full w-[3px] -translate-x-1/2"
                  style={{ left: `${end ? (100 * e.time_s) / end : 0}%`, background: MARKS[e.data.state] }}
                />
              ) : null,
            )}
          </div>
        </div>
        <span className="num w-36 text-right" data-testid="replay-time">{clock(position)} / {clock(end)}</span>
        <select
          aria-label="Replay speed" className="field w-20!" value={replay.speed}
          onChange={(e) => {
            const speed = Number(e.target.value);
            void replayCommand('Speed', () => api.speed(speed));
          }}
        >
          {SPEEDS.map((s) => <option key={s} value={s}>{s}×</option>)}
        </select>
      </div>
      <div className="mt-1 flex gap-4 text-[11px] text-slate-400">
        {([['RAMP_UP', 'Start'], ['RAMP_DOWN', 'Stopping'], ['FAULT', 'Stop latched']] as const).map(([state, name]) => (
          <span key={state} className="flex items-center gap-1.5"><span className="h-2 w-[3px]" style={{ background: MARKS[state] }} />{name}</span>
        ))}
      </div>
    </section>
  );
}

const STATUS_NOTE: Partial<Record<Session['status'], string>> = {
  interrupted: 'cut short', failed: 'failed', missing: 'file missing', recording: 'recording',
};

/** Not a modal dialog: Quick Stop must stay within reach. */
function Picker({ onClose }: { onClose: () => void }) {
  const [list, setList] = useState<Sessions | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [opening, setOpening] = useState(false);
  useEffect(() => {
    api.sessions().then(setList, (e: Error) => setError(e.message));
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose();
    addEventListener('keydown', onKey);
    return () => removeEventListener('keydown', onKey);
    // Loaded once each time the list is opened.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const open = async (session: Session) => {
    setOpening(true);
    const opened = await replayCommand('Replay', () => api.openReplay(session.id));
    setOpening(false);
    if (opened) onClose();
  };
  return (
    <section
      aria-label="Recorded sessions" data-testid="sessions"
      className="panel absolute right-0 top-full z-20 mt-1 max-h-[420px] w-[820px] shadow-2xl"
    >
      <header className="panel-title">
        <h2>Recorded sessions</h2>
        <button aria-label="Close session list" className="px-1 text-sm" onClick={onClose}>×</button>
      </header>
      <div className="min-h-0 overflow-y-auto p-3">
        {error && <p role="alert" className="text-red-300">{error}</p>}
        {!list && !error && <p className="text-slate-400">Reading the recordings folder…</p>}
        {list?.sessions.length === 0 && <p className="text-slate-300">Nothing recorded yet. Use Record to save a session.</p>}
        {!!list?.sessions.length && (
          <table className="w-full text-left text-xs">
            <thead className="text-slate-400">
              <tr>{['Name', 'Recorded', 'Length', 'Mode', 'Sea state', ''].map((h) => <th key={h} className="pb-1.5 pr-3 font-normal">{h}</th>)}</tr>
            </thead>
            <tbody>
              {list.sessions.map((s) => (
                <tr key={s.id} className="border-t border-line">
                  <td className="max-w-48 truncate py-1.5 pr-3 font-semibold" title={s.file}>{s.name}</td>
                  <td className="num whitespace-nowrap pr-3">{new Date(s.started_at).toLocaleString()}</td>
                  <td className="num pr-3">{clock(s.duration_s, 0)}</td>
                  <td className="pr-3">{s.mode === 'live' ? 'Live' : 'Shadow'}</td>
                  <td className="pr-3">{s.sea_state ? describeSea(s.sea_state) : 'none'}</td>
                  <td className="whitespace-nowrap text-right">
                    {STATUS_NOTE[s.status] && <span className="mr-2 text-amber-300">{STATUS_NOTE[s.status]}</span>}
                    <button
                      className="btn btn-cyan btn-sm inline-flex!" aria-label={`Replay ${s.name}`}
                      disabled={opening || s.frames === 0 || s.status === 'missing' || s.status === 'recording'}
                      onClick={() => void open(s)}
                    >
                      Open
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {list?.problems.map((p) => <p key={p.file} className="mt-2 text-xs text-amber-300">{p.file}: {p.message}</p>)}
        {list && <p className="mt-3 break-all text-[11px] text-slate-400">Copy .h5 files from another PC into {list.folder} to replay them here.</p>}
      </div>
    </section>
  );
}
