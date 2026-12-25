import { DriveTab } from './panels/DriveTab';
import { Notice } from './panels/Notice';
import { PaddleSetup } from './panels/PaddleSetup';
import { PreflightTab } from './panels/PreflightTab';
import { ReplayTab } from './panels/ReplayTab';
import { StatusBar, StatusFooter } from './panels/StatusBar';
import { TopNav } from './panels/TopNav';
import { useHmi } from './state/store';

const VIEWS = { preflight: PreflightTab, drive: DriveTab, setup: PaddleSetup, replay: ReplayTab };

export function App() {
  const View = VIEWS[useHmi((s) => s.tab)];
  return (
    <div className="flex h-full min-h-[560px] min-w-[1100px] flex-col gap-2 p-2 pb-0 short:gap-1.5">
      <StatusBar />
      <TopNav />
      <Notice />
      <main className="flex min-h-0 flex-1 flex-col gap-2">
        <View />
      </main>
      <StatusFooter />
    </div>
  );
}
