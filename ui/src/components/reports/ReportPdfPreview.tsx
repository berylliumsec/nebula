import { useEffect, useState } from "react";
import { Download, ExternalLink, X } from "lucide-react";
import { ModalSurface } from "../DialogSystem";

export interface ReportPdfPreviewProps {
  /** The rendered PDF of one saved revision: the same file Export PDF downloads. */
  pdf: Blob;
  title: string;
  revision: number;
  filename: string;
  onClose: () => void;
}

/**
 * Shows the saved revision's rendered PDF inside Nebula, in the browser's own
 * PDF viewer. The preview never renders unsaved edits: it is the export.
 */
export function ReportPdfPreview({ pdf, title, revision, filename, onClose }: ReportPdfPreviewProps) {
  // Created and revoked by the same effect, so a re-run never leaves the frame on a revoked URL.
  const [url, setUrl] = useState<string>();
  useEffect(() => {
    const next = URL.createObjectURL(pdf.type === "application/pdf" ? pdf : new Blob([pdf], { type: "application/pdf" }));
    setUrl(next);
    return () => URL.revokeObjectURL(next);
  }, [pdf]);

  return <ModalSurface className="report-preview-dialog" labelledBy="report-preview-title" onClose={onClose}>
    <header>
      <div><small>Saved revision {revision} · exactly what Export PDF produces</small><h2 id="report-preview-title" title={title}>{title}</h2></div>
      {url && <a className="icon-button subtle" href={url} target="_blank" rel="noopener" aria-label="Open preview in a new tab" title="Open in a new tab"><ExternalLink size={16} /></a>}
      {url && <a className="button secondary" href={url} download={filename}><Download size={15} /> Download PDF</a>}
      <button className="icon-button subtle" type="button" aria-label="Close report preview" data-autofocus onClick={onClose}><X size={17} /></button>
    </header>
    {url ? <iframe className="report-preview-frame" title={`PDF preview of ${title}, revision ${revision}`} src={url} /> : <div className="report-preview-frame" />}
  </ModalSurface>;
}
