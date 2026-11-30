import { CallError, type Event } from "@kinby/contract"
import type { Answers } from "@kinby/contract/testing"
import { act, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { describe, expect, it } from "vitest"

import { openThread, type Payload, started, thread } from "@/components/thread-testing"

const NODE = "2026-11-30-01-prefers-invoices-as-pdf"

const ARGUMENTS = {
  description: "Prefers invoices as PDF",
  subjects: ["invoices"],
  body: "Invoices as PDF, never Word.",
}

const call = (args: Record<string, unknown> = ARGUMENTS): Payload => ({
  type: "tool.call",
  call_id: "c1",
  name: "remember",
  arguments: args as Record<string, string>,
})

const gated = (action: "allow" | "deny", decidedBy: "policy" | "user" = "policy"): Payload => ({
  type: "tool.gated",
  call_id: "c1",
  name: "remember",
  action,
  decided_by: decidedBy,
  rule: "remember",
})

const result = (output: string, error = false): Payload => ({
  type: "tool.result",
  call_id: "c1",
  name: "remember",
  output,
  error,
  duration_ms: 4,
})

const written = ({
  standing = false,
  replaced,
}: {
  standing?: boolean
  replaced?: { node: string; description: string; body: string }
} = {}) => JSON.stringify({ node: NODE, standing, ...(replaced !== undefined && { replaced }) })

/** Open a thread whose one turn records `payloads`, on a client that answers from `answers`. */
async function openTurn(payloads: Payload[], answers: Answers = {}) {
  const events = thread(
    ["turn-1", started("I prefer invoices as PDF, never Word.")],
    ...payloads.map((payload): [string, Payload] => ["turn-1", payload]),
  )
  const opened = openThread(answers)
  await act(async () => {
    opened.subscription().subscribed(events.length)
    for (const event of events) opened.subscription().deliver(event)
  })
  /** Deliver `later` as the turn's next events. */
  const next = (...later: Payload[]) =>
    act(async () => {
      later.forEach((payload, index) => {
        const event: Event = {
          sequence: events.length + index + 1,
          thread_id: "t1",
          turn_id: "turn-1",
          timestamp: "2026-09-28T10:00:00Z",
          payload,
        }
        opened.subscription().deliver(event)
      })
    })
  return { ...opened, next }
}

const row = () => screen.getByText(/^Remembered/).closest<HTMLElement>("[data-slot=marker]")

describe("a thread's panel", () => {
  describe("a remember call", () => {
    it("shows what it remembered as its own row once it ran", async () => {
      await openTurn([call(), gated("allow"), result(written())])

      expect(row()?.textContent).toContain("Invoices as PDF, never Word.")
      expect(screen.queryByText("Standing")).toBeNull()
      expect(screen.queryByRole("button", { name: /^Used remember/ })).toBeNull()
    })

    it.each([
      ["the fact it wrote is standing", false, true, true],
      ["it asked for standing but the fact it wrote is not", true, false, false],
    ])("shows the standing mark when %s", async (_, asked, wrote, marked) => {
      await openTurn([
        call({ ...ARGUMENTS, standing: asked, quote: "Invoices as PDF, never Word." }),
        gated("allow"),
        result(written({ standing: wrote })),
      ])

      expect(row()?.textContent?.includes("Standing")).toBe(marked)
    })

    it("shows the text of the fact it replaced next to the new one", async () => {
      await openTurn([
        call({ ...ARGUMENTS, replaces: "2026-11-01-01-prefers-word" }),
        gated("allow"),
        result(
          written({
            replaced: {
              node: "2026-11-01-01-prefers-word",
              description: "Prefers Word",
              body: "Invoices as Word files.",
            },
          }),
        ),
      ])

      const replaced = screen.getByText("Invoices as Word files.")
      expect(replaced.tagName).toBe("DEL")
      expect(row()?.textContent).toContain("Invoices as PDF, never Word.")
    })

    it("forgets the fact its result names, whatever else the result holds", async () => {
      const { sent } = await openTurn(
        [call(), gated("allow"), result(JSON.stringify({ node: NODE, replaced: null }))],
        { "memory.forget": () => ({}) },
      )

      expect(screen.queryByRole("deletion")).toBeNull()
      await userEvent.click(screen.getByRole("button", { name: /^Forget/ }))

      expect(sent()).toEqual([{ method: "memory.forget", params: { node: NODE } }])
    })

    it("shows a remember made by a script as its own row too", async () => {
      await openTurn([
        { type: "tool.call", call_id: "s1", name: "run_code", arguments: { code: "remember()" } },
        {
          type: "tool.call",
          call_id: "c1",
          name: "remember",
          arguments: ARGUMENTS,
          script_call_id: "s1",
        },
        gated("allow"),
        result(written()),
      ])

      expect(row()?.textContent).toContain("Invoices as PDF, never Word.")
    })

    it("forgets the fact, then shows it as forgotten", async () => {
      const { sent } = await openTurn([call(), gated("allow"), result(written())], {
        "memory.forget": () => ({}),
      })

      await userEvent.click(
        screen.getByRole("button", { name: "Forget “Invoices as PDF, never Word.”" }),
      )

      expect(sent()).toEqual([{ method: "memory.forget", params: { node: NODE } }])
      expect(await screen.findByText(/^Forgot/)).toBeDefined()
      expect(screen.getByText("Invoices as PDF, never Word.").tagName).toBe("DEL")
      expect(screen.queryByRole("button", { name: /^Forget/ })).toBeNull()
    })

    it("shows a fact the instance no longer holds as forgotten", async () => {
      await openTurn([call(), gated("allow"), result(written())], {
        "memory.forget": () => {
          throw new CallError({ code: "NOT_FOUND", message: "No such node.", retryable: false })
        },
      })

      await userEvent.click(screen.getByRole("button", { name: /^Forget/ }))

      expect(await screen.findByText(/^Forgot/)).toBeDefined()
    })

    it("keeps the forget action and says why when forgetting fails", async () => {
      await openTurn([call(), gated("allow"), result(written())], {
        "memory.forget": () => {
          throw new CallError({ code: "INTERNAL", message: "The disk is full.", retryable: true })
        },
      })

      await userEvent.click(screen.getByRole("button", { name: /^Forget/ }))

      expect(await screen.findByText("The disk is full.")).toBeDefined()
      expect(row()).not.toBeNull()
      expect(screen.getByRole("button", { name: /^Forget/ })).toBeDefined()
    })

    it("shows the approval card while it waits, and the row once it ran", async () => {
      const opened = await openTurn([
        call(),
        {
          type: "approval.requested",
          approval_id: "a1",
          name: "remember",
          arguments: ARGUMENTS,
          rule: "mode.ask.write",
        },
      ])

      expect(screen.getByRole("region", { name: /^Approve remember/ })).toBeDefined()
      expect(screen.queryByText(/^Remembered/)).toBeNull()

      await opened.next(gated("allow", "user"), result(written()))

      expect(screen.queryByRole("region", { name: /^Approve remember/ })).toBeNull()
      expect(row()?.textContent).toContain("Invoices as PDF, never Word.")
    })

    it.each([
      ["denied", [call(), gated("deny"), result("Denied by policy.", true)]],
      ["failed", [call(), gated("allow"), result("The disk is full.", true)]],
    ])("does not show as remembered when %s", async (_, payloads) => {
      await openTurn(payloads)

      expect(screen.queryByText(/^Remembered/)).toBeNull()
      expect(screen.getByRole("button", { name: /^Used remember/ })).toBeDefined()
    })
  })
})
