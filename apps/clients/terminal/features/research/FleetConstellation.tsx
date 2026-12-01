import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type {
  ResearchEvent,
  ResearchHypothesis,
  ResearchSeat,
  ResearchSessionSummary,
} from "../../src/generated/asterion/lab_pb";
import { type MessageValues, translate } from "../../src/i18n";

const t = (key: string, values?: MessageValues) =>
  translate("asterion.terminal.research", key, values);

type ClusterKey = "thinker" | "barrier" | "builder" | "red_team";

interface ClusterDef {
  key: ClusterKey;
  code: string;
  label: string;
  side: "left" | "right";
  stages: string[];
  roles: string[];
  filterStage: "proposed" | "screening" | "building" | "rejected";
}

interface NodeItem {
  id: string;
  kind: "seat" | "hypothesis";
  cluster: ClusterKey;
  title: string;
  subtitle: string;
  badge?: string;
  active: boolean;
  tone?: "ok" | "danger" | "attention";
  hypothesisId?: string;
  selected: boolean;
}

interface RayGeometry {
  id: string;
  cluster: ClusterKey;
  d: string;
  midX: number;
  midY: number;
  endX: number;
  endY: number;
  active: boolean;
  highlighted: boolean;
}

const MAX_NODES_PER_CLUSTER = 6;

function formatRelative(ms: bigint): string {
  const n = Number(ms);
  if (!Number.isFinite(n) || n <= 0) return "";
  const sec = Math.max(0, Math.floor((Date.now() - n) / 1000));
  if (sec < 60) return t("{n}s 前", { n: sec });
  const min = Math.floor(sec / 60);
  if (min < 60) return t("{n}m 前", { n: min });
  const hr = Math.floor(min / 60);
  return t("{n}h 前", { n: hr });
}

function compactMetricsLine(metrics: Record<string, number>, fallback: string): string {
  const parts: string[] = [];
  if (typeof metrics.dsr === "number") parts.push(`DSR ${metrics.dsr.toFixed(2)}`);
  if (typeof metrics.sharpe === "number") parts.push(`SR ${metrics.sharpe.toFixed(2)}`);
  if (typeof metrics.oos_sharpe === "number") parts.push(`OOS ${metrics.oos_sharpe.toFixed(2)}`);
  if (typeof metrics.icir === "number") parts.push(`ICIR ${metrics.icir.toFixed(2)}`);
  if (typeof metrics.total_return === "number")
    parts.push(`RET ${(metrics.total_return * 100).toFixed(1)}%`);
  if (typeof metrics.max_drawdown === "number")
    parts.push(`DD ${(metrics.max_drawdown * 100).toFixed(1)}%`);
  return parts.length > 0 ? parts.slice(0, 2).join(" · ") : fallback;
}

function stageShortLabel(stage: string): string {
  switch (stage) {
    case "proposed":
      return t("提案");
    case "screening":
      return t("筛查");
    case "building":
      return t("构建");
    case "red_team":
      return t("红队");
    case "candidate":
      return t("候选");
    case "rejected":
      return t("墓地");
    default:
      return stage;
  }
}

function rayBoxAnchor(
  cx: number,
  cy: number,
  rect: { left: number; right: number; top: number; bottom: number },
): { x: number; y: number } {
  const nx = (rect.left + rect.right) / 2;
  const ny = (rect.top + rect.bottom) / 2;
  const dx = nx - cx;
  const dy = ny - cy;
  const hw = Math.max(1, (rect.right - rect.left) / 2);
  const hh = Math.max(1, (rect.bottom - rect.top) / 2);
  const scale = Math.max(Math.abs(dx) / hw, Math.abs(dy) / hh, 1);
  return {
    x: nx - dx / scale,
    y: ny - dy / scale,
  };
}

function classifySeat(seat: ResearchSeat): ClusterKey {
  const role = seat.role.toLowerCase();
  if (role.includes("red")) return "red_team";
  if (role.includes("barrier") || role.includes("screen")) return "barrier";
  if (role.includes("build") || role.includes("strat")) return "builder";
  return "thinker";
}

function classifyHypothesis(h: ResearchHypothesis): ClusterKey {
  if (h.stage === "screening") return "barrier";
  if (h.stage === "building" || h.stage === "candidate") return "builder";
  if (h.stage === "red_team" || h.stage === "rejected") return "red_team";
  return "thinker";
}

export function FleetConstellation({
  topic,
  seats,
  hypotheses,
  latestChecker,
  isLive,
  selectedHypId,
  stageFilter,
  onSelectHypothesis,
  onSelectClusterStage,
  onOpenCheckerArtifact,
}: {
  topic: ResearchSessionSummary;
  seats: ResearchSeat[];
  hypotheses: ResearchHypothesis[];
  latestChecker: ResearchEvent | null;
  isLive: boolean;
  selectedHypId: string;
  stageFilter: string;
  onSelectHypothesis: (id: string) => void;
  onSelectClusterStage: (stage: "proposed" | "screening" | "building" | "rejected") => void;
  onOpenCheckerArtifact: (ev: ResearchEvent) => void;
}) {
  const stageRef = useRef<HTMLDivElement>(null);
  const coreRef = useRef<HTMLDivElement>(null);
  const nodeRefs = useRef<Map<string, HTMLElement>>(new Map());
  const [hoveredId, setHoveredId] = useState<string>("");
  const [canvasSize, setCanvasSize] = useState({ width: 0, height: 0 });
  const [rays, setRays] = useState<RayGeometry[]>([]);

  const clusters: ClusterDef[] = useMemo(
    () => [
      {
        key: "thinker",
        code: "THINKER",
        label: t("提案"),
        side: "left",
        stages: ["proposed"],
        roles: ["thinker"],
        filterStage: "proposed",
      },
      {
        key: "barrier",
        code: "BARRIER",
        label: t("筛查"),
        side: "right",
        stages: ["screening"],
        roles: ["barrier"],
        filterStage: "screening",
      },
      {
        key: "builder",
        code: "BUILDER",
        label: `${t("构建")} / ${t("候选")}`,
        side: "left",
        stages: ["building", "candidate"],
        roles: ["builder"],
        filterStage: "building",
      },
      {
        key: "red_team",
        code: "RED TEAM",
        label: `${t("红队")} / ${t("墓地")}`,
        side: "right",
        stages: ["red_team", "rejected"],
        roles: ["red_team"],
        filterStage: "rejected",
      },
    ],
    [],
  );

  const clustered = useMemo(() => {
    const map: Record<ClusterKey, { items: NodeItem[]; overflow: number; totalCount: number }> = {
      thinker: { items: [], overflow: 0, totalCount: topic.stageCounts.proposed ?? 0 },
      barrier: { items: [], overflow: 0, totalCount: topic.stageCounts.screening ?? 0 },
      builder: {
        items: [],
        overflow: 0,
        totalCount: (topic.stageCounts.building ?? 0) + (topic.stageCounts.candidate ?? 0),
      },
      red_team: {
        items: [],
        overflow: 0,
        totalCount: (topic.stageCounts.red_team ?? 0) + (topic.stageCounts.rejected ?? 0),
      },
    };

    const raw: Record<ClusterKey, NodeItem[]> = {
      thinker: [],
      barrier: [],
      builder: [],
      red_team: [],
    };

    for (const seat of seats) {
      const key = classifySeat(seat);
      const working = seat.state === "working";
      raw[key].push({
        id: `seat:${seat.seat}`,
        kind: "seat",
        cluster: key,
        title: seat.seat,
        subtitle: seat.hypothesisId
          ? `${seat.hypothesisId} · ${seat.task || seat.state}`
          : seat.task || seat.state,
        badge: seat.role.replace("_", " ").toUpperCase(),
        active: working,
        tone: working ? "attention" : undefined,
        hypothesisId: seat.hypothesisId || undefined,
        selected: Boolean(seat.hypothesisId && seat.hypothesisId === selectedHypId),
      });
    }

    for (const h of hypotheses) {
      const key = classifyHypothesis(h);
      const active =
        h.stage === "screening" ||
        h.stage === "building" ||
        h.stage === "red_team" ||
        h.id === latestChecker?.hypothesisId;
      const metricsText = compactMetricsLine(h.metrics, h.family || stageShortLabel(h.stage));
      raw[key].push({
        id: `hyp:${h.id}`,
        kind: "hypothesis",
        cluster: key,
        title: h.id,
        subtitle:
          h.family && metricsText !== h.family ? `${h.family} · ${metricsText}` : metricsText,
        badge: stageShortLabel(h.stage),
        active,
        tone: h.stage === "candidate" ? "ok" : h.stage === "rejected" ? "danger" : undefined,
        hypothesisId: h.id,
        selected: h.id === selectedHypId,
      });
    }

    for (const key of Object.keys(raw) as ClusterKey[]) {
      const list = raw[key];
      map[key].items = list.slice(0, MAX_NODES_PER_CLUSTER);
      map[key].overflow = Math.max(0, list.length - MAX_NODES_PER_CLUSTER);
    }
    return map;
  }, [topic.stageCounts, seats, hypotheses, latestChecker?.hypothesisId, selectedHypId]);

  const measureKey = useMemo(
    () =>
      Object.values(clustered)
        .flatMap(group => group.items.map(item => `${item.id}:${item.active ? 1 : 0}`))
        .join("|"),
    [clustered],
  );

  const recomputeRays = useRef<() => void>(() => {});
  recomputeRays.current = () => {
    const stageEl = stageRef.current;
    const coreEl = coreRef.current;
    if (!stageEl || !coreEl) return;
    const stageRect = stageEl.getBoundingClientRect();
    const coreRect = coreEl.getBoundingClientRect();
    if (stageRect.width < 10 || stageRect.height < 10) return;

    const cx = coreRect.left - stageRect.left + coreRect.width / 2;
    const cy = coreRect.top - stageRect.top + coreRect.height / 2;
    const coreRadius = coreRect.width / 2;

    const nextRays: RayGeometry[] = [];
    for (const cluster of clusters) {
      for (const item of clustered[cluster.key].items) {
        const el = nodeRefs.current.get(item.id);
        if (!el) continue;
        const rect = el.getBoundingClientRect();
        const anchor = rayBoxAnchor(cx, cy, {
          left: rect.left - stageRect.left,
          right: rect.right - stageRect.left,
          top: rect.top - stageRect.top,
          bottom: rect.bottom - stageRect.top,
        });
        const endX = anchor.x;
        const endY = anchor.y;

        const dx = endX - cx;
        const dy = endY - cy;
        const dist = Math.hypot(dx, dy);
        if (dist < coreRadius + 6) continue;

        const startX = cx + (dx / dist) * coreRadius;
        const startY = cy + (dy / dist) * coreRadius;
        const midX = startX + (endX - startX) * 0.58;
        const midY = startY + (endY - startY) * 0.58;
        const d = `M ${startX.toFixed(1)} ${startY.toFixed(1)} L ${endX.toFixed(1)} ${endY.toFixed(1)}`;

        nextRays.push({
          id: item.id,
          cluster: cluster.key,
          d,
          midX,
          midY,
          endX,
          endY,
          active: item.active,
          highlighted: item.selected || hoveredId === item.id,
        });
      }
    }

    setCanvasSize({ width: stageRect.width, height: stageRect.height });
    setRays(nextRays);
  };

  useLayoutEffect(() => {
    recomputeRays.current();
  }, [measureKey, hoveredId, selectedHypId]);

  useEffect(() => {
    const stageEl = stageRef.current;
    if (!stageEl || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => recomputeRays.current());
    observer.observe(stageEl);
    return () => observer.disconnect();
  }, []);

  const setNodeRef = (id: string) => (el: HTMLElement | null) => {
    if (el) nodeRefs.current.set(id, el);
    else nodeRefs.current.delete(id);
  };

  const renderCluster = (def: ClusterDef) => {
    const group = clustered[def.key];
    const pressed = stageFilter === def.filterStage;
    return (
      <div
        key={def.key}
        className="auto-cluster"
        data-cluster={def.key}
        data-side={def.side}
        aria-label={`${def.code} ${def.label}`}
      >
        <button
          type="button"
          className="auto-cluster-head"
          aria-pressed={pressed}
          onClick={() => onSelectClusterStage(def.filterStage)}
        >
          <span className="auto-cluster-code">{def.code}</span>
          <span className="auto-cluster-label">{def.label}</span>
          <span className="auto-cluster-count">{group.totalCount}</span>
        </button>

        {group.items.length > 0 ? (
          <div className="auto-cluster-nodes">
            {group.items.map(item => {
              const clickable = Boolean(item.hypothesisId);
              return (
                <button
                  key={item.id}
                  ref={setNodeRef(item.id)}
                  type="button"
                  className="auto-node-card"
                  data-cluster={def.key}
                  data-kind={item.kind}
                  data-active={item.active ? "true" : "false"}
                  data-selected={item.selected ? "true" : "false"}
                  data-tone={item.tone}
                  onMouseEnter={() => setHoveredId(item.id)}
                  onMouseLeave={() => setHoveredId("")}
                  onClick={() => {
                    if (clickable && item.hypothesisId) {
                      onSelectHypothesis(item.hypothesisId);
                    } else {
                      onSelectClusterStage(def.filterStage);
                    }
                  }}
                  title={`${item.title} — ${item.subtitle}`}
                >
                  <div className="auto-node-head">
                    <span className="auto-node-title">
                      <span
                        className="auto-node-dot"
                        data-cluster={def.key}
                        data-active={item.active ? "true" : "false"}
                      />
                      {item.title}
                    </span>
                    {item.badge && (
                      <span className="auto-node-badge" data-tone={item.tone}>
                        {item.badge}
                      </span>
                    )}
                  </div>
                  <span className="auto-node-sub">{item.subtitle}</span>
                </button>
              );
            })}
            {group.overflow > 0 && (
              <button
                type="button"
                className="auto-cluster-more"
                onClick={() => onSelectClusterStage(def.filterStage)}
              >
                +{group.overflow}
              </button>
            )}
          </div>
        ) : (
          <div className="auto-cluster-idle">{t("待命")}</div>
        )}
      </div>
    );
  };

  return (
    <div className="auto-constellation" ref={stageRef} aria-label={t("代理席位")}>
      <div className="auto-constellation-halos" aria-hidden="true">
        <span className="auto-halo" data-cluster="thinker" />
        <span className="auto-halo" data-cluster="barrier" />
        <span className="auto-halo" data-cluster="builder" />
        <span className="auto-halo" data-cluster="red_team" />
      </div>

      {canvasSize.width > 0 && canvasSize.height > 0 && (
        <svg
          className="auto-constellation-svg"
          width={canvasSize.width}
          height={canvasSize.height}
          viewBox={`0 0 ${canvasSize.width} ${canvasSize.height}`}
          aria-hidden="true"
        >
          {rays.map(ray => (
            <g
              key={ray.id}
              className="auto-ray-group"
              data-cluster={ray.cluster}
              data-active={ray.active ? "true" : "false"}
              data-highlighted={ray.highlighted ? "true" : "false"}
            >
              <path d={ray.d} className="auto-ray-line" />
              {(ray.active || ray.highlighted) && <path d={ray.d} className="auto-ray-flow" />}
              <circle cx={ray.endX} cy={ray.endY} r={2.5} className="auto-ray-anchor" />
              {ray.active && <circle cx={ray.midX} cy={ray.midY} r={3} className="auto-ray-bead" />}
            </g>
          ))}
        </svg>
      )}

      <div className="auto-constellation-grid">
        <div className="auto-constellation-col" data-side="left">
          {renderCluster(clusters[0])}
          {renderCluster(clusters[2])}
        </div>

        <div className="auto-core-column">
          <div className="auto-core">
            <div className="auto-core-orbit" data-active={isLive ? "true" : "false"}>
              <div className="auto-core-ring" ref={coreRef} data-active={isLive ? "true" : "false"}>
                <span className="auto-core-title">LAB</span>
                <span className="auto-core-sub">CHECKER</span>
              </div>
            </div>
            {latestChecker && (
              <button
                type="button"
                className="auto-core-verdict"
                data-accepted={
                  latestChecker.accepted === undefined
                    ? undefined
                    : latestChecker.accepted
                      ? "true"
                      : "false"
                }
                onClick={() => onOpenCheckerArtifact(latestChecker)}
                title={latestChecker.summary}
              >
                {latestChecker.accepted === true
                  ? "✓"
                  : latestChecker.accepted === false
                    ? "✕"
                    : "·"}{" "}
                {latestChecker.accepted === true
                  ? "accepted"
                  : latestChecker.accepted === false
                    ? "rejected"
                    : ""}{" "}
                {latestChecker.hypothesisId ||
                  latestChecker.runId ||
                  latestChecker.factorId ||
                  latestChecker.seat}{" "}
                · {formatRelative(latestChecker.timeMs)}
              </button>
            )}
          </div>
        </div>

        <div className="auto-constellation-col" data-side="right">
          {renderCluster(clusters[1])}
          {renderCluster(clusters[3])}
        </div>
      </div>
    </div>
  );
}
