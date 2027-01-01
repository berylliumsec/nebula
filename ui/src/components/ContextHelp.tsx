import { ChevronRight, Info } from "lucide-react";
import { useId, useState, type ReactNode } from "react";

export function ContextHelp({ label, children }: { label: string; children: ReactNode }) {
  return <details className="context-help">
    <summary><ChevronRight size={15} aria-hidden="true" />{label}</summary>
    <div>{children}</div>
  </details>;
}

export function HeadingHelp({ heading, label, children }: { heading: ReactNode; label: string; children: ReactNode }) {
  const [expanded, setExpanded] = useState(false);
  const id = useId();
  return <>
    <div className="heading-help">
      {heading}
      <button type="button" className="icon-button subtle" title={label} aria-label={label}
        aria-expanded={expanded} aria-controls={id} onClick={() => setExpanded(!expanded)}>
        <Info size={17} aria-hidden="true" />
      </button>
    </div>
    <div className="heading-description" id={id} hidden={!expanded}>{children}</div>
  </>;
}
