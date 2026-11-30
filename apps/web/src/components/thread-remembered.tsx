import { CallError, type InstanceClient } from "@kinby/contract"
import { useState } from "react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Marker, MarkerContent, MarkerIcon } from "@/components/ui/marker"
import { Spinner } from "@/components/ui/spinner"
import { reason } from "@/lib/operation"
import type { RememberedFact } from "@/lib/timeline"
import { CircleAlertIcon, LightbulbIcon } from "lucide-react"

/**
 * What a turn remembered: the fact's text, the text it replaced struck through, a mark when it is
 * standing, and a one-click forget. A forgotten fact shows struck through.
 */
export function RememberedLine({
  fact,
  client,
}: {
  fact: RememberedFact
  client: Pick<InstanceClient, "call">
}) {
  const [forgetting, setForgetting] = useState(false)
  const [forgotten, setForgotten] = useState(false)
  const [failure, setFailure] = useState<string>()

  const forget = async () => {
    setForgetting(true)
    setFailure(undefined)
    try {
      await client.call("memory.forget", { node: fact.node })
      setForgotten(true)
    } catch (error) {
      // The instance holds no live fact by that id: it was forgotten already.
      if (error instanceof CallError && error.code === "NOT_FOUND") setForgotten(true)
      else setFailure(reason(error))
    } finally {
      setForgetting(false)
    }
  }

  const icon = (
    <MarkerIcon>
      <LightbulbIcon />
    </MarkerIcon>
  )
  if (forgotten) {
    return (
      <Marker>
        {icon}
        <MarkerContent>
          Forgot <del>{fact.text}</del>
        </MarkerContent>
      </Marker>
    )
  }
  return (
    <div className="flex flex-col gap-1">
      <Marker>
        {icon}
        <MarkerContent>
          Remembered <span className="text-foreground">{fact.text}</span>
          {fact.replaced !== undefined && (
            <>
              {" "}
              in place of <del>{fact.replaced}</del>
            </>
          )}
        </MarkerContent>
        {fact.standing && <Badge variant="secondary">Standing</Badge>}
        <Button
          variant="link"
          size="xs"
          disabled={forgetting}
          aria-label={`Forget “${fact.text}”`}
          onClick={() => void forget()}
        >
          {forgetting && <Spinner data-icon="inline-start" />}
          Forget
        </Button>
      </Marker>
      {failure !== undefined && (
        <Marker variant="destructive">
          <MarkerIcon>
            <CircleAlertIcon />
          </MarkerIcon>
          <MarkerContent>{failure}</MarkerContent>
        </Marker>
      )}
    </div>
  )
}
