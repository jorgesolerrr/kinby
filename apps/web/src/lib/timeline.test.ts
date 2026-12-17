import type { Event, NotificationRaised } from "@kinby/contract"
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest"

import {
  EMPTY_TIMELINE,
  project,
  projectDraft,
  ruleInWords,
  type Timeline,
  withoutDrafts,
} from "@/lib/timeline"

type Payload = Event["payload"]

/** Project a thread's events, numbered from 1 and a second apart, onto an empty timeline. */
function replay(...turns: [turnId: string, ...payloads: Payload[]][]): Timeline {
  const events = turns.flatMap(([turnId, ...payloads]) =>
    payloads.map((payload) => ({ turn_id: turnId, payload })),
  )
  return events
    .map(({ turn_id, payload }, index): Event => ({
      sequence: index + 1,
      thread_id: "t1",
      turn_id,
      timestamp: `2026-09-28T10:00:${String(index).padStart(2, "0")}Z`,
      payload,
    }))
    .reduce(project, EMPTY_TIMELINE)
}

const started = (message: string): Payload => ({
  type: "turn.started",
  message,
  model: "claude",
  origin: { kind: "user" },
})

describe("a thread's timeline", () => {
  // The browser's time zone, four hours behind UTC in the autumn.
  beforeAll(() => vi.stubEnv("TZ", "America/New_York"))
  afterAll(() => vi.unstubAllEnvs())

  it("shows a completed turn as its request, its text and tool steps in order, and done with its cost and how long it took", () => {
    const timeline = replay([
      "turn-1",
      started("Fix the runtime"),
      { type: "message.delta", text: "Let me look " },
      { type: "message.delta", text: "first." },
      { type: "tool.call", call_id: "c1", name: "read", arguments: { path: "runtime.py" } },
      {
        type: "tool.gated",
        call_id: "c1",
        name: "read",
        action: "allow",
        decided_by: "policy",
        rule: "reads are allowed",
      },
      {
        type: "tool.result",
        call_id: "c1",
        name: "read",
        output: "…",
        error: false,
        duration_ms: 38,
      },
      { type: "message.delta", text: "Done." },
      {
        type: "model.completed",
        model: "claude",
        input_tokens: 90,
        output_tokens: 10,
        duration_ms: 900,
      },
      { type: "turn.completed", input_tokens: 1_200, output_tokens: 300, cost: 0.042 },
    ])

    expect(timeline).toEqual({
      sequence: 9,
      contextSize: 90,
      contextModel: "claude",
      turns: [
        {
          turnId: "turn-1",
          startedBy: { kind: "user" },
          startedAt: "2026-09-28T10:00:00Z",
          startedOn: "2026-09-28",
          request: "Fix the runtime",
          skills: [],
          uploads: [],
          steps: [
            { kind: "text", text: "Let me look first." },
            {
              kind: "tool",
              callId: "c1",
              name: "read",
              arguments: { path: "runtime.py" },
              gate: { action: "allow", decidedBy: "policy", rule: "reads are allowed" },
              result: { output: "…", error: false, durationMs: 38 },
            },
            { kind: "text", text: "Done." },
          ],
          largestContext: 90,
          end: { kind: "done", cost: 0.042, durationMs: 8_000 },
        },
      ],
    })
  })

  it("keeps a call's output and marks it failed when its result is an error, though the result has no duration", () => {
    const [turn] = replay([
      "turn-1",
      started("List the routines"),
      { type: "tool.call", call_id: "c1", name: "hub_read", arguments: { path: "routine.list" } },
      {
        type: "tool.result",
        call_id: "c1",
        name: "hub_read",
        output: 'Tool "hub_read" is not available in this turn.',
        error: true,
        duration_ms: null,
      },
    ]).turns

    expect(turn?.steps).toEqual([
      {
        kind: "tool",
        callId: "c1",
        name: "hub_read",
        arguments: { path: "routine.list" },
        result: { output: 'Tool "hub_read" is not available in this turn.', error: true },
      },
    ])
  })

  it("ends a failed turn with the code and message", () => {
    const [turn] = replay([
      "turn-1",
      started("Deploy it"),
      { type: "turn.failed", code: "BUDGET_EXCEEDED", message: "The steps budget ran out." },
    ]).turns

    expect(turn?.end).toEqual({
      kind: "failed",
      code: "BUDGET_EXCEEDED",
      message: "The steps budget ran out.",
    })
  })

  it("ends an interrupted turn as stopped", () => {
    const [turn] = replay([
      "turn-1",
      started("Deploy it"),
      { type: "message.delta", text: "Starting" },
      { type: "turn.interrupted" },
    ]).turns

    expect(turn?.end).toEqual({ kind: "stopped" })
  })

  it("shows each notification the turn raised, with the hub's answer to it", () => {
    const raised = (title: string, options: NotificationRaised["options"]): Payload => ({
      type: "notification.raised",
      source: "nightly-digest",
      title,
      text: "Three need an answer.",
      options,
    })
    const [turn] = replay([
      "turn-1",
      started("Sort the inbox"),
      raised("Inbox sorted", ["Archive them", "Leave them"]),
      raised("Second one", []),
      raised("Third one", []),
      { type: "notification.accepted", raised: 2, notification_id: "n1" },
      { type: "notification.refused", raised: 3, reason: "The daily cap is reached." },
    ]).turns

    expect(turn?.steps).toEqual([
      {
        kind: "notification",
        raised: 2,
        title: "Inbox sorted",
        text: "Three need an answer.",
        options: ["Archive them", "Leave them"],
        hub: { kind: "accepted", notificationId: "n1" },
      },
      {
        kind: "notification",
        raised: 3,
        title: "Second one",
        text: "Three need an answer.",
        options: [],
        hub: { kind: "refused", reason: "The daily cap is reached." },
      },
      {
        kind: "notification",
        raised: 4,
        title: "Third one",
        text: "Three need an answer.",
        options: [],
      },
    ])
  })

  it("shows a notification kinby raised outside any turn in a block of its own", () => {
    const timeline = replay(
      [
        "turn-1",
        started("Check the deploy"),
        { type: "turn.completed", input_tokens: 10, output_tokens: 5 },
      ],
      [
        "notice-1",
        {
          type: "notification.raised",
          source: "Deploy",
          title: "Reminder not fired",
          text: "The daily budget is spent.",
        },
        { type: "notification.accepted", raised: 3, notification_id: "n1" },
      ],
    )

    expect(timeline.turns).toHaveLength(2)
    expect(timeline.turns[1]).toMatchObject({
      turnId: "notice-1",
      startedBy: { kind: "kinby" },
      request: "",
      steps: [
        {
          kind: "notification",
          raised: 3,
          title: "Reminder not fired",
          text: "The daily budget is spent.",
          options: [],
          hub: { kind: "accepted", notificationId: "n1" },
        },
      ],
    })
    expect(timeline.turns[1]?.end).toBeUndefined()
  })

  it("names the routine that started a turn", () => {
    const [turn] = replay([
      "turn-1",
      {
        type: "turn.started",
        message: "Summarize the night's email",
        model: "claude",
        origin: { kind: "routine", name: "nightly-digest", trigger: "scheduled" },
      },
    ]).turns

    expect(turn?.startedBy).toEqual({ kind: "routine", name: "nightly-digest" })
    expect(turn?.request).toBe("Summarize the night's email")
  })

  it("names the factory and step that started a turn", () => {
    const [turn] = replay([
      "turn-1",
      {
        type: "turn.started",
        message: "Review the branch.",
        model: "claude",
        origin: { kind: "factory-run", factory: "software", run_id: "run-1", step: "review" },
      },
    ]).turns

    expect(turn?.startedBy).toEqual({ kind: "factory-run", factory: "software", step: "review" })
  })

  it("takes the thread's context size and its model from its latest model call, as each one lands", () => {
    const called = (inputTokens: number, model = "claude"): Payload => ({
      type: "model.completed",
      model,
      input_tokens: inputTokens,
      output_tokens: 50,
      duration_ms: 900,
    })
    const finished: [string, ...Payload[]] = [
      "turn-1",
      started("Fix the runtime"),
      called(12_000),
      called(14_500),
      { type: "turn.completed", input_tokens: 26_500, output_tokens: 100 },
    ]

    const running = replay(finished, ["turn-2", started("Now the tests"), called(15_200, "gpt")])

    expect(replay(finished)).toMatchObject({ contextSize: 14_500, contextModel: "claude" })
    expect(running).toMatchObject({ contextSize: 15_200, contextModel: "gpt" })
  })

  it("keeps the largest context size of a turn's model calls, and no cost when nothing priced it", () => {
    const call = (inputTokens: number): Payload => ({
      type: "model.completed",
      model: "claude",
      input_tokens: inputTokens,
      output_tokens: 50,
      duration_ms: 900,
    })
    const [turn] = replay([
      "turn-1",
      started("Fix the runtime"),
      call(38_000),
      call(41_000),
      call(12_000),
      { type: "turn.completed", input_tokens: 91_000, output_tokens: 150, cost: null },
    ]).turns

    expect(turn?.largestContext).toBe(41_000)
    expect(turn?.end).toEqual({ kind: "done", durationMs: 4_000 })
  })

  describe("a compaction", () => {
    const called = (inputTokens: number): Payload => ({
      type: "model.completed",
      model: "claude",
      input_tokens: inputTokens,
      output_tokens: 50,
      duration_ms: 900,
    })
    const compacted: Payload = {
      type: "thread.compacted",
      summary: "Goal: fix the runtime.",
      boundary: 4,
      model: "claude",
      input_tokens: 30_000,
      output_tokens: 800,
    }
    const finished: [string, ...Payload[]] = [
      "turn-1",
      started("Fix the runtime"),
      { type: "message.delta", text: "Fixed." },
      called(120_000),
      { type: "turn.completed", input_tokens: 120_000, output_tokens: 50 },
    ]

    it("shows an automatic one as a step of its turn, with no context size until the turn's next model call", () => {
      const compacting = ["turn-2", started("Now the tests"), compacted] as const

      const timeline = replay(finished, [...compacting])
      const [first, second] = timeline.turns

      expect(first?.steps).toEqual([{ kind: "text", text: "Fixed." }])
      expect(second?.steps).toEqual([{ kind: "compaction" }])
      expect(timeline.contextSize).toBeUndefined()
      expect(replay(finished, [...compacting, called(9_000)]).contextSize).toBe(9_000)
    })

    it("marks one on demand after the turn it follows, which keeps its steps and its largest context size", () => {
      const timeline = replay([...finished, called(130_000), compacted])
      const [turn] = timeline.turns

      expect(timeline.turns).toHaveLength(1)
      expect(turn?.steps).toEqual([{ kind: "text", text: "Fixed." }])
      expect(turn?.compactedAfter).toBe(true)
      expect(turn?.largestContext).toBe(120_000)
      expect(timeline.contextSize).toBeUndefined()
    })
  })

  it("leaves the context size to the turn's own model calls, not the recap's after it closed", () => {
    const timeline = replay([
      "turn-1",
      started("Fix the runtime"),
      {
        type: "model.completed",
        model: "claude",
        input_tokens: 41_000,
        output_tokens: 50,
        duration_ms: 900,
      },
      { type: "turn.completed", input_tokens: 41_000, output_tokens: 50 },
      {
        type: "model.completed",
        model: "claude",
        input_tokens: 3_000,
        output_tokens: 200,
        duration_ms: 900,
      },
    ])

    expect(timeline.contextSize).toBe(41_000)
    expect(timeline.turns[0]?.largestContext).toBe(41_000)
  })

  it("has no context size before the thread's first model call", () => {
    const timeline = replay(["turn-1", started("Fix the runtime")])

    expect(timeline.contextSize).toBeUndefined()
    expect(timeline.contextModel).toBeUndefined()
  })

  it("starts each turn on its day in the browser's time zone, though both share a UTC date", () => {
    const [before, after] = [
      ["turn-1", "2026-09-29T03:59:00Z"],
      ["turn-2", "2026-09-29T04:01:00Z"],
    ]
      .map(([turnId, timestamp], index): Event => ({
        sequence: index + 1,
        thread_id: "t1",
        turn_id: turnId,
        timestamp,
        payload: started("Morning"),
      }))
      .reduce(project, EMPTY_TIMELINE).turns

    expect(before?.startedOn).toBe("2026-09-28")
    expect(after?.startedOn).toBe("2026-09-29")
  })

  describe("a turn's rating", () => {
    const completed: Payload = { type: "turn.completed", input_tokens: 90, output_tokens: 10 }

    it("is none while nobody rated the turn", () => {
      const [turn] = replay(["turn-1", started("Fix the runtime"), completed]).turns

      expect(turn?.rating).toBeUndefined()
    })

    it("is the latest verdict on the turn", () => {
      const [turn] = replay([
        "turn-1",
        started("Fix the runtime"),
        completed,
        { type: "turn.rated", verdict: "good" },
        { type: "turn.rated", verdict: "bad", reason: "It broke the build" },
      ]).turns

      expect(turn?.rating).toBe("bad")
    })

    it("lands on its own turn when it arrives after the next turn has started", () => {
      const live = project(
        replay(["turn-1", started("Fix the runtime"), completed], ["turn-2", started("Thanks")]),
        {
          sequence: 4,
          thread_id: "t1",
          turn_id: "turn-1",
          timestamp: "2026-09-28T10:05:00Z",
          payload: { type: "turn.rated", verdict: "good" },
        },
      )

      const [first, second] = live.turns
      expect(first?.rating).toBe("good")
      expect(second?.rating).toBeUndefined()
    })
  })

  describe("a turn's recap", () => {
    const completed: Payload = { type: "turn.completed", input_tokens: 90, output_tokens: 10 }
    const recapped = (node: string | null): Payload => ({
      type: "memory.recapped",
      node,
      input_tokens: 40,
      output_tokens: 20,
    })

    it("is the episode it wrote", () => {
      const [turn] = replay([
        "turn-1",
        started("Fix the runtime"),
        completed,
        recapped("2026-09-28-0192-fix-the-runtime"),
      ]).turns

      expect(turn?.recap).toEqual({ kind: "episode", node: "2026-09-28-0192-fix-the-runtime" })
    })

    it("is no episode when it wrote none", () => {
      const [turn] = replay(["turn-1", started("Fix the runtime"), completed, recapped(null)]).turns

      expect(turn?.recap).toEqual({ kind: "none" })
    })

    it("failed with the message of a warning from the recap", () => {
      const [turn] = replay([
        "turn-1",
        started("Fix the runtime"),
        completed,
        {
          type: "warning",
          sources: ["recap"],
          message: "The turn recap failed: TimeoutError: the model did not answer",
        },
      ]).turns

      expect(turn?.recap).toEqual({
        kind: "failed",
        message: "The turn recap failed: TimeoutError: the model did not answer",
      })
    })

    it("is not a warning from anything else", () => {
      const [turn] = replay([
        "turn-1",
        started("Fix the runtime"),
        { type: "warning", sources: ["routines/nightly.md"], message: "Budget exceeds the cap." },
        completed,
      ]).turns

      expect(turn?.recap).toBeUndefined()
    })

    it("is none on a completed turn until it reports", () => {
      const [turn] = replay(["turn-1", started("Fix the runtime"), completed]).turns

      expect(turn?.end).toEqual({ kind: "done", durationMs: 1_000 })
      expect(turn?.recap).toBeUndefined()
    })

    it("lands on its own turn when it reports after the next turn has started", () => {
      const [first, second] = replay(
        ["turn-1", started("Fix the runtime"), completed],
        ["turn-2", started("Now deploy it")],
        ["turn-1", recapped(null)],
      ).turns

      expect(first?.recap).toEqual({ kind: "none" })
      expect(second?.recap).toBeUndefined()
    })
  })

  describe("a running turn", () => {
    it("is parked on a takeover, with its reason, until the turn moves on", () => {
      const reason = "Sign in to LinkedIn"
      const takeover: Payload[] = [
        started("Check LinkedIn"),
        { type: "tool.call", call_id: "c1", name: "browser_takeover", arguments: { reason } },
        { type: "takeover.requested", takeover_id: "k1", reason },
      ]
      const gated: Payload = {
        type: "tool.gated",
        call_id: "c1",
        name: "browser_takeover",
        action: "allow",
        decided_by: "policy",
        rule: "mode.full-access.write",
      }

      const [parked] = replay(["turn-1", ...takeover]).turns
      const [resumed] = replay(["turn-1", ...takeover, gated]).turns

      expect(parked?.takeover).toEqual({ takeoverId: "k1", reason })
      expect(resumed?.takeover).toBeUndefined()
    })

    const write = { path: "runtime.py", content: "fixed" }
    const parked: Payload[] = [
      started("Fix the runtime"),
      { type: "tool.call", call_id: "c1", name: "read", arguments: { path: "runtime.py" } },
      { type: "tool.call", call_id: "c2", name: "write", arguments: write },
      {
        type: "approval.requested",
        approval_id: "a1",
        name: "write",
        arguments: write,
        rule: "ask mode: writes need approval",
      },
    ]

    it("has no end, and is parked on the call its approval asks about", () => {
      const [turn] = replay(["turn-1", ...parked]).turns

      expect(turn?.end).toBeUndefined()
      expect(turn?.approval).toEqual({
        approvalId: "a1",
        callId: "c2",
        name: "write",
        arguments: write,
        rule: "ask mode: writes need approval",
      })
    })

    it("still waits once the turn records the notification that tells the user", () => {
      const [turn] = replay([
        "turn-1",
        ...parked,
        {
          type: "notification.raised",
          source: "Fix the runtime",
          title: "Approval waiting",
          text: "write: path=runtime.py, content=fixed",
          options: ["Approve", "Deny"],
        },
        { type: "notification.accepted", raised: 5, notification_id: "n1" },
      ]).turns

      expect(turn?.approval?.approvalId).toBe("a1")
    })

    it("still waits once the thread's title lands on the turn", () => {
      const [turn] = replay([
        "turn-1",
        ...parked,
        {
          type: "thread.titled",
          title: "Runtime fix",
          model: "claude",
          input_tokens: 40,
          output_tokens: 4,
        },
      ]).turns

      expect(turn?.approval?.approvalId).toBe("a1")
    })

    it("stops waiting once the turn moves on, the call approved by the user", () => {
      const [turn] = replay([
        "turn-1",
        ...parked,
        {
          type: "tool.gated",
          call_id: "c1",
          name: "read",
          action: "allow",
          decided_by: "policy",
          rule: "reads are allowed",
        },
        {
          type: "tool.gated",
          call_id: "c2",
          name: "write",
          action: "allow",
          decided_by: "user",
          rule: "ask mode: writes need approval",
        },
      ]).turns

      expect(turn?.end).toBeUndefined()
      expect(turn?.approval).toBeUndefined()
      expect(turn?.steps.at(-1)).toMatchObject({
        callId: "c2",
        gate: { action: "allow", decidedBy: "user" },
      })
    })

    describe("the notification that asks about its approval", () => {
      const notified: Payload = {
        type: "notification.raised",
        source: "Fix the runtime",
        title: "Approval waiting",
        text: "write: path=runtime.py, content=fixed",
        options: ["Approve", "Deny"],
        approval: {
          turn_id: "turn-1",
          request: {
            type: "approval.requested",
            approval_id: "a1",
            name: "write",
            arguments: write,
            rule: "ask mode: writes need approval",
          },
        },
      }
      const gated = (action: "allow" | "deny"): Payload => ({
        type: "tool.gated",
        call_id: "c2",
        name: "write",
        action,
        decided_by: "user",
        rule: "ask mode: writes need approval",
      })
      const notification = (...after: Payload[]) =>
        replay(["turn-1", ...parked, notified, ...after]).turns[0]?.steps.find(
          (step) => step.kind === "notification",
        )

      it("waits on the approval's call while the turn is parked", () => {
        expect(notification()).toMatchObject({ approval: { callId: "c2" } })
        expect(notification()).not.toHaveProperty("approval.settled")
      })

      it("settles as approved once the user allows the call", () => {
        expect(notification(gated("allow"))).toMatchObject({
          approval: { callId: "c2", settled: "allow" },
        })
      })

      it("settles as denied once the user denies the call", () => {
        expect(notification(gated("deny"))).toMatchObject({
          approval: { callId: "c2", settled: "deny" },
        })
      })

      it("settles as no longer waiting when the turn ends before a decision", () => {
        expect(notification({ type: "turn.interrupted" })).toMatchObject({
          approval: { callId: "c2", settled: "ended" },
        })
      })

      it("keeps its decision once the turn ends", () => {
        expect(
          notification(gated("deny"), {
            type: "turn.completed",
            input_tokens: 9,
            output_tokens: 1,
          }),
        ).toMatchObject({ approval: { settled: "deny" } })
      })
    })
  })
})

describe("a thread's messages", () => {
  const completed = (
    message_id: string,
    text: string,
    status: "completed" | "interrupted" | "failed" = "completed",
  ): Payload => ({ type: "message.completed", message_id, text, status })
  /** The event at `sequence` of turn-1 that carries `payload`. */
  const at = (sequence: number, payload: Payload): Event => ({
    sequence,
    thread_id: "t1",
    turn_id: "turn-1",
    timestamp: "2026-09-28T10:00:30Z",
    payload,
  })

  it("grows a live draft by its Stream updates, then replaces it with its message by id", () => {
    const drafted = [
      { message_id: "m1", text: "Looking " },
      { message_id: "m1", text: "now." },
    ].reduce(projectDraft, replay(["turn-1", started("Plan the trip")]))

    expect(drafted.sequence).toBe(1)
    expect(drafted.turns[0]?.steps).toEqual([
      { kind: "text", text: "Looking now.", messageId: "m1", status: "draft" },
    ])

    const ended = project(drafted, at(2, completed("m1", "Looking now.")))

    expect(ended.turns[0]?.steps).toEqual([
      { kind: "text", text: "Looking now.", messageId: "m1", status: "completed" },
    ])
  })

  it("keeps the messages around a tool call apart, marks incomplete ones and drops empty ones", () => {
    const timeline = replay([
      "turn-1",
      started("Fix the runtime"),
      completed("m1", "Let me look."),
      { type: "tool.call", call_id: "c1", name: "read", arguments: { path: "runtime.py" } },
      completed("m2", ""),
      completed("m3", "It is the ca", "interrupted"),
      completed("m4", "Then", "failed"),
    ])

    expect(timeline.turns[0]?.steps).toEqual([
      { kind: "text", text: "Let me look.", messageId: "m1", status: "completed" },
      { kind: "tool", callId: "c1", name: "read", arguments: { path: "runtime.py" } },
      { kind: "text", text: "It is the ca", messageId: "m3", status: "interrupted" },
      { kind: "text", text: "Then", messageId: "m4", status: "failed" },
    ])
  })

  it("reads old deltas and new messages in the same thread", () => {
    const timeline = replay(
      [
        "turn-1",
        started("Fix the runtime"),
        { type: "message.delta", text: "Fixed " },
        { type: "message.delta", text: "" },
        { type: "message.delta", text: "it." },
        { type: "turn.completed", input_tokens: 1, output_tokens: 1 },
      ],
      ["turn-2", started("And the tests?"), completed("m1", "Green.")],
    )

    expect(timeline.turns.map((turn) => turn.steps)).toEqual([
      [{ kind: "text", text: "Fixed it." }],
      [{ kind: "text", text: "Green.", messageId: "m1", status: "completed" }],
    ])
  })

  it("drops its drafts, which a new subscription sends whole again", () => {
    const timeline = projectDraft(
      replay(["turn-1", started("Fix the runtime"), completed("m1", "Looking.")]),
      { message_id: "m2", text: "Found" },
    )

    expect(withoutDrafts(timeline).turns[0]?.steps).toEqual([
      { kind: "text", text: "Looking.", messageId: "m1", status: "completed" },
    ])
  })
})

describe("a gate rule in words", () => {
  it.each([
    ["mode.ask.write", "bash", "bash writes, and writes ask in Ask mode"],
    ["mode.auto.write", "write_file", "In Auto mode, writes outside the workspace ask"],
    [
      "mode.auto.protected_path",
      "write",
      "In Auto mode, writes to git hooks, CI workflows and agent config ask",
    ],
    ["tools.deploy", "deploy", "deploy has its own rule in Permissions: Ask"],
    ["bash.ask[2]", "bash", "The command matches an ask pattern in Permissions"],
    ["hub.write", "instance.create", "instance.create changes the hub, so it always asks"],
    ["authored.write", "echo", "echo is an authored tool, so it asks as a write"],
    ["web.unseen_url", "web_fetch", "This URL isn't in the thread yet, so opening it asks"],
  ])("says why %s asks", (rule, name, words) => {
    expect(ruleInWords(rule, name)).toBe(words)
  })

  it("takes the tool's name from a tools rule, dots and all", () => {
    expect(ruleInWords("tools.github.create_issue", "github.create_issue")).toBe(
      "github.create_issue has its own rule in Permissions: Ask",
    )
  })

  it.each(["future.rule", "tools.", "bash.ask[]", "bash.ask[x]"])("has no words for %s", (rule) => {
    expect(ruleInWords(rule, "bash")).toBeUndefined()
  })
})
