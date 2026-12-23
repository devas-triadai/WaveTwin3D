import { MotionPanel } from './panels/MotionPanel';
import { SafetyPanel } from './panels/SafetyPanel';
import { SessionBar } from './panels/SessionBar';
import { SeaStatePanel } from './panels/SeaStatePanel';
import { StatusBar, StatusFooter } from './panels/StatusBar';
import { HeatmapPanel } from './panels/HeatmapPanel';
import { ScopePanel } from './panels/ScopePanel';
import { Viewport } from './scene/Viewport';

export function App() {
  return (
    <div className="flex h-full min-h-[640px] min-w-[1100px] flex-col gap-2 p-2 pb-0">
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
          <Viewport />
          <div className="flex h-[290px] shrink-0 gap-2">
            <HeatmapPanel />
            <ScopePanel />
          </div>
        </main>
      </div>
      <StatusFooter />
    </div>
  );
}
