import Link from "next/link";
import {Icon} from "./ui";

export function AssistantLinkBar({projectId}: {projectId: string}) {
  return <div className="insight-assistant-link">
    <span><Icon name="chat" size={20}/> Discuss your findings, explore ideas and shape your next creation.</span>
    <Link href={`/chat?${new URLSearchParams({project:projectId})}`} className="button-primary">Ask the Assistant <Icon name="arrow" size={16}/></Link>
  </div>;
}
