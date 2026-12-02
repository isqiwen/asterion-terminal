import { useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from "react";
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
  role?: RoleKey;
  anchor: AnchorSide;
  tone: RayTone;
  title: string;
  subtitle: string;
  badge: string;
  active: boolean;
  standby?: boolean;
  phaseSec?: number;
  hypothesisId?: string;
  selected: boolean;
  tooltip: string;
}

interface QuadrantSpec {
  role: RoleKey;
  code: string;
  defaultSeat: string;
  hypStage: string;
  anchor: "left" | "right";
  slot: "tl" | "tr" | "br" | "bl";
  phaseSec: number;
}

// Clockwise four-stage adversarial orbit around central LAB CHECKER:
// Thinker (TL) -> Barrier (TR) -> Builder (BR) -> Red Team (BL) -> Candidates (bottom).
const QUADRANTS: QuadrantSpec[] = [
  {
    role: "thinker",
    code: "THINKER",
    defaultSeat: "thinker",
    hypStage: "proposed",
    anchor: "left",
    slot: "tl",
    phaseSec: 0,
  },
  {
    role: "barrier",
    code: "BARRIER",
    defaultSeat: "barrier",
    hypStage: "screening",
    anchor: "right",
    slot: "tr",
    phaseSec: -0.75,
  },
  {
    role: "builder",
    code: "BUILDER",
    defaultSeat: "builder",
    hypStage: "building",
    anchor: "right",
    slot: "br",
    phaseSec: -1.5,
  },
  {
    role: "red_team",
    code: "RED TEAM",
    defaultSeat: "redteam",
    hypStage: "red_team",
    anchor: "left",
    slot: "bl",
    phaseSec: -2.25,
  },
];

interface SpokeGeometry {
  id: string;
  role?: RoleKey;
  tone: RayTone;
  d: string;
  motionPath: string;
  endX: number;
  endY: number;
  dotCount: number;
  dotDur: number;
  dotRadius: number;
  dotOpacity: number;
  active: boolean;
  highlighted: boolean;
  dimmed: boolean;
}

interface HandoffPulse {
  key: string;
  from: RoleKey;
  to: RoleKey;
  d: string;
  opacity: number;
  newest: boolean;
  highlighted: boolean;
}

interface OrbitGeometry {
  cx: number;
  cy: number;
  ringRadius: number;
  spokes: SpokeGeometry[];
  pulses: HandoffPulse[];
}

const MAX_HYPS_PER_ROLE = 2;
const MAX_CANDIDATES = 8;
const MAX_HANDOFFS = 4;
const PULSE_FADE = [0.82, 0.5, 0.32, 0.18];

function formatCompactAge(ms: bigint): string {
  const n = Number(ms);
  if (!Number.isFinite(n) || n <= 0) return "";
  const sec = Math.max(0, Math.floor((Date.now() - n) / 1000));
  if (sec < 60) return `${sec}s`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}m`;
  const hr = Math.floor(min / 60);
  return `${hr}h`;
}

function displaySeatName(seat: string, singleInRole: boolean): string {
  return singleInRole ? seat.replace(/-1$/, "") : seat;
}

function normalizeRole(role: string): RoleKey | null {
  const lower = role.toLowerCase();
  if (lower === "thinker") return "thinker";
  if (lower === "barrier") return "barrier";
  if (lower === "builder") return "builder";
  if (lower === "red_team") return "red_team";
  return null;
}

function seatNameToRole(seat: string, known: Map<string, RoleKey>): RoleKey | null {
  const direct = known.get(seat);
  if (direct) return direct;
  const lower = seat.trim().toLowerCase();
  if (!lower) return null;
  if (lower.startsWith("thinker")) return "thinker";
  if (lower.startsWith("barrier")) return "barrier";
  if (lower.startsWith("builder")) return "builder";
  if (lower.startsWith("red")) return "red_team";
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
  return h.family || h.stage;
}

const ROLE_ORDER: Record<RoleKey, number> = {
  thinker: 0,
  barrier: 1,
  builder: 2,
  red_team: 3,
};

const UPSTREAM_ROLE: Partial<Record<RoleKey, RoleKey>> = {
  barrier: "thinker",
  builder: "barrier",
  red_team: "builder",
};

// Extract real clockwise pipeline handoffs (Thinker -> Barrier -> Builder -> Red Team) and
// graveyard feedback (Barrier / Red Team -> Thinker) from per-hypothesis progression, newest first.
export function extractHandoffs(
  events: ResearchEvent[],
  seats: ResearchSeat[],
  hypotheses: ResearchHypothesis[],
  seatRoles: Map<string, RoleKey>,
): Array<{ from: RoleKey; to: RoleKey }> {
  type TimedHandoff = { from: RoleKey; to: RoleKey; timeMs: bigint };
  const raw: TimedHandoff[] = [];
  const maxOrderByHyp = new Map<string, number>();
  const rejectedByHyp = new Map<string, { role: RoleKey; timeMs: bigint }>();
  const rejections: Array<{ role: RoleKey; timeMs: bigint }> = [];

  const chronological = [...events].sort((a, b) =>
    a.timeMs < b.timeMs ? -1 : a.timeMs > b.timeMs ? 1 : 0,
  );
  for (const ev of chronological) {
    if (!ev.hypothesisId) continue;
    const role = seatNameToRole(ev.seat, seatRoles);
    if (!role) continue;
    const order = ROLE_ORDER[role];
    const prevOrder = maxOrderByHyp.get(ev.hypothesisId) ?? 0;
    const upstream = UPSTREAM_ROLE[role];
    if (upstream && order > prevOrder) {
      raw.push({ from: upstream, to: role, timeMs: ev.timeMs });
      maxOrderByHyp.set(ev.hypothesisId, order);
    }
    if (ev.accepted === false && (role === "barrier" || role === "red_team")) {
      const stamp = { role, timeMs: ev.timeMs };
      rejectedByHyp.set(ev.hypothesisId, stamp);
      rejections.push(stamp);
    }
  }

  // Record graveyard feedback when Thinker creates a follow-up hypothesis after a rejection.
  for (const h of [...hypotheses].sort((a, b) =>
    a.createdMs < b.createdMs ? -1 : a.createdMs > b.createdMs ? 1 : 0,
  )) {
    let cause = h.parentId ? rejectedByHyp.get(h.parentId) : undefined;
    if (!h.parentId) {
      for (let i = rejections.length - 1; i >= 0; i -= 1) {
        if (rejections[i]!.timeMs <= h.createdMs) {
          cause = rejections[i];
          break;
        }
      }
    }
    if (cause && h.createdMs >= cause.timeMs) {
      raw.push({ from: cause.role, to: "thinker", timeMs: h.createdMs });
    }
  }

  // Reflect an active forward handoff when a working seat picks up a specific hypothesis.
  for (const seat of seats) {
    if (seat.state !== "working" || !seat.hypothesisId) continue;
    const role = normalizeRole(seat.role) ?? seatNameToRole(seat.seat, seatRoles);
    if (!role) continue;
    const order = ROLE_ORDER[role];
    const upstream = UPSTREAM_ROLE[role];
    const prevOrder = maxOrderByHyp.get(seat.hypothesisId) ?? 0;
    if (upstream && order > prevOrder) {
      raw.push({ from: upstream, to: role, timeMs: seat.updatedMs });
      maxOrderByHyp.set(seat.hypothesisId, order);
    }
  }

  raw.sort((a, b) => (b.timeMs < a.timeMs ? -1 : b.timeMs > a.timeMs ? 1 : 0));
  const recent: Array<{ from: RoleKey; to: RoleKey }> = [];
  const seenPair = new Set<string>();
  for (const item of raw) {
    if (recent.length >= MAX_HANDOFFS) break;
    // Keep at most one arc per role pair (most recent direction) so lines never double up.
    const pairKey = item.from < item.to ? `${item.from}--${item.to}` : `${item.to}--${item.from}`;
    if (seenPair.has(pairKey)) continue;
    seenPair.add(pairKey);
    recent.push({ from: item.from, to: item.to });
  }
  return recent;
}

export function FleetConstellation({
  topic,
  seats,
  hypotheses,
  events = [],
  latestChecker,
  isLive,
  activeRunner,
  onOpenRunnerLog,
  selectedHypId,
  onSelectHypothesis,
  onOpenCandidates,
  onOpenCheckerArtifact,
}: {
  topic: ResearchSessionSummary;
  seats: ResearchSeat[];
  hypotheses: ResearchHypothesis[];
  events?: ResearchEvent[];
  latestChecker: ResearchEvent | null;
  isLive: boolean;
  activeRunner?: { name: string; elapsed: string } | null;
  onOpenRunnerLog?: () => void;
  selectedHypId: string;
  onSelectHypothesis: (id: string) => void;
  onOpenCandidates: () => void;
  onOpenCheckerArtifact: (ev: ResearchEvent) => void;
}) {
  const stageRef = useRef<HTMLDivElement>(null);
  const coreRef = useRef<HTMLDivElement>(null);
  const verdictRef = useRef<HTMLButtonElement>(null);
  const nodeRefs = useRef<Map<string, HTMLElement>>(new Map());
  const [hoveredId, setHoveredId] = useState<string>("");
  const [canvasSize, setCanvasSize] = useState({ width: 0, height: 0 });
  const [orbit, setOrbit] = useState<OrbitGeometry>({
    cx: 0,
    cy: 0,
    ringRadius: 0,
    spokes: [],
    pulses: [],
  });

  const booting = isLive && seats.length === 0;

  const { quadrants, candidateItems, candidateOverflow, candidateCount, handoffs, primarySeatIds } =
    useMemo(() => {
      const seatsByRole = new Map<RoleKey, ResearchSeat[]>();
      const seatRoleMap = new Map<string, RoleKey>();
      for (const seat of seats) {
        const role = normalizeRole(seat.role);
        if (!role) continue;
        seatRoleMap.set(seat.seat, role);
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

      const rolePrimary = new Map<RoleKey, string>();
      const nextQuadrants = QUADRANTS.map(spec => {
        const roleSeats = seatsByRole.get(spec.role) ?? [];
        const roleHyps = hypsByStage.get(spec.hypStage) ?? [];
        const items: NodeItem[] = [];

        if (roleSeats.length > 0) {
          const singleInRole = roleSeats.length === 1;
          for (const seat of roleSeats.slice(0, 2)) {
            const working = seat.state === "working";
            const idle = seat.state === "idle";
            const taskText = seat.hypothesisId
              ? `${seat.hypothesisId}${seat.task ? ` · ${seat.task}` : ""}`
              : seat.task || "";
            const label = displaySeatName(seat.seat, singleInRole);
            const nodeId = `seat:${seat.seat}`;
            if (!rolePrimary.has(spec.role)) rolePrimary.set(spec.role, nodeId);
            items.push({
              id: nodeId,
              kind: "seat",
              role: spec.role,
              anchor: spec.anchor,
              tone: spec.role,
              title: label,
              subtitle: idle ? "idle" : taskText || seat.state || "idle",
              badge: seat.state === "blocked" ? "blocked" : "",
              active: working,
              phaseSec: spec.phaseSec,
              hypothesisId: seat.hypothesisId || undefined,
              selected: Boolean(seat.hypothesisId && seat.hypothesisId === selectedHypId),
              tooltip: `${label} (${spec.code})${taskText ? ` — ${taskText}` : ""}`,
            });
          }
        } else {
          const standbyId = `standby:${spec.role}`;
          rolePrimary.set(spec.role, standbyId);
          items.push({
            id: standbyId,
            kind: "seat",
            role: spec.role,
            anchor: spec.anchor,
            tone: spec.role,
            title: spec.defaultSeat,
            subtitle: booting ? "connecting" : "idle",
            badge: "",
            active: false,
            standby: true,
            phaseSec: spec.phaseSec,
            selected: false,
            tooltip: `${spec.defaultSeat} (${spec.code})`,
          });
        }

        for (const h of roleHyps.slice(0, MAX_HYPS_PER_ROLE)) {
          items.push({
            id: `hyp:${h.id}`,
            kind: "hypothesis",
            role: spec.role,
            anchor: spec.anchor,
            tone: spec.role,
            title: h.id,
            subtitle: primaryMetricSummary(h),
            badge: "",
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
        badge: "",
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
        handoffs: extractHandoffs(events, seats, hypotheses, seatRoleMap),
        primarySeatIds: rolePrimary,
      };
    }, [
      seats,
      hypotheses,
      events,
      topic.stageCounts,
      latestChecker?.hypothesisId,
      selectedHypId,
      booting,
    ]);

  const allItems = useMemo(
    () => [...quadrants.flatMap(q => q.items), ...candidateItems],
    [quadrants, candidateItems],
  );

  const hoveredRole = useMemo(() => {
    if (!hoveredId) return null;
    return allItems.find(item => item.id === hoveredId)?.role ?? null;
  }, [allItems, hoveredId]);

  const measureKey = useMemo(
    () =>
      [
        allItems
          .map(item => `${item.id}:${item.anchor}:${item.active ? 1 : 0}:${item.standby ? 1 : 0}`)
          .join("|"),
        handoffs.map(h => `${h.from}>${h.to}`).join(","),
      ].join("#"),
    [allItems, handoffs],
  );

  const recomputeOrbit = useRef<() => void>(() => {});
  recomputeOrbit.current = () => {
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

    const nextSpokes: SpokeGeometry[] = [];
    const blocks: Array<{
      id: string;
      l: number;
      t: number;
      r: number;
      b: number;
      isCore?: boolean;
    }> = [
      {
        id: "__core__",
        l: cx - coreRadius - 22,
        t: cy - coreRadius - 22,
        r: cx + coreRadius + 22,
        b: cy + coreRadius + 22,
        isCore: true,
      },
    ];
    const verdictEl = verdictRef.current;
    if (verdictEl) {
      const vr = verdictEl.getBoundingClientRect();
      blocks.push({
        id: "__verdict__",
        l: vr.left - stageRect.left - 8,
        t: vr.top - stageRect.top - 8,
        r: vr.right - stageRect.left + 8,
        b: vr.bottom - stageRect.top + 8,
        isCore: true,
      });
    }
    const centers = new Map<string, [number, number]>();
    let seatDistSum = 0;
    let seatDistCount = 0;

    for (const item of allItems) {
      const el = nodeRefs.current.get(item.id);
      if (!el) continue;
      const rect = el.getBoundingClientRect();
      const left = rect.left - stageRect.left;
      const right = rect.right - stageRect.left;
      const top = rect.top - stageRect.top;
      const bottom = rect.bottom - stageRect.top;
      const midX = (left + right) / 2;
      const midY = (top + bottom) / 2;
      centers.set(item.id, [midX, midY]);
      blocks.push({ id: item.id, l: left - 6, t: top - 6, r: right + 6, b: bottom + 6 });

      let endX: number;
      let endY: number;
      let dimmed = Boolean(item.standby);
      if (item.anchor === "left") {
        endX = right;
        endY = midY;
      } else if (item.anchor === "right") {
        endX = left;
        endY = midY;
      } else {
        endX = midX;
        endY = top;
        dimmed = top > minShelfTop + 24;
      }

      const dx = endX - cx;
      const dy = endY - cy;
      const dist = Math.hypot(dx, dy);
      if (dist < coreRadius + 8) continue;

      if (item.kind === "seat") {
        seatDistSum += dist;
        seatDistCount += 1;
      }

      const startX = cx + (dx / dist) * coreRadius;
      const startY = cy + (dy / dist) * coreRadius;
      const spokeLen = Math.hypot(endX - startX, endY - startY);
      const d = `M ${startX.toFixed(1)} ${startY.toFixed(1)} L ${endX.toFixed(1)} ${endY.toFixed(1)}`;
      // Role seats stream work toward central LAB CHECKER; verified candidates and startup discovery pulses stream outward.
      const motionPath =
        item.anchor === "bottom" || (booting && item.standby)
          ? d
          : `M ${endX.toFixed(1)} ${endY.toFixed(1)} L ${startX.toFixed(1)} ${startY.toFixed(1)}`;

      const highlighted = item.selected || hoveredId === item.id;
      const liveActive = isLive && item.active;
      const dotCount = !isLive
        ? 0
        : booting && item.standby
          ? 1
          : dimmed
            ? 0
            : liveActive || highlighted
              ? Math.max(1, Math.min(3, Math.round(spokeLen / 72)))
              : 0;
      const dotDur = Math.max(2.2, spokeLen / (liveActive || highlighted ? 42 : 26));
      const dotRadius = liveActive || highlighted ? 2.1 : booting && item.standby ? 1.8 : 1.5;
      const dotOpacity = liveActive || highlighted ? 0.92 : booting && item.standby ? 0.6 : 0.45;

      nextSpokes.push({
        id: item.id,
        role: item.role,
        tone: item.tone,
        d,
        motionPath,
        endX,
        endY,
        dotCount,
        dotDur,
        dotRadius,
        dotOpacity,
        active: liveActive,
        highlighted,
        dimmed,
      });
    }

    // Curved fading pulses between roles, modeled on pequalnp.com/live's hub.js:
    // bend gently toward or around the checker, picking the arc with fewest card/core crossings.
    const crossings = (
      x1: number,
      y1: number,
      qx: number,
      qy: number,
      x2: number,
      y2: number,
      aId: string,
      bId: string,
    ) => {
      let hits = 0;
      for (let u = 0.06; u < 0.96; u += 0.05) {
        const inv = 1 - u;
        const x = inv * inv * x1 + 2 * inv * u * qx + u * u * x2;
        const y = inv * inv * y1 + 2 * inv * u * qy + u * u * y2;
        if (x < 6 || y < 6 || x > stageRect.width - 6 || y > stageRect.height - 6) hits += 3;
        for (const box of blocks) {
          if (box.id === aId || box.id === bId) continue;
          if (x > box.l && x < box.r && y > box.t && y < box.b) hits += box.isCore ? 4 : 2;
        }
      }
      return hits;
    };

    const nextPulses: HandoffPulse[] = [];
    handoffs.forEach((h, idx) => {
      const aId = primarySeatIds.get(h.from);
      const bId = primarySeatIds.get(h.to);
      if (!aId || !bId || aId === bId) return;
      const fromPt = centers.get(aId);
      const toPt = centers.get(bId);
      if (!fromPt || !toPt) return;

      const [x1, y1] = fromPt;
      const [x2, y2] = toPt;
      const len = Math.hypot(x2 - x1, y2 - y1);
      if (len < 20) return;

      const mx = (x1 + x2) / 2;
      const my = (y1 + y2) / 2;
      const nx = -(y2 - y1) / len;
      const ny = (x2 - x1) / len;
      const towardCenter = (cx - mx) * nx + (cy - my) * ny >= 0 ? 1 : -1;
      const best = [0.22, -0.22, 0.38, -0.38, 0.1, 0.52, -0.52]
        .map(k => {
          const qx = mx + nx * len * k * towardCenter;
          const qy = my + ny * len * k * towardCenter;
          return { qx, qy, hits: crossings(x1, y1, qx, qy, x2, y2, aId, bId) };
        })
        .reduce((p, q) => (q.hits < p.hits ? q : p));

      const d = `M ${x1.toFixed(1)} ${y1.toFixed(1)} Q ${best.qx.toFixed(1)} ${best.qy.toFixed(1)} ${x2.toFixed(1)} ${y2.toFixed(1)}`;
      nextPulses.push({
        key: `${h.from}->${h.to}`,
        from: h.from,
        to: h.to,
        d,
        opacity: PULSE_FADE[idx] ?? 0.13,
        newest: idx === 0,
        highlighted: hoveredRole !== null && (hoveredRole === h.from || hoveredRole === h.to),
      });
    });

    const ringRadius =
      seatDistCount > 0 ? Math.max(coreRadius + 28, (seatDistSum / seatDistCount) * 0.72) : 0;

    setCanvasSize({ width: stageRect.width, height: stageRect.height });
    setOrbit({ cx, cy, ringRadius, spokes: nextSpokes, pulses: nextPulses });
  };

  useLayoutEffect(() => {
    recomputeOrbit.current();
  }, [measureKey, hoveredId, selectedHypId, latestChecker?.id, isLive, booting]);

  useEffect(() => {
    const stageEl = stageRef.current;
    if (!stageEl || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => recomputeOrbit.current());
    observer.observe(stageEl);
    return () => observer.disconnect();
  }, []);

  const setNodeRef = (id: string) => (el: HTMLElement | null) => {
    if (el) nodeRefs.current.set(id, el);
    else nodeRefs.current.delete(id);
  };

  const renderNode = (item: NodeItem) => {
    const breathStyle =
      item.phaseSec !== undefined
        ? ({ "--breath": `${item.phaseSec}s` } as CSSProperties)
        : undefined;
    return (
      <button
        key={item.id}
        ref={setNodeRef(item.id)}
        type="button"
        className="auto-node-card"
        style={breathStyle}
        data-tone={item.tone}
        data-kind={item.kind}
        data-active={isLive && item.active ? "true" : "false"}
        data-standby={item.standby ? "true" : "false"}
        data-booting={booting && item.standby ? "true" : undefined}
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
              data-active={isLive && (item.active || (booting && item.standby)) ? "true" : "false"}
            />
            <span className="auto-node-name">{item.title}</span>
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
  };

  const hasFocus = Boolean(hoveredId);

  return (
    <div
      className="auto-constellation"
      ref={stageRef}
      data-focus={hasFocus ? "true" : undefined}
      aria-label={t("代理席位")}
    >
      {canvasSize.width > 0 && canvasSize.height > 0 && orbit.spokes.length > 0 && (
        <svg
          className="auto-constellation-svg"
          width={canvasSize.width}
          height={canvasSize.height}
          viewBox={`0 0 ${canvasSize.width} ${canvasSize.height}`}
          aria-hidden="true"
        >
          {orbit.ringRadius > 0 && (
            <circle
              cx={orbit.cx}
              cy={orbit.cy}
              r={orbit.ringRadius}
              className="auto-orbit-ring"
              data-live={isLive ? "true" : "false"}
            />
          )}

          {orbit.spokes.map(spoke => (
            <g
              key={spoke.id}
              className="auto-ray-group"
              data-tone={spoke.tone}
              data-active={spoke.active ? "true" : "false"}
              data-highlighted={spoke.highlighted ? "true" : "false"}
              data-dimmed={spoke.dimmed ? "true" : "false"}
            >
              <path d={spoke.d} className="auto-ray-line" />
              <circle cx={spoke.endX} cy={spoke.endY} r={2} className="auto-ray-anchor" />
              {Array.from({ length: spoke.dotCount }, (_, idx) => {
                const offset = -((idx + 0.5) / spoke.dotCount) * spoke.dotDur;
                return (
                  <circle
                    key={idx}
                    cx={0}
                    cy={0}
                    r={spoke.dotRadius}
                    fillOpacity={spoke.dotOpacity}
                    className="auto-ray-flow-dot"
                  >
                    <animateMotion
                      dur={`${spoke.dotDur.toFixed(2)}s`}
                      begin={`${offset.toFixed(2)}s`}
                      repeatCount="indefinite"
                      path={spoke.motionPath}
                    />
                  </circle>
                );
              })}
            </g>
          ))}

          {orbit.pulses.map(pulse => (
            <g
              key={pulse.key}
              className="auto-pulse-group"
              data-tone={pulse.from}
              data-newest={pulse.newest ? "true" : "false"}
              data-highlighted={pulse.highlighted ? "true" : "false"}
            >
              <path
                d={pulse.d}
                className={pulse.newest ? "auto-handoff-pulse" : "auto-handoff-pulse is-old"}
                strokeOpacity={pulse.opacity}
              />
              {isLive && pulse.newest && (
                <circle cx={0} cy={0} r={4} className="auto-handoff-run">
                  <animateMotion dur="2.6s" repeatCount="indefinite" path={pulse.d} />
                </circle>
              )}
            </g>
          ))}
        </svg>
      )}

      {/* Clockwise 4-stage adversarial orbit around central LAB CHECKER */}
      <div className="auto-stage-orbit">
        {quadrants.map(q => (
          <div
            key={q.spec.role}
            className="auto-quadrant"
            data-slot={q.spec.slot}
            data-tone={q.spec.role}
            data-side={q.spec.anchor}
          >
            <i className="auto-quadrant-wash" aria-hidden="true" />
            <div className="auto-zone-label">
              <span className="auto-zone-code" data-tone={q.spec.role}>
                {q.spec.code}
              </span>
            </div>
            <div className="auto-side-stack">
              {q.items.map(renderNode)}
              {q.hypOverflow > 0 && <span className="auto-quadrant-more">+{q.hypOverflow}</span>}
            </div>
          </div>
        ))}

        <div className="auto-core-column">
          <div className="auto-core">
            <div
              className="auto-core-orbit"
              data-active={isLive ? "true" : "false"}
              data-booting={booting ? "true" : undefined}
            >
              <div className="auto-core-ring" ref={coreRef} data-active={isLive ? "true" : "false"}>
                <span className="auto-core-title">LAB</span>
                <span className="auto-core-sub">CHECKER</span>
              </div>
            </div>
            {latestChecker ? (
              <button
                ref={verdictRef}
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
                {latestChecker.hypothesisId ||
                  latestChecker.runId ||
                  latestChecker.factorId ||
                  latestChecker.seat}{" "}
                · {formatCompactAge(latestChecker.timeMs)}
              </button>
            ) : (
              activeRunner && (
                <button
                  ref={verdictRef}
                  type="button"
                  className="auto-core-verdict auto-core-booting"
                  onClick={onOpenRunnerLog}
                  disabled={!onOpenRunnerLog}
                >
                  <span className="auto-live-dot" data-live="true" />
                  <span>{activeRunner.name}</span>
                  <span>·</span>
                  <span className="auto-core-elapsed">{activeRunner.elapsed}</span>
                </button>
              )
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
