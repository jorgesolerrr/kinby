import { readFile } from "node:fs/promises"

import { describe, expect, expectTypeOf, it, vi } from "vitest"

import { CALL_LIMIT, CallError, createClient, type Transport } from "./client"
import type { Event, InstanceListResult, InstanceStatusResult, StreamUpdate, View } from "./index"
import { type FakeHub, fakeClock, fakeHub, limitedHub } from "./testing"

const ORIGIN = "https://hub.example"

async function connected(hub = fakeHub(), clock = fakeClock()) {
  const client = createClient(ORIGIN, hub.transport, clock)
  await vi.waitFor(() => expect(client.state()).toBe("connected"))
  const socket = hub.sockets[0]
  if (socket === undefined) throw new Error("the client opened no socket")
  return { client, hub, socket, clock }
}

function lastSocket(hub: FakeHub) {
  const socket = hub.sockets.at(-1)
  if (socket === undefined) throw new Error("the client opened no socket")
  return socket
}

function event(sequence: number): Event {
  return {
    sequence,
    thread_id: "t",
    turn_id: "u",
    timestamp: "2026-09-25T10:00:00Z",
    payload: { type: "mode.pinned", mode: "ask" },
  }
}

const item = (sequence: number) => ({ type: "item", id: "1", item: event(sequence) })

const draft = (message_id: string, text: string): StreamUpdate => ({ message_id, text })
const update = (message_id: string, text: string) => ({
  type: "item",
  id: "1",
  item: draft(message_id, text),
})

async function collect<T>(items: AsyncIterable<T>): Promise<T[]> {
  const collected: T[] = []
  for await (const each of items) collected.push(each)
  return collected
}

describe("client", () => {
  it("opens one socket at the page's origin and answers a call with its result", async () => {
    const { client, hub, socket } = await connected()

    const listed = client.call("instance.list", {})
    const [call] = socket.sent
    socket.receive({ type: "result", id: "1", result: { instances: [] } })

    expect(hub.sockets.map((opened) => opened.url)).toEqual(["wss://hub.example/ws"])
    expect(call).toEqual({ type: "call", id: "1", method: "instance.list", params: {} })
    await expect(listed).resolves.toEqual({ instances: [] })
  })

  it("reaches one instance through the hub's relay on a socket of its own", async () => {
    const { client, hub } = await connected()

    const ada = client.instance("hub ada")
    await vi.waitFor(() => expect(ada.state()).toBe("connected"))
    const threads = ada.call("thread.list", {})
    const relayed = lastSocket(hub)
    relayed.receive({ type: "result", id: "1", result: { threads: [] } })

    expect(relayed.url).toBe("wss://hub.example/instances/hub%20ada/ws")
    expect(relayed.sent).toEqual([{ type: "call", id: "1", method: "thread.list", params: {} }])
    await expect(threads).resolves.toEqual({ threads: [] })
  })

  it("stops reaching an instance once it is closed, and leaves the hub's socket open", async () => {
    const { client, hub, clock } = await connected()
    const ada = client.instance("hub-ada")
    await vi.waitFor(() => expect(ada.state()).toBe("connected"))

    ada.close()
    await clock.advance(60_000)

    expect(hub.sockets).toHaveLength(2)
    expect(client.state()).toBe("connected")
    await expect(ada.call("thread.list", {})).rejects.toMatchObject({ code: "CONNECTION_LOST" })
  })

  it("types a call from its method name to the method's command and result", async () => {
    const { client } = await connected()

    expectTypeOf(client.call("instance.list", {})).resolves.toEqualTypeOf<InstanceListResult>()
    expectTypeOf(
      client.call("instance.status", { instance_id: "i" }),
    ).resolves.toEqualTypeOf<InstanceStatusResult>()
    // @ts-expect-error instance.status names the instance it reads
    expectTypeOf(client.call("instance.status", {})).toBeObject()
  })

  it("rejects a call the hub answers with an error frame with a typed error", async () => {
    const { client, socket } = await connected()

    const status = client.call("instance.status", { instance_id: "missing" })
    socket.receive({
      type: "error",
      id: "1",
      error: { code: "NOT_FOUND", message: "no such instance", retryable: false },
    })

    const error = await status.catch((reason: unknown) => reason)
    expect(error).toBeInstanceOf(CallError)
    expect(error).toMatchObject({
      code: "NOT_FOUND",
      message: "no such instance",
      retryable: false,
      fields: {},
    })
  })

  it("carries what is wrong with each value the hub refused", async () => {
    const { client, socket } = await connected()

    const created = client.call("instance.create", { manifest_id: "Ada", model: "" })
    socket.receive({
      type: "error",
      id: "1",
      error: {
        code: "INVALID_SETUP",
        message: "Some setup values are missing or invalid.",
        retryable: false,
        fields: { model: "Model is required.", api_key: "API key is required." },
      },
    })

    await expect(created).rejects.toMatchObject({
      code: "INVALID_SETUP",
      fields: { model: "Model is required.", api_key: "API key is required." },
    })
  })

  it("rejects a write over a file that changed since it was read as stale", async () => {
    const { client, socket } = await connected()

    const saved = client.call("prompt.set", { name: "behavior", content: "Be kind.", hash: "h" })
    socket.receive({
      type: "error",
      id: "1",
      error: { code: "STALE", message: "SYSTEM.md changed since it was read.", retryable: false },
    })

    await expect(saved).rejects.toMatchObject({ code: "STALE", retryable: false })
  })

  it("rejects the calls in flight when the socket drops, and never replays them", async () => {
    const { client, hub, socket, clock } = await connected()

    const listed = client.call("instance.list", {})
    socket.drop()

    await expect(listed).rejects.toMatchObject({ code: "CONNECTION_LOST", retryable: false })
    await vi.waitFor(() => expect(client.state()).toBe("reconnecting"))
    await expect(client.call("instance.list", {})).rejects.toBeInstanceOf(CallError)
    await clock.advance(16_000)
    expect(client.state()).toBe("connected")
    expect(socket.sent).toHaveLength(1)
    expect(hub.sockets).toHaveLength(2)
    expect(lastSocket(hub).sent).toEqual([])
  })

  it("holds calls past the hub's limit until one finishes, and answers each with its own", async () => {
    const hub = limitedHub({
      "routine.read": ({ name }) => {
        if (name === "gone") {
          throw new CallError({ code: "NOT_FOUND", message: "Gone.", retryable: false })
        }
        return { name, content: "", hash: `hash-${name}` }
      },
    })
    const client = createClient(ORIGIN, hub.transport, fakeClock())
    await vi.waitFor(() => expect(client.state()).toBe("connected"))

    const names = Array.from({ length: 20 }, (_, index) => (index === 15 ? "gone" : `r${index}`))
    const reads = await Promise.allSettled(
      names.map((name) => client.call("routine.read", { name })),
    )

    expect(hub.mostInFlight).toBe(CALL_LIMIT)
    expect(
      reads.map((read) => (read.status === "fulfilled" ? read.value.hash : "refused")),
    ).toEqual(names.map((name) => (name === "gone" ? "refused" : `hash-${name}`)))
    expect(reads[15]).toMatchObject({ reason: { code: "NOT_FOUND" } })
  })

  it("sends a call that unblocks a turn past the ordinary calls in flight", async () => {
    const { client, socket } = await connected()

    for (let index = 0; index <= CALL_LIMIT; index += 1) {
      void client.call("routine.read", { name: `r${index}` })
    }
    void client.call("thread.approval.respond", {
      thread_id: "t",
      approval_id: "a",
      decision: "approve",
    })

    expect(socket.sent.map((frame) => (frame as { method: string }).method)).toEqual([
      ...Array<string>(CALL_LIMIT).fill("routine.read"),
      "thread.approval.respond",
    ])
  })

  it("rejects the calls it holds when the socket drops, as never sent", async () => {
    const { client, socket } = await connected()

    for (let index = 0; index < CALL_LIMIT; index += 1) {
      void client.call("routine.read", { name: `r${index}` }).catch(() => {})
    }
    const held = client.call("routine.read", { name: "held" })
    socket.drop()

    await expect(held).rejects.toMatchObject({ code: "CONNECTION_LOST", retryable: true })
    expect(socket.sent).toHaveLength(CALL_LIMIT)
  })

  it("holds calls at the contract server's limit", async () => {
    const server = await readFile(
      new URL("../../../src/kinby/core/contract_server.py", import.meta.url),
      "utf8",
    )

    expect(server).toMatch(new RegExp(`^CALL_LIMIT = ${CALL_LIMIT}$`, "m"))
  })

  it("ends signed out when the upgrade is refused, and opens no second socket", async () => {
    const hub = fakeHub({ signedIn: false })
    const client = createClient(ORIGIN, hub.transport, fakeClock())

    await vi.waitFor(() => expect(client.state()).toBe("signed-out"))
    expect(hub.sockets).toHaveLength(1)
  })

  it("ends signed out when a token rotation ended the session and the socket drops", async () => {
    const { client, hub, socket } = await connected()

    hub.signedIn = false
    socket.drop()

    await vi.waitFor(() => expect(client.state()).toBe("signed-out"))
    expect(hub.sockets).toHaveLength(1)
  })

  it("stays signed in, reconnecting, while a restarting hub cannot answer", async () => {
    const { client, hub, socket } = await connected()

    hub.reachable = false
    socket.drop()

    await vi.waitFor(() => expect(client.state()).toBe("reconnecting"))
  })

  it("delivers a subscription's items in order, and ends on the hub's end frame", async () => {
    const { client, socket } = await connected()

    const events = client.subscribe("thread.subscribe", { thread_id: "t" })
    socket.receive({ type: "subscribed", id: "1", head_sequence: 1 })
    socket.receive(item(1))
    socket.receive(item(2))
    socket.receive({ type: "end", id: "1" })

    expect(socket.sent).toEqual([
      { type: "subscribe", id: "1", method: "thread.subscribe", params: { thread_id: "t" } },
    ])
    expect(await collect(events)).toEqual([event(1), event(2)])
  })

  it("reports the head sequence the hub subscribed at, where the replay ends", async () => {
    const { client, socket } = await connected()

    const events = client.subscribe("thread.subscribe", { thread_id: "t" })
    socket.receive({ type: "subscribed", id: "1", head_sequence: 2 })

    expect(await events.head).toBe(2)
  })

  it("types a subscription from its method name to the method's command and item", async () => {
    const { client } = await connected()

    expectTypeOf(client.subscribe("thread.subscribe", { thread_id: "t" })).toExtend<
      AsyncIterable<Event | StreamUpdate>
    >()
    // @ts-expect-error thread.subscribe names the thread it follows
    expectTypeOf(client.subscribe("thread.subscribe", {})).toBeObject()
  })

  it("ends a subscription the hub answers with an error frame with a typed error", async () => {
    const { client, socket } = await connected()

    const events = client.subscribe("thread.subscribe", { thread_id: "missing" })
    socket.receive({
      type: "error",
      id: "1",
      error: { code: "NOT_FOUND", message: "no such thread", retryable: false },
    })

    await expect(collect(events)).rejects.toMatchObject({ code: "NOT_FOUND" })
  })

  it("resubscribes after a reconnect from the last sequence seen, dropping replays", async () => {
    const { client, hub, socket, clock } = await connected()

    const events = client.subscribe("thread.subscribe", { thread_id: "t" })
    socket.receive(item(1))
    socket.receive(item(2))
    socket.drop()
    await clock.advance(16_000)
    const reopened = lastSocket(hub)
    reopened.receive(item(2))
    reopened.receive(item(3))
    reopened.receive({ type: "end", id: "1" })

    expect(reopened.sent).toEqual([
      {
        type: "subscribe",
        id: "1",
        method: "thread.subscribe",
        params: { thread_id: "t", after_sequence: 2 },
      },
    ])
    expect(await collect(events)).toEqual([event(1), event(2), event(3)])
  })

  it("goes on with a draft after a reconnect without repeating it or moving the cursor", async () => {
    const { client, hub, socket, clock } = await connected()

    const events = client.subscribe("thread.subscribe", { thread_id: "t" })
    socket.receive({ type: "subscribed", id: "1", head_sequence: 1 })
    socket.receive(item(1))
    socket.receive(update("m", "Hel"))
    socket.drop()
    await clock.advance(16_000)
    const reopened = lastSocket(hub)
    reopened.receive({ type: "subscribed", id: "1", head_sequence: 1 })
    reopened.receive(update("m", "Hello"))
    reopened.receive(update("n", "Next"))
    reopened.receive(update("m", "!"))
    reopened.receive({ type: "end", id: "1" })

    expect(reopened.sent).toEqual([
      {
        type: "subscribe",
        id: "1",
        method: "thread.subscribe",
        params: { thread_id: "t", after_sequence: 1 },
      },
    ])
    expect(await collect(events)).toEqual([
      event(1),
      draft("m", "Hel"),
      draft("m", "lo"),
      draft("n", "Next"),
      draft("m", "!"),
    ])
  })

  it("delivers every snapshot, which has no sequence, and resubscribes for the current one", async () => {
    const { client, hub, socket, clock } = await connected()
    const snapshot = (title: string): View => ({
      id: "board",
      title,
      updated_at: "2026-10-25T09:30:00Z",
      page: `<h1>${title}</h1>`,
      data: {},
    })

    const views = client.subscribe("view.subscribe", { id: "board" })
    socket.receive({ type: "item", id: "1", item: snapshot("Board") })
    socket.receive({ type: "item", id: "1", item: snapshot("Board") })
    socket.drop()
    await clock.advance(16_000)
    const reopened = lastSocket(hub)
    reopened.receive({ type: "item", id: "1", item: snapshot("Job board") })
    reopened.receive({ type: "end", id: "1" })

    expect(reopened.sent).toEqual([
      { type: "subscribe", id: "1", method: "view.subscribe", params: { id: "board" } },
    ])
    expect(await collect(views)).toEqual([
      snapshot("Board"),
      snapshot("Board"),
      snapshot("Job board"),
    ])
  })

  it("sends a subscription opened while reconnecting once the socket is back", async () => {
    const { client, hub, socket, clock } = await connected()

    socket.drop()
    await clock.advance(0)
    const events = client.subscribe("thread.subscribe", { thread_id: "t" })
    await clock.advance(16_000)
    lastSocket(hub).receive(item(1))
    lastSocket(hub).receive({ type: "end", id: "1" })

    expect(lastSocket(hub).sent).toEqual([
      { type: "subscribe", id: "1", method: "thread.subscribe", params: { thread_id: "t" } },
    ])
    expect(await collect(events)).toEqual([event(1)])
  })

  it("ends a subscription on cancel, telling the hub, and never resubscribes it", async () => {
    const { client, hub, socket, clock } = await connected()

    const events = client.subscribe("thread.subscribe", { thread_id: "t" })
    const reader = events[Symbol.asyncIterator]()
    socket.receive(item(1))
    const first = await reader.next()
    events.cancel()
    socket.receive(item(2))
    const afterCancel = await reader.next()
    socket.drop()
    await clock.advance(16_000)

    expect(first).toEqual({ done: false, value: event(1) })
    expect(afterCancel).toEqual({ done: true, value: undefined })
    expect(socket.sent.at(-1)).toEqual({ type: "cancel", id: "1" })
    expect(lastSocket(hub).sent).toEqual([])
  })

  it("cancels a subscription its reader stops reading", async () => {
    const { client, socket } = await connected()

    const events = client.subscribe("thread.subscribe", { thread_id: "t" })
    socket.receive(item(1))
    for await (const _ of events) break

    expect(socket.sent.at(-1)).toEqual({ type: "cancel", id: "1" })
  })

  it("waits a full-jitter backoff before each try, its ceiling doubling up to 16 s", async () => {
    // A draw at the top of its range waits the whole ceiling.
    const { client, hub, socket, clock } = await connected(fakeHub(), fakeClock({ draw: 1 }))

    hub.reachable = false
    socket.drop()
    for (const [tries, ceiling] of [500, 1000, 2000, 4000, 8000, 16_000, 16_000].entries()) {
      await clock.advance(ceiling - 1)
      expect(hub.sockets).toHaveLength(tries + 1)
      await clock.advance(1)
      expect(hub.sockets).toHaveLength(tries + 2)
    }
    expect(client.state()).toBe("reconnecting")
  })

  it("gives up on a socket that has not opened in 10 s, and tries again after the backoff", async () => {
    const hub = fakeHub()
    const clock = fakeClock({ draw: 1 })
    hub.holding = true
    const client = createClient(ORIGIN, hub.transport, clock)

    await clock.advance(9_999)
    expect(lastSocket(hub).closed).toBe(false)
    expect(client.state()).toBe("connecting")
    await clock.advance(1)
    expect(lastSocket(hub).closed).toBe(true)
    expect(client.state()).toBe("reconnecting")
    hub.holding = false
    await clock.advance(500)

    expect(hub.sockets).toHaveLength(2)
    expect(client.state()).toBe("connected")
  })

  it("never gives up on a socket that opened before its connect timer ran out", async () => {
    const { client, hub, socket, clock } = await connected()

    await clock.advance(60_000)

    expect(socket.closed).toBe(false)
    expect(hub.sockets).toHaveLength(1)
    expect(client.state()).toBe("connected")
  })

  it("stops trying when an instance is closed while its socket is still connecting", async () => {
    const { client, hub, clock } = await connected()
    hub.holding = true
    const ada = client.instance("hub-ada")

    ada.close()
    await clock.advance(60_000)

    expect(hub.sockets).toHaveLength(2)
    expect(lastSocket(hub).closed).toBe(true)
  })

  it("tries again at once when the draw is at the bottom of its range", async () => {
    const { client, hub, socket, clock } = await connected(fakeHub(), fakeClock({ draw: 0 }))

    socket.drop()
    await clock.advance(0)

    expect(hub.sockets).toHaveLength(2)
    expect(client.state()).toBe("connected")
  })

  it("starts the backoff over once the socket has held for 30 s", async () => {
    const { hub, socket, clock } = await connected(fakeHub(), fakeClock({ draw: 1 }))

    socket.drop()
    await clock.advance(500)
    lastSocket(hub).drop()
    await clock.advance(1000)
    expect(hub.sockets).toHaveLength(3)

    await clock.advance(30_000)
    lastSocket(hub).drop()
    await clock.advance(500)

    expect(hub.sockets).toHaveLength(4)
  })

  it("ends signed out when the session ended during a reconnect, and stops trying", async () => {
    const { client, hub, socket, clock } = await connected(fakeHub(), fakeClock({ draw: 1 }))

    hub.reachable = false
    socket.drop()
    await clock.advance(500)
    // The hub comes back from its restart with the token rotated.
    hub.reachable = true
    hub.signedIn = false
    await clock.advance(1000)
    await clock.advance(60_000)

    expect(client.state()).toBe("signed-out")
    expect(hub.sockets).toHaveLength(3)
  })

  it("keeps signed-out when a session check started by a drop returns after sign-out", async () => {
    const hub = fakeHub()
    let releaseDroppedCheck: (response: Response) => void = () => {}
    let sessionChecks = 0
    const transport: Transport = {
      openSocket: (url, events) => hub.transport.openSocket(url, events),
      fetch: (url, init) => {
        const sessionCheck =
          (init?.method ?? "GET") === "GET" && new URL(url).pathname === "/auth/session"
        if (sessionCheck && sessionChecks++ === 0) {
          return new Promise((resolve) => {
            releaseDroppedCheck = resolve
          })
        }
        return hub.transport.fetch(url, init)
      },
    }
    const clock = fakeClock()
    const client = createClient(ORIGIN, transport, clock)
    await vi.waitFor(() => expect(client.state()).toBe("connected"))
    const socket = hub.sockets[0]
    if (socket === undefined) throw new Error("the client opened no socket")

    socket.drop()
    expect(client.state()).toBe("connected")

    const signingOut = client.signOut()
    await vi.waitFor(() => expect(sessionChecks).toBe(2))
    await signingOut

    expect(client.state()).toBe("signed-out")
    releaseDroppedCheck(new Response(null, { status: 204 }))
    await clock.advance(60_000)
    expect(client.state()).toBe("signed-out")
    expect(hub.signedIn).toBe(false)
    expect(hub.sockets).toHaveLength(1)
  })
})
