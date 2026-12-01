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

type RayTone = "thinker" | "barrier" | "builder" | "red_team" | "candidate" | "rejected";
type ZoneSide = "left" | "right" | "bottom";

interface NodeItem {
  id: string;
  kind: "seat" | "hypothesis";
  zone: ZoneSide;
  tone: RayTone;
  title: string;
  subtitle: string;
  badge: string;
  active: boolean;
  hypothesisId?: string;
  selected: boolean;
  tooltip: string;
}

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

const MAX_SEATS = 4;
const MAX_INFLIGHT = 4;
const MAX_SHELF = 10;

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
    case "rejected":
      return t("墓地");
    default:
      return stage;
  }
}

function seatTone(role: string): RayTone {
  const lower = role.toLowerCase();
  if (lower.includes("red")) return "red_team";
  if (lower.includes("barrier") || lower.includes("screen")) return "barrier";
  if (lower.includes("build") || lower.includes("strat")) return "builder";
  return "thinker";
}

function stageToneKey(stage: string): RayTone {
  if (stage === "screening") return "barrier";
  if (stage === "building") return "builder";
  if (stage === "red_team") return "red_team";
  if (stage === "candidate") return "candidate";
  if (stage === "rejected") return "rejected";
  return "thinker";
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

function shelfSubtitle(h: ResearchHypothesis): string {
  const m = h.metrics;
  if (h.stage === "candidate") {
    return primaryMetricSummary(h);
  }
  if (typeof m.sharpe === "number") {
    return `SR ${m.sharpe.toFixed(2)}${typeof m.oos_sharpe === "number" ? ` · OOS ${m.oos_sharpe.toFixed(2)}` : ""}`;
  }
  if (typeof m.icir === "number") {
    return `ICIR ${m.icir.toFixed(2)}`;
  }
  if (h.family) return h.family;
  return t("墓地");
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
  onSelectClusterStage: (stage: "all" | "active" | "candidate" | "rejected") => void;
  onOpenCheckerArtifact: (ev: ResearchEvent) => void;
}) {
  const stageRef = useRef<HTMLDivElement>(null);
  const coreRef = useRef<HTMLDivElement>(null);
  const nodeRefs = useRef<Map<string, HTMLElement>>(new Map());
  const [hoveredId, setHoveredId] = useState<string>("");
  const [canvasSize, setCanvasSize] = useState({ width: 0, height: 0 });
  const [rays, setRays] = useState<RayGeometry[]>([]);

  const { seatItems, inflightItems, shelfItems, shelfOverflow, candidateCount, rejectedCount } =
    useMemo(() => {
      const nextSeats: NodeItem[] = seats.slice(0, MAX_SEATS).map(seat => {
        const working = seat.state === "working";
        const sub = seat.hypothesisId
          ? `${seat.hypothesisId} · ${seat.task || seat.state}`
          : seat.task || seat.state;
        return {
          id: `seat:${seat.seat}`,
          kind: "seat",
          zone: "left",
          tone: seatTone(seat.role),
          title: seat.seat,
          subtitle: sub,
          badge: seat.role.replace("_", " ").toUpperCase(),
          active: working,
          hypothesisId: seat.hypothesisId || undefined,
          selected: Boolean(seat.hypothesisId && seat.hypothesisId === selectedHypId),
          tooltip: `${seat.seat} (${seat.role}) — ${sub}`,
        };
      });

      const activeHyps: ResearchHypothesis[] = [];
      const settledHyps: ResearchHypothesis[] = [];
      for (const h of hypotheses) {
        if (h.stage === "candidate" || h.stage === "rejected") settledHyps.push(h);
        else activeHyps.push(h);
      }
      // Show candidates before rejected items on the bottom shelf so winners lead visually.
      settledHyps.sort((a, b) => {
        if (a.stage === b.stage) return 0;
        return a.stage === "candidate" ? -1 : 1;
      });

      const nextInflight: NodeItem[] = activeHyps.slice(0, MAX_INFLIGHT).map(h => ({
        id: `hyp:${h.id}`,
        kind: "hypothesis",
        zone: "right",
        tone: stageToneKey(h.stage),
        title: h.id,
        subtitle: primaryMetricSummary(h),
        badge: stageShortLabel(h.stage),
        active: h.stage !== "proposed" || h.id === latestChecker?.hypothesisId,
        hypothesisId: h.id,
        selected: h.id === selectedHypId,
        tooltip: `${h.id}: ${h.title}`,
      }));

      const nextShelf: NodeItem[] = settledHyps.slice(0, MAX_SHELF).map(h => ({
        id: `hyp:${h.id}`,
        kind: "hypothesis",
        zone: "bottom",
        tone: stageToneKey(h.stage),
        title: h.id,
        subtitle: shelfSubtitle(h),
        badge: stageShortLabel(h.stage),
        active: h.stage === "candidate" || h.id === latestChecker?.hypothesisId,
        hypothesisId: h.id,
        selected: h.id === selectedHypId,
        tooltip: `${h.id}: ${h.title}${h.verdictReason ? ` — ${h.verdictReason}` : ""}`,
      }));

      return {
        seatItems: nextSeats,
        inflightItems: nextInflight,
        shelfItems: nextShelf,
        shelfOverflow: Math.max(0, settledHyps.length - MAX_SHELF),
        candidateCount: topic.stageCounts.candidate ?? 0,
        rejectedCount: topic.stageCounts.rejected ?? 0,
      };
    }, [seats, hypotheses, topic.stageCounts, latestChecker?.hypothesisId, selectedHypId]);

  const allItems = useMemo(
    () => [...seatItems, ...inflightItems, ...shelfItems],
    [seatItems, inflightItems, shelfItems],
  );
  const hasAnyNodes = allItems.length > 0;

  const measureKey = useMemo(
    () => allItems.map(item => `${item.id}:${item.zone}:${item.active ? 1 : 0}`).join("|"),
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

    // Identify the topmost Y of bottom shelf cards so second-row rays soften cleanly behind row 1.
    let minShelfTop = Infinity;
    for (const item of shelfItems) {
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
      let dimmed = false;
      if (item.zone === "left") {
        endX = right;
        endY = (top + bottom) / 2;
      } else if (item.zone === "right") {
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
      const beadT = item.zone === "bottom" ? 0.64 : 0.55;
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
    <div
      className="auto-constellation"
      data-empty={hasAnyNodes ? "false" : "true"}
      ref={stageRef}
      aria-label={t("代理席位")}
    >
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

      {/* Upper active band: Active Seats | Elevated LAB Core | In-flight Hypotheses */}
      <div className="auto-stage-upper">
        <div className="auto-band-side" data-side="left">
          {seatItems.length > 0 && (
            <>
              <div className="auto-zone-label">
                <span className="auto-zone-code">SEATS</span>
                <span className="auto-zone-title">{t("活跃席位")}</span>
                <span className="auto-zone-count">{seatItems.length}</span>
              </div>
              <div className="auto-side-stack">{seatItems.map(renderNode)}</div>
            </>
          )}
        </div>

        <div className="auto-core-column">
          <div className="auto-core">
            <div className="auto-core-orbit" data-active={isLive ? "true" : "false"}>
              <div className="auto-core-ring" ref={coreRef} data-active={isLive ? "true" : "false"}>
                <span className="auto-core-title">LAB</span>
                <span className="auto-core-sub">CHECKER</span>
              </div>
            </div>
            {latestChecker ? (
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
            ) : !hasAnyNodes ? (
              <span className="auto-core-idle">{t("等待外部 AI 接入")}</span>
            ) : null}
          </div>
        </div>

        <div className="auto-band-side" data-side="right">
          {inflightItems.length > 0 && (
            <>
              <button
                type="button"
                className="auto-zone-label auto-zone-btn"
                aria-pressed={stageFilter === "active"}
                onClick={() => onSelectClusterStage(stageFilter === "active" ? "all" : "active")}
              >
                <span className="auto-zone-code">IN-FLIGHT</span>
                <span className="auto-zone-title">{t("在研假设")}</span>
                <span className="auto-zone-count">{inflightItems.length}</span>
              </button>
              <div className="auto-side-stack">{inflightItems.map(renderNode)}</div>
            </>
          )}
        </div>
      </div>

      {/* Full-width bottom results library shelf (Candidates + Graveyard) */}
      {shelfItems.length > 0 && (
        <div className="auto-shelf">
          <div className="auto-shelf-head">
            <span className="auto-zone-code">RESULTS LIBRARY</span>
            <span className="auto-zone-title">{t("研究结果库")}</span>
            <button
              type="button"
              className="auto-shelf-pill"
              data-tone="candidate"
              aria-pressed={stageFilter === "candidate"}
              onClick={() =>
                onSelectClusterStage(stageFilter === "candidate" ? "all" : "candidate")
              }
            >
              {t("候选")} {candidateCount}
            </button>
            <button
              type="button"
              className="auto-shelf-pill"
              data-tone="rejected"
              aria-pressed={stageFilter === "rejected"}
              onClick={() => onSelectClusterStage(stageFilter === "rejected" ? "all" : "rejected")}
            >
              {t("墓地")} {rejectedCount}
            </button>
          </div>
          <div className="auto-shelf-grid">
            {shelfItems.map(renderNode)}
            {shelfOverflow > 0 && (
              <button
                type="button"
                className="auto-cluster-more"
                onClick={() => onSelectClusterStage("rejected")}
              >
                +{shelfOverflow}
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
