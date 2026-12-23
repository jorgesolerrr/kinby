import { act, renderHook } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { useCopy } from "@/hooks/use-copy"

describe("copying text", () => {
  const writeText = vi.fn(async (_text: string) => {})

  beforeEach(() => {
    vi.useFakeTimers()
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true })
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it("writes the text to the clipboard and shows it copied for two seconds", async () => {
    const { result } = renderHook(() => useCopy())

    await act(() => result.current.copy("hello"))

    expect(writeText).toHaveBeenCalledWith("hello")
    expect(result.current.copied).toBe(true)
    act(() => {
      vi.advanceTimersByTime(2_000)
    })
    expect(result.current.copied).toBe(false)
  })

  it("leaves no timer behind once the component unmounts", async () => {
    const { result, unmount } = renderHook(() => useCopy())
    await act(() => result.current.copy("hello"))

    unmount()

    expect(vi.getTimerCount()).toBe(0)
  })
})
