import { useMemo, useState } from "react";
import type { ResearchHypothesis } from "../../src/generated/asterion/lab_pb";
import { type MessageValues, translate } from "../../src/i18n";
import { StatusBadge } from "../../src/ui/StatusBadge";

const t = (key: string, values?: MessageValues) =>
  translate("asterion.terminal.research", key, values);

export interface GraveyardItem {
  hypothesis: ResearchHypothesis;
  sessionId?: string;
  sessionTitle?: string;
  derivedCount: number;
}

const METRIC_PRIORITY = [
  "dsr",
  "sharpe",
  "oos_sharpe",
  "pbo",
  "icir",
  "total_return",
  "max_drawdown",
  "calmar",
] as const;

export function orderedMetrics(metrics: Record<string, number>): [string, number][] {
  const rank = (key: string) => {
    const idx = METRIC_PRIORITY.indexOf(key as (typeof METRIC_PRIORITY)[number]);
    return idx === -1 ? METRIC_PRIORITY.length : idx;
  };
  return Object.entries(metrics)
    .sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b))
    .slice(0, 4);
}

export function formatMetricBadge(key: string, value: number): string {
  if (key === "total_return" || key === "max_drawdown") {
    return `${key === "total_return" ? "RET" : "DD"} ${(value * 100).toFixed(1)}%`;
  }
  const labels: Record<string, string> = {
    dsr: "DSR",
    sharpe: "SR",
    oos_sharpe: "OOS",
    pbo: "PBO",
    icir: "ICIR",
    calmar: "CAL",
  };
  return `${labels[key] ?? key.toUpperCase()} ${value.toFixed(2)}`;
}

export function metricChipTone(key: string, value: number): "ok" | "danger" | undefined {
  if (key === "dsr") return value >= 0.95 ? "ok" : value < 0.5 ? "danger" : undefined;
  if (key === "pbo") return value <= 0.25 ? "ok" : value >= 0.5 ? "danger" : undefined;
  if (key === "sharpe" || key === "oos_sharpe") {
    return value >= 1 ? "ok" : value < 0 ? "danger" : undefined;
  }
  if (key === "total_return") return value > 0 ? "ok" : value < 0 ? "danger" : undefined;
  return undefined;
}

export function formatRelative(ms: bigint): string {
  const n = Number(ms);
  if (!Number.isFinite(n) || n <= 0) return "";
  const sec = Math.max(0, Math.floor((Date.now() - n) / 1000));
  if (sec < 60) return t("{n}s 前", { n: sec });
  const min = Math.floor(sec / 60);
  if (min < 60) return t("{n}m 前", { n: min });
  const hr = Math.floor(min / 60);
  if (hr < 48) return t("{n}h 前", { n: hr });
  const days = Math.floor(hr / 24);
  return t("{n}d 前", { n: days });
}

function formatLifespan(createdMs: bigint, updatedMs: bigint): string {
  const deltaSec = Math.floor((Number(updatedMs) - Number(createdMs)) / 1000);
  if (!Number.isFinite(deltaSec) || deltaSec < 60) return "";
  const min = Math.floor(deltaSec / 60);
  if (min < 60) return t("存活 {n}m", { n: min });
  const hr = Math.floor(min / 60);
  return t("存活 {n}h", { n: hr });
}

// Structured post-mortem archive modeled on pequalnp.com/graveyard:
// cause filter pills + epitaph cards (claimed thesis, cause of death, evidence, lineage).
export function GraveyardView({
  items,
  mode,
  searchQuery = "",
  selectedHypId = "",
  onOpenTopic,
  onSelectParent,
  onOpenArtifact,
}: {
  items: GraveyardItem[];
  mode: "global" | "topic";
  searchQuery?: string;
  selectedHypId?: string;
  onOpenTopic?: (sessionId: string) => void;
  onSelectParent?: (parentId: string) => void;
  onOpenArtifact: (item: { runId?: string; sweepId?: string; factorId?: string }) => void;
}) {
  const [causeTag, setCauseTag] = useState("");
  const [topicFilter, setTopicFilter] = useState("");
  const [localSearch, setLocalSearch] = useState("");

  const query = mode === "global" ? localSearch : searchQuery;

  const topicOptions = useMemo(() => {
    if (mode !== "global") return [];
    const map = new Map<string, string>();
    for (const item of items) {
      if (item.sessionId && !map.has(item.sessionId)) {
        map.set(item.sessionId, item.sessionTitle || item.sessionId);
      }
    }
    return Array.from(map.entries()).map(([id, title]) => ({ id, title }));
  }, [items, mode]);

  const topicScoped = useMemo(() => {
    if (mode !== "global" || !topicFilter) return items;
    return items.filter(item => item.sessionId === topicFilter);
  }, [items, mode, topicFilter]);

  const tagCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const item of topicScoped) {
      for (const tag of item.hypothesis.failureTags) {
        counts.set(tag, (counts.get(tag) ?? 0) + 1);
      }
    }
    return Array.from(counts.entries()).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  }, [topicScoped]);

  const activeCause = causeTag && tagCounts.some(([tag]) => tag === causeTag) ? causeTag : "";

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return topicScoped.filter(item => {
      const h = item.hypothesis;
      if (activeCause && !h.failureTags.includes(activeCause)) return false;
      if (!q) return true;
      const hay = [
        h.id,
        h.title,
        h.family,
        h.thesis,
        h.verdictReason,
        h.moduleRef,
        item.sessionTitle ?? "",
        ...h.failureTags,
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }, [topicScoped, activeCause, query]);

  const toggleCause = (tag: string) => {
    setCauseTag(prev => (prev === tag ? "" : tag));
  };

  if (items.length === 0) {
    return <div className="auto-pane-empty">{t("暂无证伪记录")}</div>;
  }

  return (
    <div className="auto-graveyard" data-mode={mode}>
      <div className="auto-grave-filters">
        <div className="auto-grave-pills" role="group" aria-label={t("死因筛选")}>
          <button
            type="button"
            className="auto-tab"
            aria-pressed={activeCause === ""}
            onClick={() => setCauseTag("")}
          >
            {`${t("全部死因")} (${topicScoped.length})`}
          </button>
          {tagCounts.map(([tag, count]) => (
            <button
              key={tag}
              type="button"
              className="auto-tab auto-grave-cause-pill"
              aria-pressed={activeCause === tag}
              onClick={() => toggleCause(tag)}
            >
              {`${tag} (${count})`}
            </button>
          ))}
        </div>

        <div className="auto-grave-controls">
          {mode === "global" && topicOptions.length > 1 && (
            <select
              className="auto-grave-topic-select"
              aria-label={t("按课题筛选")}
              value={topicFilter}
              onChange={e => setTopicFilter(e.target.value)}
            >
              <option value="">{t("全部课题")}</option>
              {topicOptions.map(opt => (
                <option key={opt.id} value={opt.id}>
                  {opt.title}
                </option>
              ))}
            </select>
          )}
          {mode === "global" && (
            <input
              type="search"
              className="auto-search"
              aria-label={t("搜索假设与失败标签")}
              placeholder={t("搜索假设 / 死因 / 标签...")}
              value={localSearch}
              onChange={e => setLocalSearch(e.target.value)}
            />
          )}
          <span className="auto-grave-count">
            {filtered.length === items.length
              ? `${filtered.length}`
              : `${filtered.length} / ${items.length}`}
          </span>
        </div>
      </div>

      {filtered.length > 0 ? (
        <ul className="auto-graves" aria-label={t("证伪墓地")}>
          {filtered.map(item => {
            const h = item.hypothesis;
            const metrics = orderedMetrics(h.metrics);
            const lifespan = formatLifespan(h.createdMs, h.updatedMs);
            const relTime = formatRelative(h.updatedMs);
            const timeMeta = [lifespan, relTime].filter(Boolean).join(" · ");
            return (
              <li
                key={h.id}
                className="auto-grave-card"
                data-selected={selectedHypId === h.id ? "true" : "false"}
              >
                <div className="auto-grave-top">
                  <div className="auto-grave-meta">
                    <StatusBadge tone="danger">{t("墓地")}</StatusBadge>
                    <span className="auto-grave-id">{h.id}</span>
                    {h.family && <span className="auto-grave-family">{h.family}</span>}
                    {h.parentId &&
                      (mode === "topic" && onSelectParent ? (
                        <button
                          type="button"
                          className="lab-link auto-grave-parent"
                          onClick={() => onSelectParent(h.parentId)}
                        >
                          ↳ {h.parentId}
                        </button>
                      ) : (
                        <span className="auto-grave-parent">↳ {h.parentId}</span>
                      ))}
                  </div>
                  {timeMeta && <span className="auto-grave-time">{timeMeta}</span>}
                </div>

                <h3 className="auto-grave-title">{h.title}</h3>

                {(h.failureTags.length > 0 || metrics.length > 0) && (
                  <div className="auto-grave-evidence">
                    {h.failureTags.map(tag => (
                      <button
                        key={tag}
                        type="button"
                        className="tag auto-grave-tag-btn"
                        data-tone="danger"
                        aria-pressed={activeCause === tag}
                        onClick={() => toggleCause(tag)}
                      >
                        {tag}
                      </button>
                    ))}
                    {metrics.map(([k, v]) => (
                      <span key={k} className="auto-metric-chip" data-tone={metricChipTone(k, v)}>
                        {formatMetricBadge(k, v)}
                      </span>
                    ))}
                  </div>
                )}

                {(h.thesis || h.verdictReason) && (
                  <div className="auto-grave-body">
                    {h.thesis && (
                      <div className="auto-grave-field">
                        <span className="auto-grave-key">{t("原假设")}</span>
                        <p className="auto-grave-claimed">{h.thesis}</p>
                      </div>
                    )}
                    {h.verdictReason && (
                      <div className="auto-grave-field">
                        <span className="auto-grave-key">{t("死因")}</span>
                        <p className="auto-grave-cause">{h.verdictReason}</p>
                      </div>
                    )}
                  </div>
                )}

                <div className="auto-grave-foot">
                  <div className="auto-grave-lineage">
                    <span>
                      {item.derivedCount > 0
                        ? t("衍生 {n} 个后续假设", { n: item.derivedCount })
                        : t("已归档，避免重复试错")}
                    </span>
                    {h.moduleRef && <span className="auto-grave-module">{h.moduleRef}</span>}
                  </div>
                  <div className="auto-grave-links">
                    {h.factorId && (
                      <button
                        type="button"
                        className="lab-link"
                        onClick={() => onOpenArtifact({ factorId: h.factorId })}
                      >
                        {t("因子报告")}
                      </button>
                    )}
                    {h.runId && (
                      <button
                        type="button"
                        className="lab-link"
                        onClick={() => onOpenArtifact({ runId: h.runId })}
                      >
                        {t("回测")}
                      </button>
                    )}
                    {h.sweepId && (
                      <button
                        type="button"
                        className="lab-link"
                        onClick={() => onOpenArtifact({ sweepId: h.sweepId })}
                      >
                        {t("扫描")}
                      </button>
                    )}
                    {mode === "global" && item.sessionId && onOpenTopic && (
                      <button
                        type="button"
                        className="lab-link auto-grave-topic-link"
                        onClick={() => onOpenTopic(item.sessionId!)}
                      >
                        {item.sessionTitle || item.sessionId} →
                      </button>
                    )}
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
      ) : (
        <div className="auto-pane-empty">{t("暂无匹配证伪记录")}</div>
      )}
    </div>
  );
}
