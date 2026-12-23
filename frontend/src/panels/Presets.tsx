import { useEffect, useState } from 'react';
import { api, type Preset, type SeaState } from '../protocol/api';
import { replayCommand, useHmi } from '../state/store';

/** Saved sea states. Loading one only fills in the form: it still needs a preflight check. */
export function Presets({ sea, onLoad }: { sea: SeaState; onLoad: (sea: SeaState) => void }) {
  const [presets, setPresets] = useState<Preset[]>([]);
  const [name, setName] = useState('');
  const [deleting, setDeleting] = useState(false);
  const connected = useHmi((s) => s.link === 'live');
  const same = presets.find((p) => p.name.toLowerCase() === name.trim().toLowerCase());

  const refresh = async () => setPresets((await api.presets()).presets);
  useEffect(() => {
    if (connected) void refresh().catch(() => undefined);
  }, [connected]);

  const save = () =>
    replayCommand('Save preset', async () => {
      await api.savePreset(name.trim(), sea, !!same);
      await refresh();
    });
  const remove = (preset: Preset) =>
    replayCommand('Delete preset', async () => {
      await api.deletePreset(preset.id);
      setName('');
      await refresh();
    });

  return (
    <div className="mb-2.5 space-y-1.5 border-b border-line pb-3">
      <select
        aria-label="Load preset" className="field" value={same?.id ?? ''} disabled={presets.length === 0}
        onChange={(e) => {
          const preset = presets.find((p) => p.id === Number(e.target.value));
          if (preset) { setName(preset.name); setDeleting(false); onLoad(preset.sea_state); }
        }}
      >
        <option value="" disabled>{presets.length ? 'Load a preset…' : 'No presets saved yet'}</option>
        {presets.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
      </select>
      <div className="flex gap-1.5">
        <input
          aria-label="Preset name" className="field" placeholder="Name for these settings" maxLength={80} value={name}
          onChange={(e) => { setName(e.target.value); setDeleting(false); }}
        />
        <button className="btn btn-plain btn-sm shrink-0" disabled={!connected || !name.trim()} onClick={() => void save()}>
          {same ? 'Overwrite' : 'Save'}
        </button>
        {same && (
          <button
            className={`btn btn-sm shrink-0 ${deleting ? 'btn-soft' : 'btn-plain'}`} disabled={!connected}
            onClick={() => { if (deleting) void remove(same); setDeleting(!deleting); }}
          >
            {deleting ? 'Confirm' : 'Delete'}
          </button>
        )}
      </div>
    </div>
  );
}
