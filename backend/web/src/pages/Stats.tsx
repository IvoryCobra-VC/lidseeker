import { useEffect, useState } from "react";
import { api } from "../api";
import type { StatsOut } from "../types";
import { EmptyState, Spinner } from "../components/States";

/** 0.4 → "24 min", 5.25 → "5.3 h", 50 → "2.1 days". */
export function formatHours(h: number | null | undefined): string {
  if (h == null) return "—";
  if (h < 1) return `${Math.max(1, Math.round(h * 60))} min`;
  if (h < 48) return `${h.toFixed(1)} h`;
  return `${(h / 24).toFixed(1)} days`;
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const monthLabel = (ym: string) => MONTHS[Number(ym.slice(5, 7)) - 1] ?? ym;

function Tile({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="card tile">
      <div className="tile-value">{value}</div>
      <div className="tile-label">{label}</div>
      {hint && <div className="tile-hint muted">{hint}</div>}
    </div>
  );
}

/** Requests per month, stacked: available / failed / still going. */
function MonthChart({ data }: { data: NonNullable<StatsOut["byMonth"]> }) {
  const W = 600;
  const H = 180;
  const top = 12;
  const base = H - 24;
  const max = Math.max(1, ...data.map((d) => d.requested));
  const slot = W / data.length;
  const bw = Math.min(28, slot - 10);
  const y = (n: number) => ((base - top) * n) / max;
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="chart" role="img" aria-label="Requests per month">
      <line x1={0} x2={W} y1={base} y2={base} className="axis" />
      <text x={0} y={top - 2} className="tick">
        {max}
      </text>
      {data.map((d, i) => {
        const x = i * slot + (slot - bw) / 2;
        const other = Math.max(0, d.requested - d.available - d.failed);
        // Bottom-up: available, failed, still going — 2px gaps between segments.
        const segs = [
          { n: d.available, cls: "seg-available" },
          { n: d.failed, cls: "seg-failed" },
          { n: other, cls: "seg-other" },
        ].filter((s) => s.n > 0);
        let yTop = base;
        return (
          <g key={d.month}>
            <title>
              {`${monthLabel(d.month)} ${d.month.slice(0, 4)}: ${d.requested} requested · ${d.available} available · ${d.failed} failed`}
            </title>
            {/* Full-height hit target, bigger than the mark. */}
            <rect x={i * slot} y={top} width={slot} height={base - top} fill="transparent" />
            {segs.map((s, k) => {
              const h = Math.max(3, y(s.n));
              const last = k === segs.length - 1;
              yTop -= h;
              // A 2px surface gap above every segment that has one stacked on it.
              return (
                <rect key={s.cls} x={x} y={yTop + (last ? 0 : 2)} width={bw}
                  height={h - (last ? 0 : 2)} rx={last ? 4 : 0} className={s.cls} />
              );
            })}
            <text x={i * slot + slot / 2} y={H - 6} textAnchor="middle" className="tick">
              {monthLabel(d.month)}
            </text>
          </g>
        );
      })}
    </svg>
  );
}

/** Ranked horizontal bars (label · bar · count). */
function BarList({ rows }: { rows: { label: string; n: number }[] }) {
  const max = Math.max(1, ...rows.map((r) => r.n));
  return (
    <div className="barlist">
      {rows.map((r) => (
        <div className="barlist-row" key={r.label} title={`${r.label}: ${r.n}`}>
          <span className="barlist-label">{r.label}</span>
          <svg className="barlist-bar" viewBox="0 0 100 10" preserveAspectRatio="none" aria-hidden>
            <rect x={0} y={1} width={Math.max(1.5, (r.n / max) * 100)} height={8} rx={2} />
          </svg>
          <span className="barlist-n">{r.n}</span>
        </div>
      ))}
    </div>
  );
}

export function Stats() {
  const [stats, setStats] = useState<StatsOut | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api
      .stats()
      .then(setStats)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : "Couldn't load stats"));
  }, []);

  if (error) return <EmptyState icon="☁️" title="Couldn't load stats" message={error} />;
  if (!stats) return <Spinner />;
  const allTime = stats.allTime ?? stats.total;
  if (allTime === 0)
    return <EmptyState icon="📊" title="No stats yet" message="Request some music and your history shows up here." />;

  const rate = stats.successRate == null ? "—" : `${Math.round(stats.successRate * 100)}%`;
  return (
    <>
      <h2 className="section-title" style={{ fontSize: 20, marginBottom: 12 }}>Stats</h2>
      <div className="tiles">
        <Tile label="Requests, all time" value={String(allTime)} />
        <Tile label="Success rate" value={rate} hint="available ÷ finished" />
        <Tile label="Typical time to ready" value={formatHours(stats.medianHoursToAvailable)} hint="median" />
        <Tile label="90% ready within" value={formatHours(stats.p90HoursToAvailable)} />
      </div>

      {stats.byMonth && stats.byMonth.length > 0 && (
        <div className="card panel">
          <div className="section-title">Requests per month</div>
          <div className="legend">
            <span><i className="sw seg-available" /> Available</span>
            <span><i className="sw seg-failed" /> Failed</span>
            <span><i className="sw seg-other" /> In progress</span>
          </div>
          <MonthChart data={stats.byMonth} />
        </div>
      )}

      {stats.failureReasons && stats.failureReasons.length > 0 && (
        <div className="card panel">
          <div className="section-title">Why requests failed</div>
          <BarList rows={stats.failureReasons.map((r) => ({ label: r.reason, n: r.n }))} />
        </div>
      )}

      {stats.topArtists && stats.topArtists.length > 0 && (
        <div className="card panel">
          <div className="section-title">Most requested artists</div>
          <BarList rows={stats.topArtists.map((a) => ({ label: a.artist, n: a.n }))} />
        </div>
      )}

      {stats.byUser && stats.byUser.length > 0 && (
        <div className="card panel">
          <div className="section-title">By user</div>
          <table className="stats-table">
            <thead>
              <tr>
                <th>User</th>
                <th>Requested</th>
                <th>Available</th>
                <th>Failed</th>
              </tr>
            </thead>
            <tbody>
              {stats.byUser.map((u) => (
                <tr key={u.username}>
                  <td>{u.username}</td>
                  <td>{u.requested}</td>
                  <td>{u.available}</td>
                  <td>{u.failed}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
