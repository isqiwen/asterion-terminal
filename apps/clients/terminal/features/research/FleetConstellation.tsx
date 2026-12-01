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

type RoleKey = "thinker" | "barrier" | "builder" | "red_team";
type RayTone = RoleKey | "candidate";
type AnchorSide = "left" | "right" | "bottom";

interface NodeItem {
  id: string;
  kind: "seat" | "hypothesis";
  anchor: AnchorSide;
  tone: RayTone;
  title: string;
  subtitle: string;
  badge: string;
  active: boolean;
  standby?: boolean;
  hypothesisId?: string;
  selected: boolean;
  tooltip: string;
}

interface QuadrantSpec {
  role: RoleKey;
  code: string;
  labelKey: string;
  defaultSeat: string;
  hypStage: string;
  anchor: "left" | "right";
  slot: "tl" | "tr" | "bl" | "br";
}

const QUADRANTS: QuadrantSpec[] = [
  {
    role: "thinker",
    code: "THINKER",
    labelKey: "提案",
    defaultSeat: "thinker-1",
    hypStage: "proposed",
    anchor: "left",
    slot: "tl",
  },
  {
    role: "barrier",
    code: "BARRIER",
    labelKey: "筛查",
    defaultSeat: "barrier-1",
    hypStage: "screening",
    anchor: "right",
    slot: "tr",
  },
  {
    role: "builder",
    code: "BUILDER",
    labelKey: "构建",
    defaultSeat: "builder-1",
    hypStage: "building",
    anchor: "left",
    slot: "bl",
  },
  {
    role: "red_team",
    code: "RED TEAM",
    labelKey: "红队",
    defaultSeat: "redteam-1",
    hypStage: "red_team",
    anchor: "right",
    slot: "br",
  },
];

interface RayGeometry {
  id: string;
  tone: RayTone;
  d: string;
  beadX: number;
  beadY: number;
  endX: number;
  endY: number;
  active: boolean;
  highlighted: boolean;
  dimmed: boolean;
}

const MAX_HYPS_PER_ROLE = 2;
const MAX_CANDIDATES = 8;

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
    default:
      return stage;
  }
}

function normalizeRole(role: string): RoleKey | null {
  const lower = role.toLowerCase();
  if (lower === "thinker") return "thinker";
  if (lower === "barrier") return "barrier";
  if (lower === "builder") return "builder";
  if (lower === "red_team") return "red_team";
  return null;
}

function primaryMetricSummary(h: ResearchHypothesis): string {
  const m = h.metrics;
  const parts: string[] = [];
  if (typeof m.dsr === "number") parts.push(`DSR ${m.dsr.toFixed(2)}`);
  if (typeof m.sharpe === "number") parts.push(`SR ${m.sharpe.toFixed(2)}`);
  else if (typeof m.icir === "number") parts.push(`ICIR ${m.icir.toFixed(2)}`);
  if (typeof m.oos_sharpe === "number" && parts.length < 2) {
    parts.push(`OOS ${m.oos_sharpe.toFixed(2)}`);
  } else if (typeof m.total_return === "number" && parts.length < 2) {
    parts.push(`RET ${(m.total_return * 100).toFixed(1)}%`);
  }
  if (parts.length > 0) return parts.slice(0, 2).join(" · ");
  if (h.family) return h.family;
  return stageShortLabel(h.stage);
}

export function FleetConstellation({
  topic,
  seats,
  hypotheses,
  latestChecker,
  isLive,
  selectedHypId,
  onSelectHypothesis,
  onOpenCandidates,
  onOpenCheckerArtifact,
}: {
  topic: ResearchSessionSummary;
  seats: ResearchSeat[];
  hypotheses: ResearchHypothesis[];
  latestChecker: ResearchEvent | null;
  isLive: boolean;
  selectedHypId: string;
  onSelectHypothesis: (id: string) => void;
  onOpenCandidates: () => void;
  onOpenCheckerArtifact: (ev: ResearchEvent) => void;
}) {
  const stageRef = useRef<HTMLDivElement>(null);
  const coreRef = useRef<HTMLDivElement>(null);
  const nodeRefs = useRef<Map<string, HTMLElement>>(new Map());
  const [hoveredId, setHoveredId] = useState<string>("");
  const [canvasSize, setCanvasSize] = useState({ width: 0, height: 0 });
  const [rays, setRays] = useState<RayGeometry[]>([]);

  const { quadrants, candidateItems, candidateOverflow, candidateCount } = useMemo(() => {
    const seatsByRole = new Map<RoleKey, ResearchSeat[]>();
    for (const seat of seats) {
      const role = normalizeRole(seat.role);
      if (!role) continue;
      const list = seatsByRole.get(role) ?? [];
      list.push(seat);
      seatsByRole.set(role, list);
    }

    const hypsByStage = new Map<string, ResearchHypothesis[]>();
    const candidateHyps: ResearchHypothesis[] = [];
    for (const h of hypotheses) {
      if (h.stage === "rejected") continue;
      if (h.stage === "candidate") {
        candidateHyps.push(h);
        continue;
      }
      const list = hypsByStage.get(h.stage) ?? [];
      list.push(h);
      hypsByStage.set(h.stage, list);
    }

    const nextQuadrants = QUADRANTS.map(spec => {
      const roleSeats = seatsByRole.get(spec.role) ?? [];
      const roleHyps = hypsByStage.get(spec.hypStage) ?? [];
      const items: NodeItem[] = [];

      if (roleSeats.length > 0) {
        for (const seat of roleSeats.slice(0, 2)) {
          const working = seat.state === "working";
          const sub = seat.hypothesisId
            ? `${seat.hypothesisId} · ${seat.task || seat.state}`
            : seat.task || seat.state;
          items.push({
            id: `seat:${seat.seat}`,
            kind: "seat",
            anchor: spec.anchor,
            tone: spec.role,
            title: seat.seat,
            subtitle: sub,
            badge: working ? t("运行中") : seat.state,
            active: working,
            hypothesisId: seat.hypothesisId || undefined,
            selected: Boolean(seat.hypothesisId && seat.hypothesisId === selectedHypId),
            tooltip: `${seat.seat} (${spec.code}) — ${sub}`,
          });
        }
      } else {
        items.push({
          id: `standby:${spec.role}`,
          kind: "seat",
          anchor: spec.anchor,
          tone: spec.role,
          title: spec.defaultSeat,
          subtitle: t("待命"),
          badge: "idle",
          active: false,
          standby: true,
          selected: false,
          tooltip: `${spec.defaultSeat} (${spec.code})`,
        });
      }

      for (const h of roleHyps.slice(0, MAX_HYPS_PER_ROLE)) {
        items.push({
          id: `hyp:${h.id}`,
          kind: "hypothesis",
          anchor: spec.anchor,
          tone: spec.role,
          title: h.id,
          subtitle: primaryMetricSummary(h),
          badge: stageShortLabel(h.stage),
          active: h.stage !== "proposed" || h.id === latestChecker?.hypothesisId,
          hypothesisId: h.id,
          selected: h.id === selectedHypId,
          tooltip: `${h.id}: ${h.title}`,
        });
      }

      return {
        spec,
        items,
        activeCount: roleSeats.filter(s => s.state === "working").length,
        hypCount: roleHyps.length,
        hypOverflow: Math.max(0, roleHyps.length - MAX_HYPS_PER_ROLE),
      };
    });

    const nextCandidates: NodeItem[] = candidateHyps.slice(0, MAX_CANDIDATES).map(h => ({
      id: `hyp:${h.id}`,
      kind: "hypothesis",
      anchor: "bottom",
      tone: "candidate",
      title: h.id,
      subtitle: primaryMetricSummary(h),
      badge: stageShortLabel(h.stage),
      active: true,
      hypothesisId: h.id,
      selected: h.id === selectedHypId,
      tooltip: `${h.id}: ${h.title}${h.verdictReason ? ` — ${h.verdictReason}` : ""}`,
    }));

    return {
      quadrants: nextQuadrants,
      candidateItems: nextCandidates,
      candidateOverflow: Math.max(0, candidateHyps.length - MAX_CANDIDATES),
      candidateCount: topic.stageCounts.candidate ?? candidateHyps.length,
    };
  }, [seats, hypotheses, topic.stageCounts, latestChecker?.hypothesisId, selectedHypId]);

  const allItems = useMemo(
    () => [...quadrants.flatMap(q => q.items), ...candidateItems],
    [quadrants, candidateItems],
  );

  const measureKey = useMemo(
    () =>
      allItems
        .map(item => `${item.id}:${item.anchor}:${item.active ? 1 : 0}:${item.standby ? 1 : 0}`)
        .join("|"),
    [allItems],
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

    let minShelfTop = Infinity;
    for (const item of candidateItems) {
      const el = nodeRefs.current.get(item.id);
      if (!el) continue;
      const top = el.getBoundingClientRect().top - stageRect.top;
      if (top < minShelfTop) minShelfTop = top;
    }

    const nextRays: RayGeometry[] = [];
    for (const item of allItems) {
      const el = nodeRefs.current.get(item.id);
      if (!el) continue;
      const rect = el.getBoundingClientRect();
      const left = rect.left - stageRect.left;
      const right = rect.right - stageRect.left;
      const top = rect.top - stageRect.top;
      const bottom = rect.bottom - stageRect.top;

      let endX: number;
      let endY: number;
      let dimmed = Boolean(item.standby);
      if (item.anchor === "left") {
        endX = right;
        endY = (top + bottom) / 2;
      } else if (item.anchor === "right") {
        endX = left;
        endY = (top + bottom) / 2;
      } else {
        endX = (left + right) / 2;
        endY = top;
        dimmed = top > minShelfTop + 24;
      }

      const dx = endX - cx;
      const dy = endY - cy;
      const dist = Math.hypot(dx, dy);
      if (dist < coreRadius + 8) continue;

      const startX = cx + (dx / dist) * coreRadius;
      const startY = cy + (dy / dist) * coreRadius;
      const beadT = item.anchor === "bottom" ? 0.62 : 0.52;
      const beadX = startX + (endX - startX) * beadT;
      const beadY = startY + (endY - startY) * beadT;
      const d = `M ${startX.toFixed(1)} ${startY.toFixed(1)} L ${endX.toFixed(1)} ${endY.toFixed(1)}`;

      nextRays.push({
        id: item.id,
        tone: item.tone,
        d,
        beadX,
        beadY,
        endX,
        endY,
        active: item.active,
        highlighted: item.selected || hoveredId === item.id,
        dimmed,
      });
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

  const renderNode = (item: NodeItem) => (
    <button
      key={item.id}
      ref={setNodeRef(item.id)}
      type="button"
      className="auto-node-card"
      data-tone={item.tone}
      data-kind={item.kind}
      data-active={item.active ? "true" : "false"}
      data-standby={item.standby ? "true" : "false"}
      data-selected={item.selected ? "true" : "false"}
      onMouseEnter={() => setHoveredId(item.id)}
      onMouseLeave={() => setHoveredId("")}
      onClick={() => {
        if (item.hypothesisId) onSelectHypothesis(item.hypothesisId);
      }}
      title={item.tooltip}
    >
      <div className="auto-node-head">
        <span className="auto-node-title">
          <span
            className="auto-node-dot"
            data-tone={item.tone}
            data-active={item.active ? "true" : "false"}
          />
          {item.title}
        </span>
        <span className="auto-node-badge" data-tone={item.tone}>
          {item.badge}
        </span>
      </div>
      <span className="auto-node-sub">{item.subtitle}</span>
    </button>
  );

  return (
    <div className="auto-constellation" ref={stageRef} aria-label={t("代理席位")}>
      {canvasSize.width > 0 && canvasSize.height > 0 && rays.length > 0 && (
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
              data-tone={ray.tone}
              data-active={ray.active ? "true" : "false"}
              data-highlighted={ray.highlighted ? "true" : "false"}
              data-dimmed={ray.dimmed ? "true" : "false"}
            >
              <path d={ray.d} className="auto-ray-line" />
              {(ray.active || ray.highlighted) && !ray.dimmed && (
                <path d={ray.d} className="auto-ray-flow" />
              )}
              <circle cx={ray.endX} cy={ray.endY} r={2.2} className="auto-ray-anchor" />
              {(ray.active || ray.highlighted) && !ray.dimmed && (
                <circle cx={ray.beadX} cy={ray.beadY} r={2.8} className="auto-ray-bead" />
              )}
            </g>
          ))}
        </svg>
      )}

      {/* 4 adversarial role quadrants orbiting the central LAB CHECKER core */}
      <div className="auto-stage-orbit">
        {quadrants.map(q => (
          <div
            key={q.spec.role}
            className="auto-quadrant"
            data-slot={q.spec.slot}
            data-side={q.spec.anchor}
          >
            <div className="auto-zone-label">
              <span className="auto-zone-code" data-tone={q.spec.role}>
                {q.spec.code}
              </span>
              <span className="auto-zone-title">{t(q.spec.labelKey)}</span>
              {q.hypCount > 0 && <span className="auto-zone-count">{q.hypCount}</span>}
            </div>
            <div className="auto-side-stack">
              {q.items.map(renderNode)}
              {q.hypOverflow > 0 && <span className="auto-quadrant-more">+{q.hypOverflow}</span>}
            </div>
          </div>
        ))}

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
      </div>

      {/* Bottom shelf: accepted Candidates only */}
      {candidateItems.length > 0 && (
        <div className="auto-shelf">
          <div className="auto-shelf-head">
            <button
              type="button"
              className="auto-zone-label auto-zone-btn"
              onClick={onOpenCandidates}
            >
              <span className="auto-zone-code" data-tone="candidate">
                CANDIDATES
              </span>
              <span className="auto-zone-title">{t("候选策略")}</span>
              <span className="auto-zone-count">{candidateCount}</span>
            </button>
          </div>
          <div className="auto-shelf-grid">
            {candidateItems.map(renderNode)}
            {candidateOverflow > 0 && (
              <button type="button" className="auto-cluster-more" onClick={onOpenCandidates}>
                +{candidateOverflow}
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
