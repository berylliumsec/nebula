import { useCallback } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { ReportWorkspace } from "../components/reports/ReportWorkspace";
import { resourcePath } from "../resourceRoutes";
import { butlerModePath } from "../state/ButlerPanelBridge";
import { useWorkspace } from "../state/WorkspaceContext";

/** The project's Reports page: the shared report workspace at its own route. */
export function ReportsPage() {
  const { resourceId } = useParams();
  const { engagement } = useWorkspace();
  const projectId = engagement?.id;
  const routeFor = useCallback((reportId?: string) => resourcePath(projectId, "report", reportId), [projectId]);
  const navigate = useNavigate();
  // A report's Butler thread opens in Butler mode, which shows Butler threads.
  const openThread = useCallback((threadId: string) => {
    navigate(`${butlerModePath(projectId)}${projectId ? "&" : "?"}thread=${encodeURIComponent(threadId)}&tab=threads`);
  }, [navigate, projectId]);
  return <ReportWorkspace resourceId={resourceId} routeFor={routeFor} onOpenThread={openThread} />;
}
