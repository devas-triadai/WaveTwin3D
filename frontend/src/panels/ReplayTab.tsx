import { Viewport } from '../scene/Viewport';
import { useHmi } from '../state/store';
import { HeatmapPanel } from './HeatmapPanel';
import { ScopePanel } from './ScopePanel';
import { Player, SessionList } from './Sessions';

/** The list of recordings, or the recording that is open. */
export function ReplayTab() {
  const replay = useHmi((s) => s.replay);
  if (!replay) return <SessionList />;
  return (
    <>
      <Player replay={replay} />
      <Viewport />
      <div className="flex h-[clamp(200px,27vh,400px)] shrink-0 gap-2">
        <HeatmapPanel />
        <ScopePanel />
      </div>
    </>
  );
}
