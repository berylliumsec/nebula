import { HeadingHelp } from "./ContextHelp";
import type { ButtonHTMLAttributes, ReactNode } from "react";
import { createPortal } from "react-dom";
import { useChrome } from "../state/ChromeContext";

/** One contract for full desktop labels and named icon-only mobile actions. */
export function PageHeaderAction({ label, icon, className = "button primary", title, ...props }: Omit<ButtonHTMLAttributes<HTMLButtonElement>, "children"> & {label: string; icon: ReactNode}) {
  return <button {...props} type={props.type ?? "button"} className={`${className} page-header-action`} aria-label={label} title={title ?? label}><span className="page-header-action-icon" aria-hidden="true">{icon}</span><span className="page-header-action-label">{label}</span></button>;
}

interface PageHeaderProps {
  eyebrow?: string;
  title: string;
  description?: string;
  status?: string;
  actions?: ReactNode;
  trailingActions?: ReactNode;
  showIntroduction?: boolean;
}

export function PageHeader({ eyebrow, title, description, status, actions, trailingActions, showIntroduction = true }: PageHeaderProps) {
  const { toolbarHost, trailingToolbarHost } = useChrome();
  return (
    <>
    {showIntroduction && <header className="page-header">
      <div>
        {eyebrow && <span className="eyebrow">{eyebrow}</span>}
        {description
          ? <HeadingHelp key={title} heading={<h1>{title}</h1>} label={`About ${title}`}><p>{description}</p></HeadingHelp>
          : <h1>{title}</h1>}
        {status && <p>{status}</p>}
      </div>
      {!toolbarHost && (actions || trailingActions) && <div className="page-actions">{actions}{trailingActions}</div>}
    </header>}
    {actions && toolbarHost && createPortal(<div className="page-actions toolbar-page-actions">{actions}</div>, toolbarHost)}
    {trailingActions && (trailingToolbarHost || toolbarHost) && createPortal(<div className="page-actions toolbar-page-actions">{trailingActions}</div>, trailingToolbarHost || toolbarHost!)}
    </>
  );
}
