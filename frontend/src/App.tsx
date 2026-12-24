import { useState } from 'react';
import { MotionPanel } from './panels/MotionPanel';
import { SafetyPanel } from './panels/SafetyPanel';
import { SessionBar } from './panels/SessionBar';
import { SeaStatePanel } from './panels/SeaStatePanel';
import { StatusBar, StatusFooter } from './panels/StatusBar';
import { HeatmapPanel } from './panels/HeatmapPanel';
import { ScopePanel } from './panels/ScopePanel';
import { PaddleSetup } from './panels/PaddleSetup';
import { Viewport } from './scene/Viewport';

const TABS = ['Basin', 'Paddle Setup'] as const;

export function App() {
  const [tab, setTab] = useState<(typeof TABS)[number]>('Basin');
  return (
    <div className="flex h-full min-h-[560px] min-w-[1100px] flex-col gap-2 p-2 pb-0 short:gap-1.5">
      <StatusBar />
      <SessionBar />
      <div className="flex min-h-0 flex-1 gap-2">
        <aside className="flex w-[330px] shrink-0 flex-col gap-2">
          <div className="panel min-h-0 flex-1">
            <div className="min-h-0 flex-1 overflow-y-auto">
              <SeaStatePanel />
              <SafetyPanel />
            </div>
          </div>
          <MotionPanel />
        </aside>
        <main className="flex min-w-0 flex-1 flex-col gap-2">
          <nav role="tablist" aria-label="Main view" className="flex shrink-0 gap-1">
            {TABS.map((name) => (
              <button
                key={name} role="tab" aria-selected={tab === name} onClick={() => setTab(name)}
                className="h-7 rounded border border-line bg-well px-3 text-xs text-slate-300 hover:border-cyan-500 aria-selected:border-cyan-500 aria-selected:bg-cyan-900 aria-selected:font-semibold aria-selected:text-white"
              >
                {name}
              </button>
            ))}
          </nav>
          {tab === 'Basin' ? (
            <>
              <Viewport />
              <div className="flex h-[clamp(222px,30vh,440px)] shrink-0 gap-2">
                <HeatmapPanel />
                <ScopePanel />
              </div>
            </>
          ) : (
            <PaddleSetup />
          )}
        </main>
      </div>
      <StatusFooter />
    </div>
  );
}
