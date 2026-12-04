import Link from "next/link";
import {Icon} from "./ui";

export function AssistantLinkBar() {
  return <div className="insight-assistant-link">
    <span><Icon name="chat" size={20}/> Discuss your findings, explore ideas and shape your next creation.</span>
    <Link href="/chat" className="button-primary">Ask the Assistant <Icon name="arrow" size={16}/></Link>
  </div>;
}
