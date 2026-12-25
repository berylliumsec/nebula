import { useMemo, useState } from "react";
import { isNumeric } from "../../api/exactJson";
import type { GraphCandidate } from "./analyze";
import { copyText } from "./format";
import { hintFor, type PresentationPlan } from "./hints";
import { pathSegments, type NormalizedResult, type ResultNode } from "./normalize";
import type { NodeSelection } from "./PropertyGrid";
import { copyLabel, HIDDEN_VALUE, isRedacted } from "./redaction";
import { CopyAction } from "./ValueView";

/** Markers drawn before the graph says it is showing a subset. */
const NODE_LIMIT = 300;
const EDGE_LIMIT = 800;
/** Relationships listed before a "show more" control takes over. */
const ROW_PAGE = 800;
const SIZE = 720;
const RADIUS = 250;

interface LaidOutNode {
  id: string;
  label: string;
  x: number;
  y: number;
  node?: ResultNode;
  /** True when this marker exists only because an edge names it. */
  implied: boolean;
}

interface LaidOutEdge {
  key: string;
  source: LaidOutNode;
  target: LaidOutNode;
  node: ResultNode;
}

interface GraphLayout {
  nodes: LaidOutNode[];
  edges: LaidOutEdge[];
  /** True when the limits, not the data, left something out of the picture. */
  truncated: boolean;
}

function endpointText(value: unknown): string | undefined {
  return typeof value === "string" || isNumeric(value) ? String(value) : undefined;
}

/** One field's text, or a stand-in while a hint hides it. */
function shownText(result: NormalizedResult, plan: PresentationPlan, item: ResultNode, key: string): string | undefined {
  if (item.type !== "object" || !Object.hasOwn(item.value as object, key)) return undefined;
  const text = endpointText((item.value as Record<string, unknown>)[key]);
  return text !== undefined && isRedacted(plan, result.childAt(item, key)) ? HIDDEN_VALUE : text;
}

/**
 * The marker an endpoint belongs to. A hidden endpoint gets a marker of its
 * own: joining it to the node it names would show what the hint hides.
 */
function endpoint(result: NormalizedResult, plan: PresentationPlan, edge: ResultNode, key: string): { id: string; label: string } | undefined {
  const label = shownText(result, plan, edge, key);
  if (label === undefined) return undefined;
  const child = result.childAt(edge, key);
  return isRedacted(plan, child) ? { id: `hidden:${child.path}`, label } : { id: `id:${label}`, label };
}

function nodeLabel(result: NormalizedResult, plan: PresentationPlan, graph: GraphCandidate, item: ResultNode, idKey: string): string {
  const label = graph.nodeLabelKey ? shownText(result, plan, item, graph.nodeLabelKey) : undefined;
  if (label !== undefined && label !== HIDDEN_VALUE) return label;
  return shownText(result, plan, item, idKey) ?? HIDDEN_VALUE;
}

/**
 * Deterministic circular placement. It runs only when the relationship view is
 * opened, and it never invents an edge: markers come from the published node
 * collection, plus any endpoint an edge names that the collection does not.
 */
export function layoutGraph(result: NormalizedResult, plan: PresentationPlan, graph: GraphCandidate): GraphLayout {
  const byId = new Map<string, LaidOutNode>();
  const order: LaidOutNode[] = [];
  const add = (id: string, label: string, node: ResultNode | undefined, implied: boolean) => {
    const existing = byId.get(id);
    if (existing) {
      if (existing.implied && !implied) {
        existing.implied = false;
        existing.label = label;
        existing.node = node;
      }
      return existing;
    }
    const created: LaidOutNode = { id, label, x: 0, y: 0, node, implied };
    byId.set(id, created);
    order.push(created);
    return created;
  };

  const nodesNode = graph.nodesPath ? result.resolve(pathSegments(graph.nodesPath)) : undefined;
  if (nodesNode && nodesNode.type === "array" && graph.nodeIdKey) {
    for (const item of result.childWindow(nodesNode, 0, NODE_LIMIT)) {
      if (item.type !== "object") continue;
      const record = item.value as Record<string, unknown>;
      const id = endpointText(record[graph.nodeIdKey]);
      if (id === undefined) continue;
      add(`id:${id}`, nodeLabel(result, plan, graph, item, graph.nodeIdKey), item, false);
    }
  }

  const edgesNode = result.resolve(pathSegments(graph.edgesPath));
  const edges: LaidOutEdge[] = [];
  let truncated = graph.nodeCount > NODE_LIMIT || graph.edgeCount > EDGE_LIMIT;
  if (edgesNode && edgesNode.type === "array") {
    for (const item of result.childWindow(edgesNode, 0, EDGE_LIMIT)) {
      const source = endpoint(result, plan, item, graph.sourceKey);
      const target = endpoint(result, plan, item, graph.targetKey);
      if (!source || !target) continue;
      const added = [source, target].filter(({ id }) => !byId.has(id)).length;
      if (added > 0 && order.length + added > NODE_LIMIT) {
        truncated = true;
        continue;
      }
      edges.push({
        key: item.path,
        source: add(source.id, source.label, undefined, true),
        target: add(target.id, target.label, undefined, true),
        node: item,
      });
    }
  }

  const count = Math.max(1, order.length);
  order.forEach((node, index) => {
    const angle = (index / count) * Math.PI * 2 - Math.PI / 2;
    node.x = SIZE / 2 + RADIUS * Math.cos(angle);
    node.y = SIZE / 2 + RADIUS * Math.sin(angle);
  });

  return { nodes: order, edges, truncated };
}

interface RelationshipRow {
  node: ResultNode;
  /** Undefined when the relationship does not name this endpoint. */
  source?: string;
  target?: string;
}

/** Every relationship in published order, whether or not the picture drew it. */
function relationshipRows(result: NormalizedResult, plan: PresentationPlan, graph: GraphCandidate, limit: number): RelationshipRow[] {
  const edges = result.resolve(pathSegments(graph.edgesPath));
  if (!edges || edges.type !== "array") return [];
  const rows = result.childWindow(edges, 0, limit).map((node) => ({
    node,
    source: endpoint(result, plan, node, graph.sourceKey),
    target: endpoint(result, plan, node, graph.targetKey),
  }));
  // Name endpoints as their nodes do, including nodes the picture left out.
  const named = new Map<string, string>();
  const wanted = new Set(rows.flatMap(({ source, target }) => [source?.id, target?.id]));
  const nodes = graph.nodesPath ? result.resolve(pathSegments(graph.nodesPath)) : undefined;
  const idKey = graph.nodeIdKey;
  if (nodes?.type === "array" && idKey) {
    (nodes.value as unknown[]).forEach((value, index) => {
      if (typeof value !== "object" || value === null) return;
      const id = `id:${endpointText((value as Record<string, unknown>)[idKey])}`;
      if (wanted.has(id) && !named.has(id)) named.set(id, nodeLabel(result, plan, graph, result.childAt(nodes, index), idKey));
    });
  }
  const label = (end: { id: string; label: string } | undefined) => {
    const name = end && named.get(end.id);
    return name === undefined || name === HIDDEN_VALUE ? end?.label : name;
  };
  return rows.map(({ node, source, target }) => ({ node, source: label(source), target: label(target) }));
}

interface GraphViewProps extends NodeSelection {
  result: NormalizedResult;
  plan: PresentationPlan;
  graph: GraphCandidate;
}

/**
 * A node-and-edge view of a relationship-shaped collection, with the same
 * relationships listed as a table underneath. The table is not a fallback for
 * failure: it is the representation for anyone not using the picture.
 */
export function GraphView({ result, plan, graph, selected, onSelect }: GraphViewProps) {
  const [showGraphic, setShowGraphic] = useState(true);
  const [rowLimit, setRowLimit] = useState(ROW_PAGE);
  const layout = useMemo(() => layoutGraph(result, plan, graph), [graph, plan, result]);
  const rows = useMemo(() => relationshipRows(result, plan, graph, rowLimit), [graph, plan, result, rowLimit]);
  const implied = layout.nodes.filter((node) => node.implied).length;

  return <div className="structured-graph">
    <p className="structured-derived">
      Derived presentation: {layout.nodes.length.toLocaleString()} {layout.nodes.length === 1 ? "node" : "nodes"} and {layout.edges.length.toLocaleString()} {layout.edges.length === 1 ? "relationship" : "relationships"} read from
      {" "}<code className="structured-mono">{graph.edgesPath}</code>
      {graph.nodesPath ? <> and <code className="structured-mono">{graph.nodesPath}</code></> : <> (the nodes are the endpoints these relationships name)</>}
      {" "}using <code className="structured-mono">{graph.sourceKey}</code> → <code className="structured-mono">{graph.targetKey}</code>.
    </p>
    {implied > 0 && graph.nodesPath && <p className="structured-derived" role="status">
      {implied} {implied === 1 ? "endpoint names a node" : "endpoints name nodes"} that the published node collection does not contain. They are shown as named endpoints, not invented records.
    </p>}
    {layout.truncated && <p className="structured-derived" role="status">
      The picture shows {layout.edges.length.toLocaleString()} of {graph.edgeCount.toLocaleString()} relationships. It is limited to {NODE_LIMIT.toLocaleString()} nodes and {EDGE_LIMIT.toLocaleString()} relationships. The table below and the tree reach every one.
    </p>}

    {!layout.truncated && layout.edges.length === 0 && <p className="structured-empty">No relationship in this collection names both endpoints.</p>}

    <button type="button" className="button quiet" aria-expanded={showGraphic} onClick={() => setShowGraphic(!showGraphic)}>
      {showGraphic ? "Hide the picture" : "Show the picture"}
    </button>

    {showGraphic && <svg
      className="structured-graph-canvas"
      viewBox={`0 0 ${SIZE} ${SIZE}`}
      role="group"
      aria-label={`Relationship graph: ${layout.nodes.length} nodes, ${layout.edges.length} relationships`}
    >
      <g className="structured-graph-edges">
        {layout.edges.map((edge) => <line
          key={edge.key}
          x1={edge.source.x}
          y1={edge.source.y}
          x2={edge.target.x}
          y2={edge.target.y}
        />)}
      </g>
      {layout.nodes.map((node) => <g
        key={node.id}
        className="structured-graph-node"
        data-implied={node.implied ? "true" : undefined}
        data-selected={node.node && selected?.path === node.node.path ? "true" : undefined}
        role="button"
        tabIndex={0}
        aria-label={`${node.label}${node.implied ? " (named by a relationship, not in the node collection)" : ""}`}
        onClick={() => node.node && onSelect(node.node)}
        onKeyDown={(event) => {
          if (event.key !== "Enter" && event.key !== " ") return;
          event.preventDefault();
          if (node.node) onSelect(node.node);
        }}
      >
        <circle cx={node.x} cy={node.y} r={node.implied ? 7 : 10} />
        <text x={node.x} y={node.y - 16} textAnchor="middle">{node.label.slice(0, 24)}</text>
      </g>)}
    </svg>}

    <table className="structured-graph-table">
      <caption>Relationships in {graph.label}</caption>
      <thead>
        <tr>
          <th scope="col">{graph.sourceKey}</th>
          <th scope="col">{graph.targetKey}</th>
          <th scope="col"><span className="sr-only">Relationship detail</span></th>
        </tr>
      </thead>
      <tbody>
        {rows.map(({ node, source, target }) => {
          const name = `${source ?? "not present"} to ${target ?? "not present"}`;
          return <tr key={node.path} data-selected={selected?.path === node.path ? "true" : undefined}>
            <td>{source ?? <span className="structured-absent">not present</span>}</td>
            <td>{target ?? <span className="structured-absent">not present</span>}</td>
            <td className="structured-table-actions">
              <CopyAction text={copyText(node.value)} label={copyLabel(plan, node, `Copy relationship ${name}`)} />
              <button type="button" className="structured-nested" onClick={(event) => onSelect(node, event.currentTarget)}>
                Detail<span className="sr-only"> of {name}</span>
              </button>
            </td>
          </tr>;
        })}
      </tbody>
    </table>
    {rows.length < graph.edgeCount && <button type="button" className="button quiet structured-more" onClick={() => setRowLimit(rowLimit + ROW_PAGE)}>
      Show {Math.min(ROW_PAGE, graph.edgeCount - rows.length).toLocaleString()} more of {graph.edgeCount.toLocaleString()} relationships
    </button>}
    {hintFor(plan.descriptions, graph.edgesPath) && <p>{hintFor(plan.descriptions, graph.edgesPath)}</p>}
  </div>;
}

export default GraphView;
