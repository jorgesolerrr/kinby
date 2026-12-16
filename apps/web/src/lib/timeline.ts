import type {
  ErrorCode,
  Event,
  GateDecider,
  GateOutcome,
  JsonValue,
  MessageStatus,
  PageWrite,
  StreamUpdate,
  TurnStarted,
  TurnVerdict,
  ViewChange,
} from "@kinby/contract"

/** A thread's turns as the transcript shows them, projected from its events in order. */
export interface Timeline {
  /** The sequence of the last event projected. A subscription asks for what comes after it. */
  sequence: number
  turns: TurnBlock[]
  /** The input tokens of the thread's latest model call. None before its first one. */
  contextSize?: number
  /** The model of that call, whose window the context size fills. */
  contextModel?: string
}

export const EMPTY_TIMELINE: Timeline = { sequence: 0, turns: [] }

/** One turn: who started it and when, the request, then its steps in order. */
export interface TurnBlock {
  turnId: string
  startedBy:
    | { kind: "user" }
    | { kind: "routine"; name: string }
    | { kind: "factory-run"; factory: string; step: string }
    | { kind: "home-instance" }
    | { kind: "reminder" }
    /** No turn: kinby raised a notification outside one, and the block holds only that. */
    | { kind: "kinby" }
  startedAt: string
  /** The day it started, `YYYY-MM-DD` in the browser's time zone. */
  startedOn: string
  request: string
  /** The skills the request references. */
  skills: string[]
  /** The paths of the files the user gave the request. */
  uploads: string[]
  steps: Step[]
  /** The approval the turn is parked on, until the turn moves on. */
  approval?: ParkedApproval
  /** The takeover the turn is parked on, until the turn moves on. */
  takeover?: ParkedTakeover
  /** How the turn closed. A running turn has none yet. */
  end?: TurnEnd
  /** What the turn's recap left in memory. It runs after the turn, so it can report late or never. */
  recap?: Recap
  /** The user's latest verdict on the turn. A turn nobody rated has none. */
  rating?: TurnVerdict
  /** The largest context size of the turn's model calls. None before its first one. */
  largestContext?: number
  /** Whether the user compacted the thread after the turn closed, which marks it. */
  compactedAfter?: boolean
}

/** An approval the user has not answered, and the tool call it asks about. */
export interface ParkedApproval {
  approvalId: string
  callId: string
  name: string
  arguments: Record<string, JsonValue>
  rule: string
  /** What the approval shows beside the arguments, when the tool says more about its call. */
  preview?: string
  /** The page a call that writes one would draw, shown in place of the arguments. */
  pageWrite?: PageWrite
}

/** A takeover the user has not finished: why the agent handed them the browser. */
export interface ParkedTakeover {
  takeoverId: string
  reason: string
  /** The site of the page the turn last opened in the browser, when it opened one. */
  site?: string
}

type Step = TextStep | ToolStep | NotificationStep | ViewStep | CompactionStep

export interface TextStep {
  kind: "text"
  text: string
  /** The message it shows. Text from historical deltas has none (ADR 0141). */
  messageId?: string
  /** How the message ended, or `draft` while it streams. */
  status?: MessageStatus | "draft"
}

export interface ToolStep {
  kind: "tool"
  callId: string
  name: string
  arguments: Record<string, JsonValue>
  /** How the gate decided the call, and the user's reason for a denial. An undecided call has none yet. */
  gate?: { action: GateOutcome; decidedBy: GateDecider; rule: string; reason?: string | null }
  /** What the call returned: its output, whether it failed, and how long it ran when the result says. */
  result?: { output: string; error: boolean; durationMs?: number }
  /** The calls a run_code call's script made, in order. */
  calls?: ToolStep[]
}

/** A notification the turn raised on the instance's hub route. */
export interface NotificationStep {
  kind: "notification"
  /** The sequence of its `notification.raised` event, which the hub's answer names. */
  raised: number
  title: string
  text: string
  options: string[]
  /** The hub's answer: the notification it sends, or why it refused it. None while it is pending. */
  hub?: { kind: "accepted"; notificationId: string } | { kind: "refused"; reason: string }
  /**
   * The approval it asks the user to answer: the call it gates, and how it settled, by the gate's
   * decision on the call or by the turn ending first. Unsettled while the turn is parked on it.
   */
  approval?: { callId: string; settled?: ApprovalSettled }
}

/** A view the turn wrote. */
export interface ViewStep {
  kind: "view"
  view: string
  title: string
  change: ViewChange
}

/** How an approval settled: by the gate's decision on its call, or by the turn ending first. */
type ApprovalSettled = Exclude<GateOutcome, "ask"> | "ended"

/** The thread compacted on its own while the turn ran. */
interface CompactionStep {
  kind: "compaction"
}

export type TurnEnd =
  /** A done turn's cost is that of its own model calls, and it has none when nothing priced them. */
  | { kind: "done"; cost?: number; durationMs: number }
  | { kind: "failed"; code: ErrorCode; message: string }
  | { kind: "stopped" }

export type Recap =
  | { kind: "episode"; node: string }
  | { kind: "none" }
  | { kind: "failed"; message: string }

/** The timeline with one more of the thread's events on it. */
export function project(timeline: Timeline, event: Event): Timeline {
  const { payload } = event
  if (payload.type === "turn.started") {
    const turn: TurnBlock = {
      turnId: event.turn_id,
      startedBy: startedBy(payload.origin),
      startedAt: event.timestamp,
      startedOn: localDay(event.timestamp),
      request: payload.message,
      skills: payload.skills ?? [],
      uploads: payload.uploads ?? [],
      steps: [],
    }
    return { ...timeline, sequence: event.sequence, turns: [...timeline.turns, turn] }
  }
  // kinby raises some notifications outside any turn, as for a refused reminder, so one opens a
  // block of its own for them to land on.
  if (
    payload.type === "notification.raised" &&
    !timeline.turns.some((turn) => turn.turnId === event.turn_id)
  ) {
    const notice: TurnBlock = {
      turnId: event.turn_id,
      startedBy: { kind: "kinby" },
      startedAt: event.timestamp,
      startedOn: localDay(event.timestamp),
      request: "",
      skills: [],
      uploads: [],
      steps: [],
    }
    return project({ ...timeline, turns: [...timeline.turns, notice] }, event)
  }
  // A call after the turn closed is its recap's or a compaction's, which sent no turn's context.
  const running = timeline.turns.some(
    (turn) => turn.turnId === event.turn_id && turn.end === undefined,
  )
  if (payload.type === "model.completed" && !running) {
    return { ...timeline, sequence: event.sequence }
  }
  // The thread's title is no step of the turn it lands on, so a parked turn stays parked.
  if (payload.type === "thread.titled") return { ...timeline, sequence: event.sequence }
  return {
    ...timeline,
    sequence: event.sequence,
    turns: timeline.turns.map((turn) =>
      turn.turnId === event.turn_id ? projectTurn(turn, event) : turn,
    ),
    ...(payload.type === "model.completed" && {
      contextSize: payload.input_tokens,
      contextModel: payload.model,
    }),
    ...(payload.type === "thread.compacted" && { contextSize: undefined }),
  }
}

/** The timeline with a Stream update grown into the draft of the turn that is running. */
export function projectDraft(timeline: Timeline, update: StreamUpdate): Timeline {
  // An update names no turn, and only one turn runs on a thread at a time.
  const running = timeline.turns.findLast(
    (turn) => turn.end === undefined && turn.startedBy.kind !== "kinby",
  )
  if (running === undefined) return timeline
  const drafted = running.steps.some(
    (step) => step.kind === "text" && step.messageId === update.message_id,
  )
  const steps: Step[] = drafted
    ? running.steps.map((step) =>
        step.kind === "text" && step.messageId === update.message_id
          ? { ...step, text: step.text + update.text }
          : step,
      )
    : [
        ...running.steps,
        { kind: "text", text: update.text, messageId: update.message_id, status: "draft" },
      ]
  return {
    ...timeline,
    turns: timeline.turns.map((turn) => (turn === running ? { ...running, steps } : turn)),
  }
}

/** The timeline without its live drafts, which a new subscription sends whole again. */
export function withoutDrafts(timeline: Timeline): Timeline {
  return {
    ...timeline,
    turns: timeline.turns.map((turn) => ({
      ...turn,
      steps: turn.steps.filter((step) => step.kind !== "text" || step.status !== "draft"),
    })),
  }
}

function projectTurn(previous: TurnBlock, { payload, sequence, timestamp }: Event): TurnBlock {
  // Answering an approval or finishing a takeover appends nothing, so the turn's next event is
  // what ends the wait. The notifications recorded while it waits leave it standing.
  const turn = payload.type.startsWith("notification.")
    ? previous
    : { ...previous, approval: undefined, takeover: undefined }
  switch (payload.type) {
    case "message.delta": {
      if (payload.text === "") return turn
      const last = turn.steps.at(-1)
      return last?.kind === "text" && last.messageId === undefined
        ? {
            ...turn,
            steps: [...turn.steps.slice(0, -1), { ...last, text: last.text + payload.text }],
          }
        : { ...turn, steps: [...turn.steps, { kind: "text", text: payload.text }] }
    }
    case "message.completed": {
      const { message_id: messageId, text, status } = payload
      const message: Step[] = text === "" ? [] : [{ kind: "text", text, messageId, status }]
      const draft = turn.steps.findIndex(
        (step) => step.kind === "text" && step.messageId === messageId,
      )
      return {
        ...turn,
        steps:
          draft === -1 ? [...turn.steps, ...message] : turn.steps.toSpliced(draft, 1, ...message),
      }
    }
    case "tool.call": {
      const call: ToolStep = {
        kind: "tool",
        callId: payload.call_id,
        name: payload.name,
        arguments: payload.arguments,
      }
      return payload.script_call_id == null
        ? { ...turn, steps: [...turn.steps, call] }
        : updateTool(turn, payload.script_call_id, (script) => ({
            ...script,
            calls: [...(script.calls ?? []), call],
          }))
    }
    case "approval.requested": {
      // The request names no call, so it is the undecided call it repeats the name and arguments of.
      const asked = JSON.stringify(payload.arguments)
      const call = turn.steps.find(
        (step): step is ToolStep =>
          step.kind === "tool" &&
          step.gate === undefined &&
          step.name === payload.name &&
          JSON.stringify(step.arguments) === asked,
      )
      if (call === undefined) return turn
      const approval = {
        approvalId: payload.approval_id,
        callId: call.callId,
        name: payload.name,
        arguments: payload.arguments,
        rule: payload.rule,
        ...(payload.preview != null && { preview: payload.preview }),
        ...(payload.page_write != null && { pageWrite: payload.page_write }),
      }
      return { ...turn, approval }
    }
    case "takeover.requested": {
      const site = openedSite(turn)
      const takeover = {
        takeoverId: payload.takeover_id,
        reason: payload.reason,
        ...(site !== undefined && { site }),
      }
      return { ...turn, takeover }
    }
    case "tool.gated": {
      const gated = updateTool(turn, payload.call_id, (step) => ({
        ...step,
        gate: {
          action: payload.action,
          decidedBy: payload.decided_by,
          rule: payload.rule,
          reason: payload.reason,
        },
      }))
      // Only a script's call is gated as ask, and it raises no approval.
      return payload.action === "ask"
        ? gated
        : settleApprovals(gated, payload.action, payload.call_id)
    }
    case "tool.result":
      return updateTool(turn, payload.call_id, (step) => ({
        ...step,
        result: {
          output: payload.output,
          error: payload.error,
          ...(payload.duration_ms != null && { durationMs: payload.duration_ms }),
        },
      }))
    case "notification.raised": {
      const { title, text, options = [] } = payload
      const parked = turn.approval
      const approval =
        parked !== undefined && payload.approval?.request.approval_id === parked.approvalId
          ? { callId: parked.callId }
          : undefined
      return {
        ...turn,
        steps: [
          ...turn.steps,
          { kind: "notification", raised: sequence, title, text, options, approval },
        ],
      }
    }
    case "notification.accepted":
      return updateNotification(turn, payload.raised, {
        kind: "accepted",
        notificationId: payload.notification_id,
      })
    case "notification.refused":
      return updateNotification(turn, payload.raised, { kind: "refused", reason: payload.reason })
    case "model.completed":
      return { ...turn, largestContext: Math.max(turn.largestContext ?? 0, payload.input_tokens) }
    case "view.changed": {
      const { view, title, change } = payload
      return { ...turn, steps: [...turn.steps, { kind: "view", view, title, change }] }
    }
    case "turn.completed":
      return settleApprovals(
        {
          ...turn,
          end: {
            kind: "done",
            ...(payload.cost != null && { cost: payload.cost }),
            durationMs: Date.parse(timestamp) - Date.parse(turn.startedAt),
          },
        },
        "ended",
      )
    case "turn.failed":
      return settleApprovals(
        { ...turn, end: { kind: "failed", code: payload.code, message: payload.message } },
        "ended",
      )
    case "turn.interrupted":
      return settleApprovals({ ...turn, end: { kind: "stopped" } }, "ended")
    case "memory.recapped":
      return {
        ...turn,
        recap: payload.node === null ? { kind: "none" } : { kind: "episode", node: payload.node },
      }
    case "turn.rated":
      return { ...turn, rating: payload.verdict }
    case "thread.compacted":
      return turn.end === undefined
        ? { ...turn, steps: [...turn.steps, { kind: "compaction" }] }
        : { ...turn, compactedAfter: true }
    case "warning":
      return payload.sources.includes("recap")
        ? { ...turn, recap: { kind: "failed", message: payload.message } }
        : turn
    default:
      return turn
  }
}

/** The host of the page the turn last opened in the browser, without its `www.`. */
function openedSite({ steps }: TurnBlock): string | undefined {
  const opened = steps.findLast(
    (step): step is ToolStep => step.kind === "tool" && step.name === "browser_open",
  )
  const url = opened?.arguments.url
  if (typeof url !== "string") return undefined
  try {
    return new URL(url).hostname.replace(/^www\./, "")
  } catch {
    return undefined
  }
}

/** The turn with the call `callId` updated, whether the model or a script made it. */
function updateTool(
  turn: TurnBlock,
  callId: string,
  update: (step: ToolStep) => ToolStep,
): TurnBlock {
  const updated = (step: ToolStep): ToolStep =>
    step.callId === callId
      ? update(step)
      : step.calls === undefined
        ? step
        : { ...step, calls: step.calls.map(updated) }
  return {
    ...turn,
    steps: turn.steps.map((step) => (step.kind === "tool" ? updated(step) : step)),
  }
}

function updateNotification(
  turn: TurnBlock,
  raised: number,
  hub: NotificationStep["hub"],
): TurnBlock {
  return {
    ...turn,
    steps: turn.steps.map((step) =>
      step.kind === "notification" && step.raised === raised ? { ...step, hub } : step,
    ),
  }
}

/** The turn with each unsettled approval notification settled, or only the one on `callId`. */
function settleApprovals(turn: TurnBlock, settled: ApprovalSettled, callId?: string): TurnBlock {
  return {
    ...turn,
    steps: turn.steps.map((step) =>
      step.kind === "notification" &&
      step.approval !== undefined &&
      step.approval.settled === undefined &&
      (callId === undefined || step.approval.callId === callId)
        ? { ...step, approval: { ...step.approval, settled } }
        : step,
    ),
  }
}

/** The day `timestamp` falls on, `YYYY-MM-DD` in the browser's time zone. */
export function localDay(timestamp: string): string {
  const date = new Date(timestamp)
  const month = String(date.getMonth() + 1).padStart(2, "0")
  const day = String(date.getDate()).padStart(2, "0")
  return `${date.getFullYear()}-${month}-${day}`
}

function startedBy(origin: TurnStarted["origin"]): TurnBlock["startedBy"] {
  switch (origin?.kind) {
    case "routine":
      return { kind: "routine", name: origin.name }
    case "factory-run":
      return { kind: "factory-run", factory: origin.factory, step: origin.step }
    case "home-instance":
      return { kind: "home-instance" }
    case "reminder":
      return { kind: "reminder" }
    default:
      return { kind: "user" }
  }
}

/** The first text argument. Tools take the thing they act on first: the path, the command, the pattern. */
export function mainArgument(args: Record<string, JsonValue>): string | undefined {
  return Object.values(args).find((value): value is string => typeof value === "string")
}

/** Why a call with gate rule `rule` asks, in words, or nothing for a rule the web app doesn't know. */
export function ruleInWords(rule: string, name: string): string | undefined {
  const tool = /^tools\.(.+)$/.exec(rule)?.[1]
  if (tool !== undefined) return `${tool} has its own rule in Permissions: Ask`
  if (/^bash\.ask\[\d+\]$/.test(rule)) return "The command matches an ask pattern in Permissions"
  switch (rule) {
    case "mode.ask.write":
      return `${name} writes, and writes ask in Ask mode`
    case "mode.auto.write":
      return "In Auto mode, writes outside the workspace ask"
    case "mode.auto.protected_path":
      return "In Auto mode, writes to git hooks, CI workflows and agent config ask"
    case "hub.write":
      return `${name} changes the hub, so it always asks`
    case "authored.write":
      return `${name} is an authored tool, so it asks as a write`
    case "web.unseen_url":
      return "This URL isn't in the thread yet, so opening it asks"
    default:
      return undefined
  }
}

/** A fact a `remember` call wrote, read from the call's arguments and its result. */
export interface RememberedFact {
  node: string
  text: string
  standing: boolean
  /** The text of the fact it replaced. */
  replaced?: string
}

/** The fact a `remember` call wrote, once it ran and returned without an error. */
export function rememberedFact({
  name,
  arguments: args,
  result,
}: ToolStep): RememberedFact | undefined {
  if (name !== "remember" || result === undefined || result.error) return undefined
  return { text: typeof args.body === "string" ? args.body : "", ...written(result.output) }
}

/**
 * The fact a result names: its id, whether it is standing, and the text of the fact it replaced.
 * An older instance's result is the id alone.
 */
function written(output: string): Omit<RememberedFact, "text"> {
  let parsed: unknown
  try {
    parsed = JSON.parse(output)
  } catch {
    return { node: output.trim(), standing: false }
  }
  if (!isRecord(parsed) || typeof parsed.node !== "string") {
    return { node: output.trim(), standing: false }
  }
  const replaced = isRecord(parsed.replaced) ? parsed.replaced.body : undefined
  return {
    node: parsed.node,
    standing: parsed.standing === true,
    ...(typeof replaced === "string" && { replaced }),
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}
