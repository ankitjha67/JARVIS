import { useEffect, useRef, useState } from 'react';
import type { TrafficReport } from './protocol';
import { coreFetch } from './socket';

const TILE = 256;
const css = (name: string) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
// Web Mercator: longitude/latitude to world pixels at a zoom level.
const worldX = (lon: number, z: number) => ((lon + 180) / 360) * TILE * 2 ** z;
const worldY = (lat: number, z: number) => {
  const s = Math.sin((Math.max(-85, Math.min(85, lat)) * Math.PI) / 180);
  return (0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI)) * TILE * 2 ** z;
};

/** A live map: provider tiles fetched through the core (keys never reach this window), with incidents drawn on top. */
export function TrafficMap({ report, tall = false }: { report: TrafficReport; tall?: boolean }) {
  const ref = useRef<HTMLCanvasElement>(null);
  const tiles = useRef(new Map<string, ImageBitmap | null>());
  const [tick, setTick] = useState(0);
  const [w, s, e, n] = report.bbox;
  const cx = (w + e) / 2, cy = (s + n) / 2;

  useEffect(() => {
    const canvas = ref.current;
    const ctx = canvas?.getContext('2d');
    if (!canvas || !ctx) return;
    let raf = 0;
    let alive = true;
    const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    const draw = (now: number) => {
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const W = canvas.clientWidth, H = canvas.clientHeight;
      if (!W || !H) { raf = requestAnimationFrame(draw); return; }
      if (canvas.width !== Math.round(W * dpr) || canvas.height !== Math.round(H * dpr)) { canvas.width = Math.round(W * dpr); canvas.height = Math.round(H * dpr); }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      // The zoom at which the reported area just fills the canvas.
      let z = 16;
      while (z > 3 && (worldX(e, z) - worldX(w, z) > W || worldY(s, z) - worldY(n, z) > H)) z -= 1;
      const ox = worldX(cx, z) - W / 2, oy = worldY(cy, z) - H / 2;
      const px = (lon: number) => worldX(lon, z) - ox;
      const py = (lat: number) => worldY(lat, z) - oy;

      ctx.fillStyle = css('--panel-solid') || '#071628';
      ctx.fillRect(0, 0, W, H);
      const max = 2 ** z;
      for (const layer of ['base', 'traffic'] as const) {
        for (let tx = Math.floor(ox / TILE); tx * TILE < ox + W; tx++) {
          for (let ty = Math.floor(oy / TILE); ty * TILE < oy + H; ty++) {
            if (ty < 0 || ty >= max) continue;
            const wrapped = ((tx % max) + max) % max;
            const key = `${layer}/${z}/${wrapped}/${ty}`;
            const have = tiles.current.get(key);
            if (have === undefined) {
              tiles.current.set(key, null);
              coreFetch(`/api/map/tile/${key}`)
                .then((r) => (r.ok ? r.blob() : Promise.reject(new Error(String(r.status)))))
                .then((b) => createImageBitmap(b))
                .then((bitmap) => { if (alive) { tiles.current.set(key, bitmap); setTick((t) => t + 1); } })
                .catch(() => { /* no provider for this layer: the incident lines still draw on the plain ground */ });
            } else if (have) {
              // Muted so the map sits in the HUD rather than on top of it; the traffic overlay keeps its colours.
              ctx.filter = layer === 'base' ? 'grayscale(0.85) brightness(0.5) contrast(1.25)' : 'saturate(1.3)';
              ctx.globalAlpha = layer === 'base' ? 1 : 0.85;
              ctx.drawImage(have, tx * TILE - ox, ty * TILE - oy, TILE, TILE);
              ctx.filter = 'none';
              ctx.globalAlpha = 1;
            }
          }
        }
      }
      const color = { warning: css('--danger'), caution: css('--amber'), info: css('--ion-bright') };
      const pulse = still ? 0.6 : 0.5 + 0.5 * Math.sin(now / 420);
      ctx.lineCap = 'round';
      ctx.lineJoin = 'round';
      for (const item of report.items) {
        const c = color[item.severity] ?? color.info;
        if (item.geometry.length > 1) {
          ctx.beginPath();
          item.geometry.forEach(([lon, lat], i) => (i === 0 ? ctx.moveTo(px(lon), py(lat)) : ctx.lineTo(px(lon), py(lat))));
          ctx.strokeStyle = c;
          ctx.shadowColor = c;
          ctx.shadowBlur = 10;
          ctx.lineWidth = item.severity === 'warning' ? 4 : 3;
          ctx.globalAlpha = 0.9;
          ctx.stroke();
          ctx.shadowBlur = 0;
        }
        const x = px(item.lon), y = py(item.lat);
        ctx.globalAlpha = 1;
        ctx.fillStyle = c;
        ctx.beginPath(); ctx.arc(x, y, 3.5, 0, Math.PI * 2); ctx.fill();
        if (item.severity !== 'info') {
          ctx.globalAlpha = 0.7 * (1 - pulse);
          ctx.strokeStyle = c;
          ctx.lineWidth = 1.5;
          ctx.beginPath(); ctx.arc(x, y, 5 + pulse * 9, 0, Math.PI * 2); ctx.stroke();
        }
      }
      ctx.globalAlpha = 1;
      // You are here.
      ctx.strokeStyle = css('--text');
      ctx.lineWidth = 1.5;
      const hx = px(report.center[1]), hy = py(report.center[0]);
      ctx.beginPath(); ctx.arc(hx, hy, 6, 0, Math.PI * 2); ctx.moveTo(hx - 10, hy); ctx.lineTo(hx + 10, hy); ctx.moveTo(hx, hy - 10); ctx.lineTo(hx, hy + 10); ctx.stroke();
      if (!still) raf = requestAnimationFrame(draw);
    };
    raf = requestAnimationFrame(draw);
    return () => { alive = false; cancelAnimationFrame(raf); };
    // `tick` redraws once when a tile arrives for viewers who asked for no motion.
  }, [report, cx, cy, w, s, e, n, tick]);

  const worst = report.items.filter((i) => i.severity !== 'info').length;
  return (
    <canvas ref={ref} className={`traffic-map${tall ? ' traffic-map--tall' : ''}`} role="img"
      aria-label={`Map of ${report.place}: ${report.incidents} incidents, ${report.closures} closures, ${worst} serious`} />
  );
}

export function TrafficTiles({ report }: { report: TrafficReport }) {
  return (
    <div className="desk-stats">
      <div className={`desk-stat${(report.congestion_pct ?? 0) >= 40 ? ' desk-stat--bad' : (report.congestion_pct ?? 0) >= 20 ? ' desk-stat--warn' : ''}`}>
        <b>{report.congestion_pct === null ? '—' : `${Math.round(report.congestion_pct)}%`}</b><span>slower than free flow</span>
      </div>
      <div className="desk-stat"><b>{report.incidents}</b><span>incidents</span></div>
      <div className={`desk-stat${report.closures ? ' desk-stat--warn' : ''}`}><b>{report.closures}</b><span>closures</span></div>
      <div className="desk-stat"><b>{report.slowest ? `${Math.round(report.slowest.speed_kmh)}` : '—'}</b><span>{report.slowest ? `km/h · ${report.slowest.road}` : 'slowest road'}</span></div>
    </div>
  );
}

export function RoadBars({ report }: { report: TrafficReport }) {
  if (report.roads.length === 0) return null;
  const peak = Math.max(10, ...report.roads.map((r) => r.delay_pct));
  return (
    <figure className="traffic-roads">
      <figcaption>How jammed, road by road</figcaption>
      <ol>
        {report.roads.slice(0, 8).map((r) => (
          <li key={r.name}>
            <span>{r.name}</span>
            <i aria-hidden="true"><b style={{ width: `${Math.max(3, (r.delay_pct / peak) * 100)}%` }} className={r.delay_pct >= 50 ? 'is-bad' : r.delay_pct >= 25 ? 'is-warn' : ''} /></i>
            <em>{Math.round(r.speed_kmh)} km/h<span className="sr-only">, {Math.round(r.delay_pct)}% slower than usual</span></em>
          </li>
        ))}
      </ol>
    </figure>
  );
}
