import { useEffect, useState } from "react";

import {
  formatDuration,
  kindIcon,
  timelineSummary,
  type Timeline,
  type TimelineNode,
} from "./activity";

/** 默认收起成一行。展开后是树，合并行可以再打开。 */
export function ActivityTimeline({
  timeline,
  queue = null,
}: {
  timeline: Timeline;
  queue?: string | null;
}) {
  const now = useNow(timeline.running);
  if (!timeline.nodes.length && !queue) return null;
  const summary = timelineSummary(timeline, now, queue);
  if (!timeline.nodes.length) {
    return (
      <div className="activity-card">
        <div className="activity-summary">
          <span className="activity-sum">
            <span className="material-symbols-outlined" aria-hidden="true">account_tree</span>
            <span>{summary}</span>
          </span>
        </div>
      </div>
    );
  }
  return (
    <details className="activity-card">
      <summary>
        <span className="activity-sum">
          <span className="material-symbols-outlined" aria-hidden="true">account_tree</span>
          <span>{summary}</span>
        </span>
        <span className="material-symbols-outlined activity-chevron" aria-hidden="true">expand_more</span>
      </summary>
      <NodeList nodes={timeline.nodes} now={now} />
    </details>
  );
}

function NodeList({ nodes, now }: { nodes: TimelineNode[]; now: number }) {
  return (
    <ol className="activity">
      {nodes.map((node) => (
        <li key={node.id} className={node.status}>
          {node.children.length > 0 ? (
            <details className="activity-node">
              <summary>
                <NodeRow node={node} now={now} />
              </summary>
              <NodeList nodes={node.children} now={now} />
            </details>
          ) : (
            <NodeRow node={node} now={now} />
          )}
        </li>
      ))}
    </ol>
  );
}

function NodeRow({ node, now }: { node: TimelineNode; now: number }) {
  const duration = nodeDuration(node, now);
  return (
    <div className="activity-line">
      <span className={`material-symbols-outlined activity-kind ${node.status}`} aria-hidden="true">
        {kindIcon(node.kind)}
      </span>
      <span className="title">{node.label}</span>
      {duration ? <span className="detail">{duration}</span> : null}
    </div>
  );
}

function nodeDuration(node: TimelineNode, now: number): string {
  if (node.startedAt == null) return "";
  const end = node.status === "running" ? now : node.endedAt;
  if (end == null) return "";
  return formatDuration(Math.max(0, end - node.startedAt));
}

function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return undefined;
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [active]);
  return now;
}
