/** Report section text carries this selection source kind; its id is "<reportId>:<sectionKey>". */
export const REPORT_SELECTION_KIND = "report_section";

/** Fired when the operator asks Butler to change selected report text. */
export const REPORT_SELECTION_EVENT = "nebula:report-selection-change";

export interface ReportSelectionRequest {
  sourceId: string;
  text: string;
  truncated: boolean;
}

export function reportSelectionId(reportId: string, sectionKey: string): string {
  return `${reportId}:${sectionKey}`;
}

export function parseReportSelectionId(sourceId: string): { reportId: string; sectionKey: string } | undefined {
  const index = sourceId.lastIndexOf(":");
  if (index <= 0 || index === sourceId.length - 1) return undefined;
  return { reportId: sourceId.slice(0, index), sectionKey: sourceId.slice(index + 1) };
}
