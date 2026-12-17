import type {
  Client,
  FactoryRunTranscript,
  JsonValue,
  MessageStatus,
  StepId,
} from "@kinby/contract"

import { mainArgument } from "@/lib/timeline"

type Streamed = { [k: string]: JsonValue }

/** One line of an attempt's transcript, whichever engine made it. */
export type Entry =
  /** What the agent said, and how a kinby message that did not complete ended. */
  | { kind: "say"; text: string; status?: Exclude<MessageStatus, "completed"> }
  | { kind: "tool"; name: string; text: string }
  | { kind: "command"; text: string; exit: number | null }
  /** An event too large for the hub to hand over, by its size in bytes. */
  | { kind: "cut"; bytes: number }

/** Read every page of one attempt's transcript from the run's workbench, as its entries. */
export async function readTranscript(
  caller: Pick<Client, "call">,
  runId: string,
  step: StepId,
  attempt: number,
): Promise<Entry[]> {
  const events: Streamed[] = []
  let cursor: number | null = 0
  while (cursor !== null) {
    const page: FactoryRunTranscript = await caller.call("factory.run.transcript", {
      run_id: runId,
      step,
      attempt,
      cursor,
    })
    events.push(...page.events)
    cursor = page.cursor
  }
  return entries(events)
}

/**
 * An attempt's transcript as what its agent said and did, in order: a kinby turn's events, from
 * the turn's start or from the answer that resumed it, or a coding client's stream, Claude Code's,
 * Codex's or agy's. Anything else shows nothing.
 */
export function entries(events: Streamed[]): Entry[] {
  const read: Entry[] = []
  // The agy step the last entry came from.
  let lastStep: unknown
  for (const event of events) {
    const last = read.at(-1)
    const said = isObject(event.payload) ? kinby(event.payload) : streamed(event)
    const step = isObject(event.step_update) ? event.step_update.step_index : undefined
    // A kinby turn's historical deltas and agy each step's answer stream in pieces, so a piece
    // joins the text before it. A kinby message comes whole.
    const piece =
      (isObject(event.payload) && event.payload.type === "message.delta") ||
      (step !== undefined && step === lastStep)
    if (piece && said[0]?.kind === "say" && last?.kind === "say") {
      read[read.length - 1] = { kind: "say", text: last.text + said[0].text }
    } else {
      read.push(...said)
    }
    if (said.length > 0) lastStep = step
  }
  return read
}

function kinby(payload: Streamed): Entry[] {
  switch (payload.type) {
    case "message.delta":
      return [{ kind: "say", text: text(payload.text) }]
    case "message.completed": {
      if (text(payload.text) === "") return []
      const status = payload.status
      return [
        {
          kind: "say",
          text: text(payload.text),
          ...((status === "interrupted" || status === "failed") && { status }),
        },
      ]
    }
    case "tool.call": {
      const args = isObject(payload.arguments) ? payload.arguments : {}
      return [{ kind: "tool", name: text(payload.name), text: mainArgument(args) ?? "" }]
    }
    default:
      return []
  }
}

function streamed(event: Streamed): Entry[] {
  if (event.type === "cut" && typeof event.bytes === "number") {
    return [{ kind: "cut", bytes: event.bytes }]
  }
  if (event.type === "assistant") return claude(event)
  if (event.type === "item.completed" && isObject(event.item)) return codex(event.item)
  if (event.event === "step_update" && isObject(event.step_update)) return agy(event.step_update)
  return []
}

function claude(event: Streamed): Entry[] {
  const message = isObject(event.message) ? event.message : {}
  const content = Array.isArray(message.content) ? message.content : []
  return content.filter(isObject).flatMap((block): Entry[] => {
    if (block.type === "text" && typeof block.text === "string") {
      return [{ kind: "say", text: block.text }]
    }
    if (block.type === "tool_use" && typeof block.name === "string") {
      const input = isObject(block.input) ? block.input : {}
      return [{ kind: "tool", name: block.name, text: mainArgument(input) ?? "" }]
    }
    return []
  })
}

function codex(item: Streamed): Entry[] {
  switch (item.type) {
    case "agent_message":
      return typeof item.text === "string" ? [{ kind: "say", text: item.text }] : []
    case "command_execution":
      return [
        {
          kind: "command",
          text: text(item.command),
          exit: typeof item.exit_code === "number" ? item.exit_code : null,
        },
      ]
    case "file_change": {
      const changes = Array.isArray(item.changes) ? item.changes.filter(isObject) : []
      return [
        { kind: "tool", name: "edit", text: changes.map(({ path }) => text(path)).join(", ") },
      ]
    }
    case "mcp_tool_call":
      return [{ kind: "tool", name: text(item.tool), text: text(item.server) }]
    default:
      return []
  }
}

/** An agy step's update: a piece of its answer, or a tool once it has finished. */
function agy(update: Streamed): Entry[] {
  if (update.step_type === "agent_response" && typeof update.text_delta === "string") {
    return [{ kind: "say", text: update.text_delta }]
  }
  const tool = update.tool_info
  if (update.step_type !== "tool" || update.state === "ACTIVE" || !isObject(tool)) return []
  const parameters = isObject(tool.parameters) ? tool.parameters : {}
  // agy reports no exit code for a command.
  if (tool.name === "run_command") {
    return [{ kind: "command", text: text(parameters.CommandLine), exit: null }]
  }
  return [{ kind: "tool", name: text(tool.name), text: mainArgument(parameters) ?? "" }]
}

function text(value: unknown): string {
  return typeof value === "string" ? value : ""
}

function isObject(value: unknown): value is Streamed {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}
