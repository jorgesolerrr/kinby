import type { InstanceSummary, ProcessState } from "@kinby/contract"

import type { InstanceTab } from "@/lib/selection"

/** An instance's tabs, by their labels, in the order its page lists them. */
export const INSTANCE_TABS: { id: InstanceTab; label: string }[] = [
  { id: "overview", label: "Overview" },
  { id: "config", label: "Config" },
  { id: "routines", label: "Routines" },
  { id: "memory", label: "Memory" },
  { id: "stats", label: "Stats" },
]

/** What the hub runs as a container, an instance or a workbench, as it reports how it runs. */
type Contained = Pick<InstanceSummary, "intended_state" | "process" | "detail">

export type InstanceNotice = InstanceSummary["notices"][number]

const NOTICE_TITLES: Record<InstanceNotice["code"], string> = {
  revision_behind: "Behind the hub",
  hub_route_missing: "No hub route",
  mcp_server_failed: "MCP server failed",
  zero_recall: "Zero recall",
}

/**
 * What a notice the hub reports about an instance is called. A failed MCP server is named, and a
 * line's zero recall names the line when the hub named it, as its notification does.
 */
export function noticeTitle(notice: InstanceNotice): string {
  if (notice.code === "mcp_server_failed") return `MCP server ${notice.server} failed`
  if (notice.code === "zero_recall" && notice.line_id != null) {
    const { factory, workbench } = notice
    return factory != null && workbench != null
      ? `Zero recall in line "${factory}" on "${workbench}"`
      : "Zero recall in factory runs"
  }
  return NOTICE_TITLES[notice.code]
}

/**
 * What tells notices apart, as the hub does: a failed MCP server by its name as well, and a zero
 * recall by its line, or by the instance's own turns.
 */
export function noticeKey(notice: InstanceNotice): string {
  const key = `${notice.code} ${notice.message}`
  if (notice.code === "mcp_server_failed") return `${key} ${notice.server}`
  if (notice.code === "zero_recall") return `${key} ${notice.line_id ?? "turns"}`
  return key
}

/** The persona name the user gave the instance, or its manifest id when it has none. */
export function instanceName(instance: InstanceSummary): string {
  return instance.persona_name ?? instance.manifest_id
}

/** What each state `shownState` gives is called. */
export const STATES: Record<ReturnType<typeof shownState>, string> = {
  running: "Running",
  starting: "Starting",
  restarting: "Restarting",
  stopped: "Stopped",
  failed: "Failed",
  created: "Created",
  missing: "Missing",
  unavailable: "Unavailable",
}

/** What the runtime saw the instance or workbench doing when it was listed. A container in a restart loop reads as restarting. */
export function observedState(instance: Contained): ProcessState | "restarting" {
  return instance.process === "starting" && instance.detail === "restarting"
    ? "restarting"
    : instance.process
}

/**
 * What the sidebar says the instance is doing. One the user stopped reads stopped when its
 * container is down for any reason, a crash included. The process reads as observed otherwise.
 */
export function shownState(instance: Contained): ProcessState | "restarting" {
  const down = ["stopped", "failed", "created", "missing"].includes(instance.process)
  return instance.intended_state === "stopped" && down ? "stopped" : observedState(instance)
}
