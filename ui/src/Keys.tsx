import { useState } from 'react';
import { Check, KeyRound, Plus, Trash2 } from 'lucide-react';
import type { Settings as SettingsT } from './protocol';
import { send } from './socket';
import { useHud } from './store';
import { KEY_STORE, detectProvider, isValidName } from './text';

const patch = (p: Record<string, unknown>) => send({ type: 'settings.set', patch: p });

/** One place for every key: paste-and-detect for model providers, custom endpoints, and a vault of named keys. */
const SPEECH_KEYS = [
  { id: 'deepgram', label: 'Deepgram', help: 'console.deepgram.com → API keys' },
  { id: 'elevenlabs', label: 'ElevenLabs', help: 'elevenlabs.io → Profile → API keys' },
];

// Local model servers and the port each listens on by default. All speak the OpenAI-compatible API under /v1.
const LOCAL_SERVERS: { id: string; label: string; port: number }[] = [
  { id: 'lmstudio', label: 'LM Studio', port: 1234 }, { id: 'ollama', label: 'Ollama', port: 11434 },
  { id: 'llamacpp', label: 'llama.cpp server', port: 8080 }, { id: 'vllm', label: 'vLLM', port: 8000 },
  { id: 'jan', label: 'Jan', port: 1337 }, { id: 'localai', label: 'LocalAI', port: 8080 },
  { id: 'textgen', label: 'text-generation-webui', port: 5000 }, { id: 'koboldcpp', label: 'KoboldCpp', port: 5001 },
  { id: 'other', label: 'Other OpenAI-compatible server', port: 8000 },
];
// An address that can only be this computer or the user's own network: private and link-local ranges, the
// 100.64/10 range VPNs such as Tailscale use, one-word machine names and home-network suffixes.
export function isOwnNetwork(host: string): boolean {
  const h = host.trim().toLowerCase();
  const ip = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(h);
  if (ip) {
    const [a, b] = [Number(ip[1]), Number(ip[2])];
    return a === 10 || a === 127 || (a === 192 && b === 168) || (a === 172 && b >= 16 && b <= 31) || (a === 169 && b === 254) || (a === 100 && b >= 64 && b <= 127);
  }
  return /^[a-z0-9]([a-z0-9-]*[a-z0-9])?$/.test(h) || /\.(local|lan|home|internal|localdomain|home\.arpa|ts\.net)$/.test(h);
}

export function KeysSection({ settings }: { settings: SettingsT }) {
  const providers = useHud((s) => s.providers);
  const vault = useHud((s) => s.integrations?.vault ?? null);
  const [quick, setQuick] = useState('');
  const [quickMsg, setQuickMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [cp, setCp] = useState({ id: '', label: '', base_url: '', key: '' });
  const [cpError, setCpError] = useState('');
  const [lan, setLan] = useState({ kind: 'lmstudio', host: '', port: '1234', key: '' });
  const [lanError, setLanError] = useState('');
  const [vk, setVk] = useState({ name: '', value: '' });
  const [vkError, setVkError] = useState('');
  const guess = quick.trim() ? detectProvider(quick.trim()) : null;
  const label = (id: string) => providers.find((p) => p.id === id)?.label ?? id;
  const customs = Object.entries(settings.custom_providers).filter((e): e is [string, NonNullable<typeof e[1]>] => !!e[1]);

  const saveQuick = () => {
    const key = quick.trim();
    if (!guess) { setQuickMsg({ ok: false, text: 'This key format is not recognised. Add it under a custom provider or the vault below.' }); return; }
    if (send({ type: 'secret.set', provider: guess, value: key })) { setQuick(''); setQuickMsg({ ok: true, text: `Saved as the ${label(guess)} key.` }); }
  };

  const [speechKey, setSpeechKey] = useState<Record<string, string>>({});
  const others = (vault ?? []).filter((n) => !SPEECH_KEYS.some((k) => k.id === n));
  const addCustom = () => {
    const id = cp.id.trim().toLowerCase();
    if (!isValidName(id)) { setCpError('Id: lowercase letters, digits and underscore, starting with a letter.'); return; }
    if (providers.some((p) => p.id === id) || settings.custom_providers[id]) { setCpError('That id is already in use.'); return; }
    if (!/^https?:\/\/[^\s]+$/i.test(cp.base_url.trim())) { setCpError('Base URL must start with http:// or https:// (usually ending in /v1).'); return; }
    setCpError('');
    const key = cp.key.trim();
    if (!patch({ custom_providers: { [id]: { label: cp.label.trim() || id, base_url: cp.base_url.trim(), needs_key: !!key } } })) return;
    if (key) send({ type: 'secret.set', provider: id, value: key });
    setCp({ id: '', label: '', base_url: '', key: '' });
  };

  const addLan = () => {
    const host = lan.host.trim().replace(/^https?:\/\//i, '').replace(/[/:].*$/, '');
    const port = Number(lan.port);
    if (!host) { setLanError('Enter the other computer’s address, for example 192.168.1.50 or its name on your network.'); return; }
    if (!isOwnNetwork(host)) { setLanError('That is not an address on your own network. For a service on the internet, use “Custom model endpoints” below.'); return; }
    if (!Number.isInteger(port) || port < 1 || port > 65535) { setLanError('Port must be a number between 1 and 65535.'); return; }
    const server = LOCAL_SERVERS.find((s) => s.id === lan.kind) ?? LOCAL_SERVERS[0];
    let id = `lan_${host.replace(/[^a-z0-9]+/gi, '_').toLowerCase()}`.slice(0, 28);
    for (let n = 2; providers.some((p) => p.id === id) || settings.custom_providers[id]; n++) id = `${id.replace(/_\d+$/, '')}_${n}`;
    const key = lan.key.trim();
    setLanError('');
    if (!patch({ custom_providers: { [id]: { label: `${server.label} on ${host}`.slice(0, 40), base_url: `http://${host}:${port}/v1`, needs_key: !!key, local: true } } })) return;
    if (key) send({ type: 'secret.set', provider: id, value: key });
    setLan({ kind: lan.kind, host: '', port: String(server.port), key: '' });
  };

  const addVault = () => {
    const name = vk.name.trim().toLowerCase();
    if (!isValidName(name)) { setVkError('Name: lowercase letters, digits and underscore, starting with a letter.'); return; }
    if (providers.some((p) => p.id === name) || name === 'email') { setVkError('That name is reserved for a provider. Choose another.'); return; }
    if (!vk.value.trim()) { setVkError('Paste the key value.'); return; }
    setVkError('');
    if (send({ type: 'secret.set', provider: name, value: vk.value.trim() })) setVk({ name: '', value: '' });
  };

  return (
    <section className="card" aria-labelledby="s-keys">
      <h2 id="s-keys">API keys</h2>
      <p className="muted">Every key is stored in {KEY_STORE}. Jarvis never shows a stored key again, never sends it to a model, and masks it in logs and the audit trail.</p>

      <h3 className="card__sub">Language models</h3>
      <ul className="keycats">
        {providers.filter((p) => p.needs_key).map((p) => (
          <li key={p.id} className={p.has_key ? 'is-ok' : ''}><span>{p.label}</span><span className="muted">{p.has_key ? 'key saved' : p.key_help || 'no key'}</span></li>
        ))}
      </ul>
      <form className="field" onSubmit={(e) => { e.preventDefault(); saveQuick(); }}>
        <label htmlFor="k-quick">Paste any model-provider key</label>
        <div className="field__row">
          <input id="k-quick" type="password" autoComplete="off" spellCheck={false} value={quick} placeholder="sk-…, sk-ant-…, nvapi-…, AIza…, gsk_…, sk-or-…"
            onChange={(e) => { setQuick(e.target.value); setQuickMsg(null); }} />
          <button className="btn btn--primary" type="submit" disabled={!quick.trim()}><KeyRound size={14} aria-hidden="true" /> {guess ? `Save for ${label(guess)}` : 'Save'}</button>
        </div>
        {quickMsg ? <p className={quickMsg.ok ? 'field__help ok' : 'field__error'} role="status">{quickMsg.text}</p>
          : <p className="field__help">Jarvis recognises the provider from the key's prefix{guess ? <> — this looks like <strong>{label(guess)}</strong></> : ''}. Its best model is then chosen automatically.</p>}
      </form>

      <h3 className="card__sub">Speech services</h3>
      <p className="muted">For understanding requests and for Jarvis's voice (chosen under Voice → Speech engines). Groq and OpenAI reuse their model keys above. Wispr Flow needs no key. NVIDIA speech is not available over this API yet.</p>
      <ul className="keycats">
        {SPEECH_KEYS.map((k) => {
          const saved = vault?.includes(k.id) ?? false;
          return (
            <li key={k.id} className={saved ? 'is-ok' : ''}>
              <span>{k.label}</span>
              {saved ? (
                <span className="field__row"><span className="muted">key saved</span>
                  <button className="btn btn--icon btn--sm" aria-label={`Delete the ${k.label} key`} onClick={() => { if (window.confirm(`Delete the stored ${k.label} key?`)) send({ type: 'secret.set', provider: k.id, value: '' }); }}><Trash2 size={14} aria-hidden="true" /></button></span>
              ) : (
                <form className="field__row" onSubmit={(e) => { e.preventDefault(); const v = (speechKey[k.id] ?? '').trim(); if (v && send({ type: 'secret.set', provider: k.id, value: v })) setSpeechKey({ ...speechKey, [k.id]: '' }); }}>
                  <input type="password" autoComplete="off" spellCheck={false} aria-label={`${k.label} API key`} placeholder={k.help} value={speechKey[k.id] ?? ''} onChange={(e) => setSpeechKey({ ...speechKey, [k.id]: e.target.value })} />
                  <button className="btn" type="submit" disabled={!(speechKey[k.id] ?? '').trim()}>Save</button>
                </form>
              )}
            </li>
          );
        })}
      </ul>

      <h3 className="card__sub">A local model on another computer</h3>
      <p className="muted">Run LM Studio, Ollama or another local server on a second machine and use it from here. It counts as local: it works in Local-only privacy mode, gets the long wait a model needs to load, and Jarvis uses the model already loaded there rather than loading others. Requests travel over your own network to that machine and nowhere else.</p>
      <form className="grid-form" onSubmit={(e) => { e.preventDefault(); addLan(); }}>
        <div className="field"><label htmlFor="lan-kind">Server</label>
          <select id="lan-kind" value={lan.kind} onChange={(e) => { const s = LOCAL_SERVERS.find((x) => x.id === e.target.value) ?? LOCAL_SERVERS[0]; setLan({ ...lan, kind: s.id, port: String(s.port) }); }}>
            {LOCAL_SERVERS.map((s) => <option key={s.id} value={s.id}>{s.label}</option>)}
          </select>
        </div>
        <div className="field"><label htmlFor="lan-port">Port</label><input id="lan-port" type="text" inputMode="numeric" value={lan.port} onChange={(e) => setLan({ ...lan, port: e.target.value })} /></div>
        <div className="field grid-form__wide"><label htmlFor="lan-host">Address of the other computer</label><input id="lan-host" type="text" spellCheck={false} value={lan.host} placeholder="192.168.1.50  or  gaming-pc" onChange={(e) => setLan({ ...lan, host: e.target.value })} /></div>
        <div className="field grid-form__wide"><label htmlFor="lan-key">API key (only if you set one on that server)</label><input id="lan-key" type="password" autoComplete="off" spellCheck={false} value={lan.key} onChange={(e) => setLan({ ...lan, key: e.target.value })} /></div>
        <button className="btn btn--primary" type="submit"><Plus size={14} aria-hidden="true" /> Add this computer</button>
      </form>
      {lanError && <p className="field__error" role="alert">{lanError}</p>}
      <p className="muted">On the other machine the server must accept connections from the network: in LM Studio turn on “Serve on Local Network”; for Ollama set <code className="mono">OLLAMA_HOST=0.0.0.0</code>; for llama.cpp start it with <code className="mono">--host 0.0.0.0</code>. Allow the port through that machine’s firewall.</p>

      <h3 className="card__sub">Custom model endpoints</h3>
      <p className="muted">Any service with an OpenAI-compatible API: Together, Fireworks, DeepSeek, Mistral, xAI, a company gateway, or a server on this machine.</p>
      {customs.length > 0 && (
        <ul className="pcards">
          {customs.map(([id, cfg]) => {
            const st = providers.find((p) => p.id === id);
            return (
              <li key={id} className={`pcard pcard--${st?.state ?? 'unknown'}`}>
                <div className="pcard__head">
                  <h4>{cfg.label}</h4><span className="tag">{id}</span>{cfg.local && <span className="tag">your network · local</span>}
                  <span className={`pcard__state pcard__state--${st?.state ?? 'unknown'}`}>{st?.state === 'ok' ? <><Check size={14} aria-hidden="true" />Ready · {st.model?.split('/').pop()}</> : st?.detail || st?.state || 'Checking…'}</span>
                  <button className="btn btn--icon btn--sm" aria-label={`Remove ${cfg.label}`}
                    onClick={() => { if (window.confirm(`Remove ${cfg.label} and its stored key?`)) { patch({ custom_providers: { [id]: null } }); send({ type: 'secret.set', provider: id, value: '' }); } }}><Trash2 size={14} aria-hidden="true" /></button>
                </div>
                <code className="pcard__detail mono">{cfg.base_url}</code>
              </li>
            );
          })}
        </ul>
      )}
      <form className="grid-form" onSubmit={(e) => { e.preventDefault(); addCustom(); }}>
        <div className="field"><label htmlFor="cp-id">Id</label><input id="cp-id" type="text" spellCheck={false} value={cp.id} placeholder="together" onChange={(e) => setCp({ ...cp, id: e.target.value })} /></div>
        <div className="field"><label htmlFor="cp-label">Display name</label><input id="cp-label" type="text" value={cp.label} placeholder="Together AI" onChange={(e) => setCp({ ...cp, label: e.target.value })} /></div>
        <div className="field grid-form__wide"><label htmlFor="cp-url">Base URL</label><input id="cp-url" type="text" spellCheck={false} value={cp.base_url} placeholder="https://api.together.xyz/v1" onChange={(e) => setCp({ ...cp, base_url: e.target.value })} /></div>
        <div className="field grid-form__wide"><label htmlFor="cp-key">API key (leave empty if none is needed)</label><input id="cp-key" type="password" autoComplete="off" spellCheck={false} value={cp.key} onChange={(e) => setCp({ ...cp, key: e.target.value })} /></div>
        <button className="btn btn--primary" type="submit"><Plus size={14} aria-hidden="true" /> Add provider</button>
      </form>
      {cpError && <p className="field__error" role="alert">{cpError}</p>}

      <h3 className="card__sub">Connectors and other keys (vault)</h3>
      <p className="muted">Named keys for anything else — a GitHub token, a Notion or Slack key, a weather API. Use one in a connected tool server by writing <code className="mono">{'${secret:name}'}</code> as the value of an environment variable or header.</p>
      {vault === null ? <p className="muted">Loading…</p> : others.length === 0 ? <p className="muted">The vault is empty.</p> : (
        <ul className="vault">
          {others.map((name) => (
            <li key={name}>
              <KeyRound size={14} aria-hidden="true" /><code className="mono">{name}</code>
              <span className="muted mono">{`\${secret:${name}}`}</span>
              <button className="btn btn--icon btn--sm" aria-label={`Delete key ${name}`} onClick={() => { if (window.confirm(`Delete the stored key “${name}”? Servers that use it will stop working.`)) send({ type: 'secret.set', provider: name, value: '' }); }}><Trash2 size={14} aria-hidden="true" /></button>
            </li>
          ))}
        </ul>
      )}
      <form className="grid-form" onSubmit={(e) => { e.preventDefault(); addVault(); }}>
        <div className="field"><label htmlFor="vk-name">Name</label><input id="vk-name" type="text" spellCheck={false} value={vk.name} placeholder="github_token" onChange={(e) => setVk({ ...vk, name: e.target.value })} /></div>
        <div className="field"><label htmlFor="vk-value">Key</label><input id="vk-value" type="password" autoComplete="off" spellCheck={false} value={vk.value} onChange={(e) => setVk({ ...vk, value: e.target.value })} /></div>
        <button className="btn btn--primary" type="submit"><Plus size={14} aria-hidden="true" /> Store key</button>
      </form>
      {vkError && <p className="field__error" role="alert">{vkError}</p>}
    </section>
  );
}
