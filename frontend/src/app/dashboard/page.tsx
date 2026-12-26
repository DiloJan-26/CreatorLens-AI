import { EngineeringGate } from "@/components/EngineeringAccess";
import { CostDashboard } from "@/components/CostDashboard";

export default async function DashboardPage({searchParams}: {
  searchParams: Promise<{scope?: string | string[]; project?: string | string[]}>;
}) {
  const params = await searchParams;
  const scope = params.scope === "comparison" ? "comparison" : "account";
  const project = scope === "comparison" && typeof params.project === "string" ? params.project : undefined;
  return <EngineeringGate title="LLM Observability" icon="chart">
    <CostDashboard key={JSON.stringify([scope, project])} initialScope={scope} initialProjectId={project}/>
  </EngineeringGate>;
}
