import type { ReactNode } from 'react';
import { SystemFlag } from '../protocol/frame';
import { useHmi, useShownHead } from '../state/store';

const Item = ({ label, children }: { label: string; children: ReactNode }) => (
  <div className="flex items-center gap-1.5 whitespace-nowrap">
    <span className="text-slate-400">{label}</span>
    {children}
  </div>
);

const STATE_COLOR: Record<string, string> = {
  RUNNING: 'text-green-400', RAMP_UP: 'text-green-400', ARMED: 'text-cyan-300',
  RAMP_DOWN: 'text-amber-300', FAULT: 'text-red-400', SAFE_STOP: 'text-red-400',
};

export function StatusBar() {
  const { link, segments, fps, replay } = useHmi();
  const head = useShownHead();
  const live = head !== null;
  const has = (flag: number) => live && !!(head.flags & flag);
  const cycle = useHmi((s) => s.config?.control.ethercat_cycle_us);
  const layout = segments.length ? `${segments.length}×${Math.max(...segments.map((s) => s.axes))}` : '';
  return (
    <header className="panel flex-row! flex-wrap items-center gap-x-6 gap-y-1 px-3 py-2 max-[1500px]:gap-x-3.5 max-[1500px]:text-xs short:py-1.5">
      <h1 className="text-sm font-semibold">WaveTwin 3D</h1>
      <Item label={replay ? 'Recorded status' : 'Status'}>
        <strong data-testid="state" className={live ? (STATE_COLOR[head.state] ?? 'text-slate-100') : 'text-amber-300'}>
          {live ? head.state : link.toUpperCase()}
        </strong>
      </Item>
      <Item label={replay ? 'Recorded mode' : 'Mode'}>
        <strong data-testid="mode" className={head?.mode === 'live' && !replay ? 'rounded bg-red-700 px-1.5 text-white' : 'text-cyan-300'}>
          {!live ? '–' : head.mode === 'live' ? 'LIVE' : 'SHADOW'}
        </strong>
        {has(SystemFlag.SIMULATED) && <span className="text-amber-300">(simulated values)</span>}
      </Item>
      {!replay && <Item label={`EtherCAT ${layout} at ${cycle ? 1000 / cycle : '–'} kHz`}>
        <ul className="flex gap-1" data-testid="segments">
          {segments.map((s) => {
            const good = live && s.synchronised && s.operational === s.axes;
            return (
              <li
                key={s.segment} title={`Segment ${s.segment}: ${s.operational} of ${s.axes} axes operational, ${s.synchronised ? 'synchronised' : 'not synchronised'}`}
                className={`num rounded border px-1.5 text-xs ${
                  !live ? 'border-line text-slate-500' : good ? 'border-green-700 text-green-300' : 'border-red-500 bg-red-950 text-red-200'
                }`}
              >
                S{s.segment} {s.operational}/{s.axes} {live ? (s.synchronised ? 'SYNC' : 'LOST') : '?'}
              </li>
            );
          })}
        </ul>
      </Item>}
      <Item label="AWA">
        <span className={has(SystemFlag.AWA_ACTIVE) ? 'text-cyan-300' : ''}>{!live ? '–' : has(SystemFlag.AWA_ACTIVE) ? 'ON' : 'OFF'}</span>
      </Item>
      <Item label="Drives enabled"><span className="num">{live ? `${head.drivesOperational}/${head.paddleCount}` : '–'}</span></Item>
      <Item label="Faulted">
        <span className={`num ${live && head.paddlesFaulted ? 'text-red-400' : ''}`}>{live ? head.paddlesFaulted : '–'}</span>
      </Item>
      <Item label="FPS"><span className="num inline-block w-6" data-testid="fps">{fps.toFixed(0)}</span></Item>
    </header>
  );
}

export function StatusFooter() {
  const { link, config } = useHmi();
  const head = useShownHead();
  const live = head !== null;
  const value = (text: string) => <span className="num text-slate-200">{live ? text : '–'}</span>;
  return (
    <footer className="flex shrink-0 flex-wrap gap-x-5 border-t border-line px-1 py-1.5 text-xs text-slate-400">
      <span>{config?.basin.name ?? 'No basin loaded'}</span>
      <span>Backend {link === 'live' ? <span className="text-green-400">CONNECTED</span> : <span className="text-amber-300">{link.toUpperCase()}</span>}</span>
      <span>Telemetry {value(`${head?.rateHz.toFixed(1)} Hz`)}</span>
      <span>Frames lost {value(String(head?.dropped))}</span>
      <span>Sync jitter {value(`${head?.jitterUs.toFixed(1)} µs`)}</span>
      <span>Cycle time {value(`${head?.execUs.toFixed(0)} µs`)}</span>
      <span>Working counter errors {value(String(head?.wkcErrors))}</span>
      <span>Safety chain {value(head && head.flags & SystemFlag.SAFETY_CLOSED ? 'closed' : 'OPEN')}</span>
      <span>Wave time {value(`${head?.waveTimeS.toFixed(1)} s`)}</span>
    </footer>
  );
}
