import { useMemo, useState } from "react";
import { Search } from "lucide-react";
import { boardElapsed, type ButlerBoard, type ButlerBoardItem } from "../api/butlerBoard";
import styles from "./ButlerProjectsList.module.css";

type Project = { id: string; name: string };

interface ProjectRow {
  project: Project;
  stages: string[];
  waiting: number;
  working: number;
  failed: number;
  goals: number;
  latest?: ButlerBoardItem;
}

/**
 * Project snapshots in Butler mode: one card per project with what needs the
 * operator, what is working, and the stages its goal chats are in. It reads
 * the Butler board Butler mode already polls; a card opens the Project Snapshot.
 */
export function ButlerProjectsList({ projects, board, onOpenSnapshot }: {
  projects: Project[];
  board?: ButlerBoard;
  onOpenSnapshot: (project: Project) => void;
}) {
  const [query, setQuery] = useState("");
  const [stage, setStage] = useState<string>();
  const now = Date.now();

  const rows = useMemo(() => {
    const byProject = new Map<string, ProjectRow>();
    const row = (project: Project) => {
      let value = byProject.get(project.id);
      if (!value) { value = { project, stages: [], waiting: 0, working: 0, failed: 0, goals: 0 }; byProject.set(project.id, value); }
      return value;
    };
    for (const project of projects) row(project);
    for (const counted of board?.projects ?? []) { const value = byProject.get(counted.id); if (value) value.goals = counted.counts.active + counted.counts.idle; }
    for (const item of board?.items ?? []) {
      // Only projects the operator can open: archived ones stay out of the list.
      if (!byProject.has(item.project.id)) continue;
      const value = row(item.project);
      if (item.state === "waiting") value.waiting += 1;
      else if (item.state === "working") value.working += 1;
      else if (item.state === "failed") value.failed += 1;
      const label = item.workStage?.label;
      if (label && item.section !== "completed" && !value.stages.includes(label)) value.stages.push(label);
      if (!value.latest || item.updatedAt > value.latest.updatedAt) value.latest = item;
    }
    // What needs the operator first, then what is working, then the rest by name.
    return [...byProject.values()].sort((a, b) => (b.waiting + b.failed) - (a.waiting + a.failed) || b.working - a.working || a.project.name.localeCompare(b.project.name));
  }, [projects, board]);

  const stageCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const value of rows) for (const label of value.stages) counts.set(label, (counts.get(label) ?? 0) + 1);
    return [...counts.entries()];
  }, [rows]);
  const needle = query.trim().toLocaleLowerCase();
  const shown = rows.filter((value) => (!stage || value.stages.includes(stage)) && (!needle || value.project.name.toLocaleLowerCase().includes(needle)));

  return <section className={styles.projects} aria-label="All projects">
    <header className={styles.head}><h2>All projects</h2><span className={styles.muted}>{rows.length.toLocaleString()}</span></header>
    {stageCounts.length > 0 && <div className={styles.stages} role="group" aria-label="Filter projects by stage">
      <button type="button" aria-pressed={!stage} onClick={() => setStage(undefined)}>All {rows.length}</button>
      {stageCounts.map(([label, count]) => <button key={label} type="button" aria-pressed={stage === label} onClick={() => setStage(stage === label ? undefined : label)}>{label} {count}</button>)}
    </div>}
    <label className={`${styles.search} compound-search`}><Search size={15} aria-hidden="true" /><input type="search" placeholder="Search projects" aria-label="Search projects" value={query} onChange={(event) => setQuery(event.target.value)} /></label>
    {!board && <p className={styles.muted} role="status">Reading projects…</p>}
    {board && shown.length === 0 && <p className={styles.muted}>{rows.length ? "No project matches." : "No projects yet."}</p>}
    <ul className={styles.list}>{shown.map((value) => <li key={value.project.id}>
      <button type="button" className={styles.card} aria-haspopup="dialog" aria-label={`${value.project.name}: open Project Snapshot`} onClick={() => onOpenSnapshot(value.project)}>
        <span className={styles.top}><strong>{value.project.name}</strong>{value.stages.slice(0, 2).map((label) => <span key={label} className={styles.stage}>{label}</span>)}</span>
        <span className={styles.counts}>
          {value.waiting > 0 && <span data-state="waiting"><i aria-hidden="true" />{value.waiting} need you</span>}
          {value.failed > 0 && <span data-state="failed"><i aria-hidden="true" />{value.failed} failed</span>}
          {value.working > 0 && <span data-state="working"><i aria-hidden="true" />{value.working} working</span>}
          {!value.waiting && !value.failed && !value.working && <span data-state="idle"><i aria-hidden="true" />{value.goals ? `${value.goals} open ${value.goals === 1 ? "goal" : "goals"}, none running` : "No goal chats"}</span>}
        </span>
        {value.latest && <span className={styles.muted}>{value.latest.title} · {boardElapsed(value.latest.updatedAt, now) ?? "just now"} ago</span>}
      </button>
    </li>)}</ul>
  </section>;
}
