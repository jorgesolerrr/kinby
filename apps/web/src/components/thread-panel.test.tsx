import { CallError, type Event, type InstanceSummary } from "@kinby/contract"
import { act, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it } from "vitest"

import {
  openThread,
  type Payload,
  started,
  thread,
  threadSummary,
} from "@/components/thread-testing"

const loading = () => screen.queryByRole("status", { name: "Loading the thread" })

describe("a thread's panel", () => {
  it("follows the thread after the sequence its store has, loading until the replay reaches the head", async () => {
    const events = thread(
      ["turn-1", started("Fix the runtime")],
      ["turn-1", { type: "message.delta", text: "On it." }],
    )
    const { client, subscription, unmount } = openThread()

    expect(subscription().params).toEqual({ thread_id: "t1", after_sequence: 0 })
    expect(loading()).not.toBeNull()

    await act(async () => {
      subscription().subscribed(2)
      subscription().deliver(events[0] as Event)
    })
    expect(loading()).not.toBeNull()

    await act(async () => subscription().deliver(events[1] as Event))
    expect(loading()).toBeNull()
    expect(screen.getByText("Fix the runtime")).toBeDefined()
    expect(screen.getByText("On it.")).toBeDefined()

    unmount()
    expect(subscription().cancelled).toBe(true)
    openThread({}, client)
    expect(subscription().params).toEqual({ thread_id: "t1", after_sequence: 2 })
  })

  it("shows a draft once when the thread is reopened midway, then the message that replaces it", async () => {
    const [turnStarted, messageCompleted] = thread(
      ["turn-1", started("Plan the trip")],
      [
        "turn-1",
        { type: "message.completed", message_id: "m1", text: "Looking now.", status: "completed" },
      ],
    ) as [Event, Event]
    const { client, subscription, unmount } = openThread()
    await act(async () => {
      subscription().subscribed(1)
      subscription().deliver(turnStarted)
      subscription().deliver({ message_id: "m1", text: "Looking" })
    })
    expect(screen.getByText("Looking")).toBeDefined()

    unmount()
    openThread({}, client)
    expect(subscription().params).toEqual({ thread_id: "t1", after_sequence: 1 })
    // A new subscription's first update for a message carries the whole draft.
    await act(async () => {
      subscription().subscribed(1)
      subscription().deliver({ message_id: "m1", text: "Looking now" })
    })
    expect(screen.getByText("Looking now")).toBeDefined()

    await act(async () => subscription().deliver(messageCompleted))
    expect(screen.getByText("Looking now.")).toBeDefined()
  })

  it("says why a thread it cannot follow did not load", async () => {
    const { subscription } = openThread()

    await act(async () =>
      subscription().fail(
        new CallError({ code: "NOT_FOUND", message: "No thread t1.", retryable: false }),
      ),
    )

    expect(loading()).toBeNull()
    expect(screen.getByRole("alert").textContent).toContain("No thread t1.")
  })

  it("shows the title the recap model wrote once its event lands, without waiting for a poll", async () => {
    let title = "fix the runtime"
    const { subscription } = openThread({
      "thread.list": () => ({
        threads: [threadSummary({ title })],
        ceiling: "full-access",
        cursor: null,
      }),
    })
    const heading = () => screen.findByRole("heading", { level: 1, name: title })
    expect(await heading()).toBeDefined()

    title = "Runtime fix"
    const [titled] = thread([
      "turn-1",
      {
        type: "thread.titled",
        title,
        model: "claude",
        input_tokens: 40,
        output_tokens: 4,
      },
    ])
    await act(async () => subscription().deliver(titled as Event))

    expect(await heading()).toBeDefined()
  })

  describe("the context size", () => {
    const called = (inputTokens: number, model = "claude"): Payload => ({
      type: "model.completed",
      model,
      input_tokens: inputTokens,
      output_tokens: 50,
      duration_ms: 900,
    })
    const completed: Payload = { type: "turn.completed", input_tokens: 1, output_tokens: 1 }
    const usage = (window: number) => ({
      threads: [{ thread_id: "t1", input_tokens: 0, output_tokens: 0, turns: [], window }],
    })
    const usageReads = (client: ReturnType<typeof openThread>["client"]) =>
      client.calls.filter((call) => call.method === "usage.get").length
    const bar = () => screen.getByRole("progressbar", { name: "Context" }).textContent

    it("reads the model's window once the replay reaches the head, not for each turn it replays", async () => {
      const events = thread(
        ["turn-1", started("Fix the runtime")],
        ["turn-1", called(12_000)],
        ["turn-1", completed],
        ["turn-2", started("Now the tests")],
        ["turn-2", called(14_500)],
        ["turn-2", completed],
      )
      const { client, subscription } = openThread({ "usage.get": () => usage(200_000) })
      await act(async () => subscription().subscribed(events.length))

      for (const event of events.slice(0, -1)) {
        await act(async () => subscription().deliver(event))
      }
      expect(usageReads(client)).toBe(0)

      await act(async () => subscription().deliver(events.at(-1) as Event))
      expect(usageReads(client)).toBe(1)
      expect(bar()).toContain("14.5k / 200k")
    })

    it("reads the window again when a model call runs on another model", async () => {
      const events = thread(
        ["turn-1", started("Fix the runtime")],
        ["turn-1", called(12_000)],
        ["turn-1", completed],
        ["turn-2", started("Now the tests")],
        ["turn-2", called(61_000, "gpt")],
      )
      let window = 200_000
      const { client, subscription } = openThread({ "usage.get": () => usage(window) })
      await act(async () => {
        subscription().subscribed(3)
        for (const event of events.slice(0, 3)) subscription().deliver(event)
      })
      expect(usageReads(client)).toBe(1)

      window = 1_000_000
      await act(async () => subscription().deliver(events[3] as Event))
      await act(async () => subscription().deliver(events[4] as Event))

      expect(usageReads(client)).toBe(2)
      expect(bar()).toContain("61k / 1m")
    })
  })

  describe("the instance's notices", () => {
    afterEach(() => window.history.replaceState(null, "", "/"))

    it("shows each one above the composer, opening the section of the instance's page that answers it", async () => {
      const notices: InstanceSummary["notices"] = [
        {
          code: "revision_behind",
          message: "The instance runs kinby 1a2b3c4, and the hub is at 5d6e7f8.",
          instance_revision: "1a2b3c4",
          hub_revision: "5d6e7f8",
        },
        { code: "mcp_server_failed", message: "uvx exited with code 1.", server: "github" },
      ]
      const { subscription } = openThread({}, undefined, undefined, undefined, notices)
      await act(async () => subscription().subscribed(0))
      const user = userEvent.setup()

      const [behind, failed] = screen.getAllByRole("alert")
      expect(behind?.textContent).toContain("Behind the hub")
      expect(behind?.textContent).toContain("and the hub is at 5d6e7f8.")
      expect(failed?.textContent).toContain("MCP server github failed")
      expect(failed?.textContent).toContain("uvx exited with code 1.")
      const composer = screen.getByRole("textbox", { name: "Message Ada" })
      expect(failed?.compareDocumentPosition(composer)).toBe(Node.DOCUMENT_POSITION_FOLLOWING)

      await user.click(within(behind as HTMLElement).getByRole("button", { name: "Update" }))
      expect(window.location.pathname).toBe("/instances/hub-ada/config/core")
      await user.click(within(failed as HTMLElement).getByRole("button", { name: "Skills" }))
      expect(window.location.pathname).toBe("/instances/hub-ada/config/skills")
    })

    it("shows a zero recall, opening the instance's Stats tab", async () => {
      const message = "None of the 5 own turns in the last 24 hours recalled a fact."
      const { subscription } = openThread({}, undefined, undefined, undefined, [
        { code: "zero_recall", message, work: 5 },
      ])
      await act(async () => subscription().subscribed(0))
      const user = userEvent.setup()

      const alert = screen.getByRole("alert")
      expect(alert.textContent).toContain("Zero recall")
      expect(alert.textContent).toContain(message)

      await user.click(within(alert).getByRole("button", { name: "Stats" }))
      expect(window.location.pathname).toBe("/instances/hub-ada/stats")
    })

    it("keeps one alert for each zero recall, its own turns' and each line's, each opening Stats", async () => {
      const turns = {
        code: "zero_recall" as const,
        message: "None of the 5 own turns in the last 24 hours recalled a fact.",
        work: 5,
      }
      const line = (line_id: string) => ({
        code: "zero_recall" as const,
        message:
          'None of the 5 factory runs of line "checks" on workbench "coder" recalled a fact.',
        line_id,
        factory: "checks",
        workbench: "coder",
        work: 5,
      })
      const first = "0b8e5f4e-5d0c-4a43-9c8e-0d6f1c7a2b11"
      const second = "5f1c2d3e-4b5a-4c6d-8e7f-9a0b1c2d3e4f"
      const { relist, subscription } = openThread({}, undefined, undefined, undefined, [
        turns,
        line(first),
        line(second),
      ])
      await act(async () => subscription().subscribed(0))
      const user = userEvent.setup()
      const secondAlert = screen.getAllByRole("alert")[2]

      relist([turns, line(second)])

      const alerts = screen.getAllByRole("alert")
      expect(alerts).toHaveLength(2)
      const [own, ran] = alerts
      expect(ran).toBe(secondAlert)
      expect(within(own).getByText("Zero recall")).toBeDefined()
      expect(own.textContent).toContain(turns.message)
      expect(within(ran).getByText('Zero recall in line "checks" on "coder"')).toBeDefined()
      expect(ran.textContent).toContain(line(second).message)

      await user.click(within(ran).getByRole("button", { name: "Stats" }))
      expect(window.location.pathname).toBe("/instances/hub-ada/stats")
    })

    it("titles a line's zero recall that names no line by its factory runs", async () => {
      const { subscription } = openThread({}, undefined, undefined, undefined, [
        {
          code: "zero_recall",
          message: "None of the 5 factory runs recalled a fact.",
          line_id: "0b8e5f4e-5d0c-4a43-9c8e-0d6f1c7a2b11",
          work: 5,
        },
      ])
      await act(async () => subscription().subscribed(0))

      expect(
        within(screen.getByRole("alert")).getByText("Zero recall in factory runs"),
      ).toBeDefined()
    })

    it("keeps one alert for each failed MCP server, even when two failed alike", async () => {
      const failed = (server: string) => ({
        code: "mcp_server_failed" as const,
        message: "uvx exited with code 1.",
        server,
      })
      const { relist, subscription } = openThread({}, undefined, undefined, undefined, [
        { code: "hub_route_missing", message: "The instance cannot reach the hub." },
        failed("github"),
        failed("slack"),
      ])
      await act(async () => subscription().subscribed(0))

      relist([failed("slack")])

      expect(screen.getAllByRole("alert").map((alert) => alert.textContent)).toEqual([
        expect.stringContaining("MCP server slack failed"),
      ])
    })

    it("shows nothing above the composer when the instance has none", async () => {
      const { subscription } = openThread()
      await act(async () => subscription().subscribed(0))

      expect(screen.getByRole("textbox", { name: "Message Ada" })).toBeDefined()
      expect(screen.queryByRole("alert")).toBeNull()
    })
  })
})
