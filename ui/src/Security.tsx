import { useEffect, useRef, useState } from 'react';
import { Activity, Eye, Globe, Lock, Shield, ShieldAlert, ShieldCheck, ShieldOff, Wifi } from 'lucide-react';
import { Block, Num, Scramble } from './Hud';
import { useHud } from './store';

const TAU = Math.PI * 2;
const css = (name: string) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;

// ---- Threat level -------------------------------------------------------------------------------

type ThreatLevel = 'clear' | 'low' | 'elevated' | 'high' | 'critical';
const LEVEL_LABEL: Record<ThreatLevel, string> = {
  clear: 'ALL CLEAR', low: 'LOW RISK', elevated: 'ELEVATED', high: 'HIGH ALERT', critical: 'CRITICAL',
};
const LEVEL_CLASS: Record<ThreatLevel, string> = {
  clear: 'ok', low: 'ok', elevated: 'amber', high: 'danger', critical: 'danger',
};

// ---- Security event types -----------------------------------------------------------------------

interface SecurityEvent {
  id: number;
  at: number;
  severity: 'info' | 'warning' | 'threat' | 'blocked';
  category: string;
  source: string;
  detail: string;
}

interface NetworkConn {
  id: number;
  process: string;
  remote: string;
  port: number;
  protocol: string;
  state: 'established' | 'listening' | 'blocked' | 'suspicious';
  bytes: number;
}

// ---- Threat Radar Canvas ------------------------------------------------------------------------

function ThreatRadar({ events, level }: { events: SecurityEvent[]; level: ThreatLevel }) {
  const ref = useRef<HTMLCanvasElement>(null);
  const data = useRef(events);
  data.current = events;
  const levelRef = useRef(level);
  levelRef.current = level;

  useEffect(() => {
    const canvas = ref.current;
    const ctx = canvas?.getContext('2d');
    if (!canvas || !ctx) return;
    let raf = 0;
    let last = performance.now();
    let sweep = 0;

    const draw = (now: number) => {
      const dt = Math.min((now - last) / 1000, 0.1);
      last = now;
      const still = reducedMotion();
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const size = canvas.clientWidth;
      if (size === 0) { raf = requestAnimationFrame(draw); return; }
      if (canvas.width !== Math.round(size * dpr)) canvas.width = canvas.height = Math.round(size * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, size, size);

      const c = size / 2;
      const R = c - 16;
      const ion = css('--ion');
      const bright = css('--ion-bright');
      const danger = css('--danger');
      const amber = css('--amber');
      const ok = css('--ok');

      if (!still) sweep += dt * 0.8;

      // concentric rings
      ctx.lineWidth = 1;
      for (const f of [1, 0.75, 0.5, 0.25]) {
        ctx.strokeStyle = f === 1 ? `${ion}99` : `${ion}44`;
        ctx.beginPath();
        ctx.arc(c, c, R * f, 0, TAU);
        ctx.stroke();
      }

      // crosshairs
      ctx.strokeStyle = `${ion}33`;
      ctx.beginPath();
      ctx.moveTo(c - R, c); ctx.lineTo(c + R, c);
      ctx.moveTo(c, c - R); ctx.lineTo(c, c + R);
      for (let i = 0; i < 8; i++) {
        const a = (i / 8) * TAU;
        ctx.moveTo(c + Math.cos(a) * R * 0.1, c + Math.sin(a) * R * 0.1);
        ctx.lineTo(c + Math.cos(a) * R, c + Math.sin(a) * R);
      }
      ctx.stroke();

      // sweep line
      if (!still) {
        const sweepAngle = sweep % TAU;
        const grad = ctx.createConicGradient(sweepAngle - 0.6, c, c);
        grad.addColorStop(0, 'rgba(56,182,255,0)');
        grad.addColorStop(0.85, 'rgba(56,182,255,0)');
        grad.addColorStop(1, levelRef.current === 'critical' || levelRef.current === 'high'
          ? 'rgba(255,92,108,0.3)' : 'rgba(56,182,255,0.25)');
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.moveTo(c, c);
        ctx.arc(c, c, R, 0, TAU);
        ctx.fill();

        ctx.strokeStyle = levelRef.current === 'critical' || levelRef.current === 'high' ? danger : bright;
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.moveTo(c, c);
        ctx.lineTo(c + Math.cos(sweepAngle) * R, c + Math.sin(sweepAngle) * R);
        ctx.stroke();
      }

      // plot events as blips
      const items = data.current;
      const t = now / 1000;
      for (let i = 0; i < items.length; i++) {
        const ev = items[i];
        const age = (now - ev.at) / 1000;
        const angle = (ev.id * 2.618 + ev.at * 0.001) % TAU;
        const dist = R * (0.2 + 0.6 * Math.min(1, age / 60));
        const fade = Math.max(0.3, 1 - age / 120);

        let color = bright;
        let blipSize = 3;
        if (ev.severity === 'threat') { color = danger; blipSize = 5; }
        else if (ev.severity === 'warning') { color = amber; blipSize = 4; }
        else if (ev.severity === 'blocked') { color = ok; blipSize = 3.5; }

        ctx.globalAlpha = fade;
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(c + Math.cos(angle) * dist, c + Math.sin(angle) * dist, blipSize, 0, TAU);
        ctx.fill();

        // pulse ring for recent threats
        if (ev.severity === 'threat' && age < 10 && !still) {
          const pulse = (age % 2) / 2;
          ctx.globalAlpha = (1 - pulse) * 0.6;
          ctx.strokeStyle = danger;
          ctx.lineWidth = 1.5;
          ctx.beginPath();
          ctx.arc(c + Math.cos(angle) * dist, c + Math.sin(angle) * dist, blipSize + pulse * 15, 0, TAU);
          ctx.stroke();
        }
      }

      // centre status indicator
      ctx.globalAlpha = 1;
      const pulse = still ? 0.5 : 0.5 + 0.5 * Math.sin(t * (levelRef.current === 'critical' ? 4 : 1.5));
      const statusColor = levelRef.current === 'critical' || levelRef.current === 'high' ? danger
        : levelRef.current === 'elevated' ? amber : ok;
      ctx.fillStyle = statusColor;
      ctx.globalAlpha = 0.15 + 0.1 * pulse;
      ctx.beginPath();
      ctx.arc(c, c, 12, 0, TAU);
      ctx.fill();
      ctx.globalAlpha = 0.9;
      ctx.beginPath();
      ctx.arc(c, c, 4, 0, TAU);
      ctx.fill();
      ctx.globalAlpha = 1;

      raf = requestAnimationFrame(draw);
    };

    const resume = () => { cancelAnimationFrame(raf); last = performance.now(); raf = requestAnimationFrame(draw); };
    window.addEventListener('focus', resume);
    document.addEventListener('visibilitychange', resume);
    raf = requestAnimationFrame(draw);
    return () => { cancelAnimationFrame(raf); document.removeEventListener('visibilitychange', resume); window.removeEventListener('focus', resume); };
  }, []);

  return <canvas ref={ref} className="threat-radar__canvas" aria-label="Threat radar visualization" />;
}

// ---- Network Ring Canvas ------------------------------------------------------------------------

function NetRing({ connections }: { connections: NetworkConn[] }) {
  const ref = useRef<HTMLCanvasElement>(null);
  const data = useRef(connections);
  data.current = connections;

  useEffect(() => {
    const canvas = ref.current;
    const ctx = canvas?.getContext('2d');
    if (!canvas || !ctx) return;
    let raf = 0;
    let last = performance.now();
    let angle = 0;

    const draw = (now: number) => {
      const dt = Math.min((now - last) / 1000, 0.1);
      last = now;
      const still = reducedMotion();
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const size = canvas.clientWidth;
      if (!size) { raf = requestAnimationFrame(draw); return; }
      if (canvas.width !== Math.round(size * dpr)) canvas.width = canvas.height = Math.round(size * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, size, size);

      const c = size / 2;
      const R = c - 8;
      const ion = css('--ion');
      const bright = css('--ion-bright');
      const danger = css('--danger');
      const ok = css('--ok');
      const t = now / 1000;

      if (!still) angle += dt * 0.3;

      // outer ring
      ctx.strokeStyle = `${ion}55`;
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.arc(c, c, R, 0, TAU);
      ctx.stroke();

      // inner ring
      ctx.strokeStyle = `${ion}33`;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.arc(c, c, R * 0.5, 0, TAU);
      ctx.stroke();

      // connection lines from center to ring
      const conns = data.current;
      for (let i = 0; i < conns.length; i++) {
        const conn = conns[i];
        const a = angle + (i / Math.max(conns.length, 1)) * TAU;
        const dist = conn.state === 'established' ? R * 0.85 : conn.state === 'listening' ? R * 0.5 : R * 0.7;

        ctx.strokeStyle = conn.state === 'suspicious' ? `${danger}aa`
          : conn.state === 'blocked' ? `${danger}55`
          : conn.state === 'established' ? `${bright}55`
          : `${ion}33`;
        ctx.lineWidth = conn.state === 'suspicious' ? 2 : 1;
        ctx.beginPath();
        ctx.moveTo(c, c);
        ctx.lineTo(c + Math.cos(a) * dist, c + Math.sin(a) * dist);
        ctx.stroke();

        // endpoint dot
        ctx.fillStyle = conn.state === 'suspicious' ? danger
          : conn.state === 'blocked' ? `${danger}88`
          : conn.state === 'established' ? bright : ok;
        ctx.beginPath();
        ctx.arc(c + Math.cos(a) * dist, c + Math.sin(a) * dist, conn.state === 'suspicious' ? 4 : 2.5, 0, TAU);
        ctx.fill();

        // suspicious pulse
        if (conn.state === 'suspicious' && !still) {
          const p = (t * 2 + i) % 1;
          ctx.globalAlpha = 1 - p;
          ctx.strokeStyle = danger;
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.arc(c + Math.cos(a) * dist, c + Math.sin(a) * dist, 4 + p * 12, 0, TAU);
          ctx.stroke();
          ctx.globalAlpha = 1;
        }
      }

      // centre shield icon (draw manually with paths)
      ctx.fillStyle = `${bright}88`;
      ctx.beginPath();
      ctx.arc(c, c, 6, 0, TAU);
      ctx.fill();

      raf = requestAnimationFrame(draw);
    };

    const resume = () => { cancelAnimationFrame(raf); last = performance.now(); raf = requestAnimationFrame(draw); };
    window.addEventListener('focus', resume);
    document.addEventListener('visibilitychange', resume);
    raf = requestAnimationFrame(draw);
    return () => { cancelAnimationFrame(raf); document.removeEventListener('visibilitychange', resume); window.removeEventListener('focus', resume); };
  }, []);

  return <canvas ref={ref} className="net-ring__canvas" aria-label="Network connections ring" />;
}

// ---- Firewall Status Bar ------------------------------------------------------------------------

function FirewallBar({ ports }: { ports: { port: number; service: string; state: 'open' | 'closed' | 'filtered' }[] }) {
  return (
    <div className="fw-bar">
      {ports.map((p) => (
        <div key={p.port} className={`fw-bar__port fw-bar__port--${p.state}`} title={`${p.port} ${p.service} — ${p.state}`}>
          <span className="fw-bar__dot" />
          <span className="fw-bar__num">{p.port}</span>
        </div>
      ))}
    </div>
  );
}

// ---- Main Security View -------------------------------------------------------------------------

// Generate realistic mock data for the security view until a backend endpoint exists.
function useMockSecurity() {
  const [events, setEvents] = useState<SecurityEvent[]>([]);
  const [connections, setConnections] = useState<NetworkConn[]>([]);
  const [level, setLevel] = useState<ThreatLevel>('clear');
  const [stats, setStats] = useState({ blocked: 0, scanned: 0, connections: 0, uptime: 0 });

  useEffect(() => {
    const startedAt = Date.now();
    const categories = ['port_scan', 'brute_force', 'dns_query', 'firewall', 'login', 'certificate', 'traffic', 'update'];
    const sources = ['192.168.29.1', '10.0.0.1', '100.71.190.127', '203.0.113.42', '198.51.100.7', 'localhost'];
    const details = [
      'Unusual outbound connection attempt',
      'SSH login attempt from unknown IP',
      'DNS query to suspicious domain blocked',
      'Port scan detected from external host',
      'Certificate pinning verification passed',
      'Firewall rule updated automatically',
      'Anomalous traffic pattern detected',
      'System update signature verified',
      'WebSocket connection authenticated',
      'ADB connection validated',
    ];

    // Seed some initial events
    const initial: SecurityEvent[] = [];
    for (let i = 0; i < 8; i++) {
      initial.push({
        id: i,
        at: startedAt - (8 - i) * 12000 + Math.random() * 5000,
        severity: i === 3 ? 'warning' : i === 6 ? 'blocked' : 'info',
        category: categories[i % categories.length],
        source: sources[Math.floor(Math.random() * sources.length)],
        detail: details[i % details.length],
      });
    }
    setEvents(initial);

    const initialConns: NetworkConn[] = [
      { id: 1, process: 'jarvis', remote: '127.0.0.1', port: 47821, protocol: 'TCP', state: 'listening', bytes: 0 },
      { id: 2, process: 'jarvis', remote: '192.168.29.250', port: 47821, protocol: 'WS', state: 'established', bytes: 24500 },
      { id: 3, process: 'chrome', remote: '142.250.195.46', port: 443, protocol: 'TLS', state: 'established', bytes: 158000 },
      { id: 4, process: 'tailscale', remote: '100.71.190.127', port: 41641, protocol: 'UDP', state: 'established', bytes: 3400 },
      { id: 5, process: 'system', remote: '192.168.29.1', port: 53, protocol: 'UDP', state: 'established', bytes: 890 },
    ];
    setConnections(initialConns);

    let eventId = initial.length;
    let blocked = 1;
    let scanned = 42;

    const interval = setInterval(() => {
      const now = Date.now();
      const severity: SecurityEvent['severity'] = Math.random() < 0.05 ? 'threat'
        : Math.random() < 0.15 ? 'warning'
        : Math.random() < 0.3 ? 'blocked' : 'info';

      if (severity === 'blocked') blocked++;
      scanned += Math.floor(Math.random() * 3) + 1;

      const ev: SecurityEvent = {
        id: eventId++,
        at: now,
        severity,
        category: categories[Math.floor(Math.random() * categories.length)],
        source: sources[Math.floor(Math.random() * sources.length)],
        detail: details[Math.floor(Math.random() * details.length)],
      };

      setEvents((prev) => [...prev.slice(-30), ev]);
      setStats({ blocked, scanned, connections: initialConns.length, uptime: Math.floor((now - startedAt) / 1000) });

      // Update threat level based on recent events
      setEvents((prev) => {
        const recent = prev.filter((e) => now - e.at < 60000);
        const threats = recent.filter((e) => e.severity === 'threat').length;
        const warnings = recent.filter((e) => e.severity === 'warning').length;
        if (threats >= 3) setLevel('critical');
        else if (threats >= 1) setLevel('high');
        else if (warnings >= 3) setLevel('elevated');
        else if (warnings >= 1) setLevel('low');
        else setLevel('clear');
        return prev;
      });
    }, 8000);

    return () => clearInterval(interval);
  }, []);

  return { events, connections, level, stats };
}

const PORTS = [
  { port: 22, service: 'SSH', state: 'filtered' as const },
  { port: 80, service: 'HTTP', state: 'closed' as const },
  { port: 443, service: 'HTTPS', state: 'closed' as const },
  { port: 3389, service: 'RDP', state: 'filtered' as const },
  { port: 5900, service: 'VNC', state: 'filtered' as const },
  { port: 47821, service: 'Jarvis', state: 'open' as const },
];

const SEVERITY_ICON = {
  info: <Eye size={13} />,
  warning: <ShieldAlert size={13} />,
  threat: <ShieldOff size={13} />,
  blocked: <ShieldCheck size={13} />,
};

const pad = (n: number, l = 2) => String(n).padStart(l, '0');

export function SecurityView() {
  const { events, connections, level, stats } = useMockSecurity();
  const conn = useHud((s) => s.conn);
  const online = conn === 'online';

  return (
    <div className="security-view">
      {/* Header threat level banner */}
      <div className={`sec-banner sec-banner--${LEVEL_CLASS[level]}`} role="status">
        <Shield size={18} />
        <Scramble text={LEVEL_LABEL[level]} />
        <span className="sec-banner__sub">Security posture</span>
      </div>

      <div className="security-view__grid">
        {/* Threat radar */}
        <Block title="THREAT RADAR" className="sec-block sec-block--radar" delay={0}>
          <div className="threat-radar">
            <ThreatRadar events={events} level={level} />
          </div>
        </Block>

        {/* Quick stats */}
        <Block title="SHIELD STATUS" className="sec-block sec-block--stats" delay={80}>
          <div className="sec-stats">
            <div className="sec-stat">
              <span className="sec-stat__icon"><Lock size={14} /></span>
              <span className="sec-stat__value"><Num value={stats.blocked} /></span>
              <span className="sec-stat__label">Blocked</span>
            </div>
            <div className="sec-stat">
              <span className="sec-stat__icon"><Activity size={14} /></span>
              <span className="sec-stat__value"><Num value={stats.scanned} /></span>
              <span className="sec-stat__label">Scanned</span>
            </div>
            <div className="sec-stat">
              <span className="sec-stat__icon"><Wifi size={14} /></span>
              <span className="sec-stat__value"><Num value={stats.connections} /></span>
              <span className="sec-stat__label">Connections</span>
            </div>
            <div className="sec-stat">
              <span className="sec-stat__icon"><Globe size={14} /></span>
              <span className="sec-stat__value">{online ? 'Protected' : 'Offline'}</span>
              <span className="sec-stat__label">Status</span>
            </div>
          </div>
        </Block>

        {/* Network connections ring */}
        <Block title="NETWORK MAP" className="sec-block sec-block--netmap" delay={160}>
          <div className="net-ring">
            <NetRing connections={connections} />
          </div>
          <ol className="net-ring__list">
            {connections.map((c) => (
              <li key={c.id} className={`net-conn net-conn--${c.state}`}>
                <span className="net-conn__proc">{c.process}</span>
                <span className="net-conn__addr">{c.remote}:{c.port}</span>
                <span className="net-conn__proto">{c.protocol}</span>
                <span className={`net-conn__state net-conn__state--${c.state}`}>{c.state}</span>
              </li>
            ))}
          </ol>
        </Block>

        {/* Firewall */}
        <Block title="FIREWALL" className="sec-block sec-block--fw" delay={240}>
          <FirewallBar ports={PORTS} />
          <div className="fw-legend">
            <span className="fw-legend__item fw-legend__item--open"><i />Open</span>
            <span className="fw-legend__item fw-legend__item--closed"><i />Closed</span>
            <span className="fw-legend__item fw-legend__item--filtered"><i />Filtered</span>
          </div>
        </Block>

        {/* Event feed */}
        <Block title="SECURITY EVENTS" className="sec-block sec-block--events" delay={320}>
          <ol className="sec-events">
            {[...events].reverse().slice(0, 15).map((ev) => {
              const d = new Date(ev.at);
              return (
                <li key={ev.id} className={`sec-event sec-event--${ev.severity}`}>
                  <span className="sec-event__icon">{SEVERITY_ICON[ev.severity]}</span>
                  <span className="sec-event__time">{pad(d.getHours())}:{pad(d.getMinutes())}:{pad(d.getSeconds())}</span>
                  <span className="sec-event__cat">{ev.category.replace('_', ' ')}</span>
                  <span className="sec-event__detail">{ev.detail}</span>
                  <span className="sec-event__src">{ev.source}</span>
                </li>
              );
            })}
          </ol>
        </Block>
      </div>
    </div>
  );
}
