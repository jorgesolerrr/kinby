import type { InstanceClient } from "@kinby/contract"
import { type ComponentProps, Fragment, type ReactNode, useEffect, useRef, useState } from "react"
import { code } from "@streamdown/code"
import { defaultRehypePlugins, type ExtraProps, Streamdown, type StreamdownProps } from "streamdown"

import { ReferencedText } from "@/components/referenced-text"
import { RaisedNotification, ViewLine } from "@/components/thread-cards"
import { TurnEnd } from "@/components/thread-end"
import { RememberedLine } from "@/components/thread-remembered"
import { ToolRun } from "@/components/thread-tool-run"
import { SentUploads } from "@/components/upload-chips"
import { Bubble, BubbleContent } from "@/components/ui/bubble"
import { Marker, MarkerContent, MarkerIcon } from "@/components/ui/marker"
import { Message, MessageContent } from "@/components/ui/message"
import {
  MessageScroller,
  MessageScrollerButton,
  MessageScrollerContent,
  MessageScrollerItem,
  MessageScrollerProvider,
  MessageScrollerViewport,
  useMessageScroller,
} from "@/components/ui/message-scroller"
import { Skeleton } from "@/components/ui/skeleton"
import type { Notifications } from "@/hooks/use-notifications"
import { originLabel } from "@/lib/origin"
import { referencesIn } from "@/lib/references"
import { navigate, useSelectedTurnId } from "@/lib/selection"
import {
  localDay,
  type NotificationStep,
  type RememberedFact,
  rememberedFact,
  type TextStep,
  type ToolStep,
  type TurnBlock,
  type ViewStep,
} from "@/lib/timeline"
import {
  BellIcon,
  CircleAlertIcon,
  FactoryIcon,
  HouseIcon,
  InfoIcon,
  RepeatIcon,
  type LucideIcon,
} from "lucide-react"

export function Transcript({
  turns,
  notifications,
  client,
  threadId,
  instanceId,
  approvalCard,
  takeoverCard,
}: {
  turns: TurnBlock[]
  notifications: Notifications
  client: Pick<InstanceClient, "call">
  threadId: string
  instanceId: string
  /** The card of the approval the latest turn is parked on, which shows under the call that asked. */
  approvalCard?: ReactNode
  /** The card of the takeover the latest turn is parked on, which shows at the end of the turn. */
  takeoverCard?: ReactNode
}) {
  // A thread parked on a card opens at its end, so the card's buttons show above the composer. Any
  // other opens at the start of its last turn. Answering the card leaves the reader where they are.
  const [opensAt] = useState<"end" | "last-anchor">(
    approvalCard || takeoverCard ? "end" : "last-anchor",
  )
  return (
    // A turn opens from its first marker, without a peek at the turn before it.
    <MessageScrollerProvider autoScroll defaultScrollPosition={opensAt} scrollPreviousItemPeek={0}>
      {/* The scroller leaves its content's margin out when it decides where a thread opens. */}
      <MessageScroller className="my-6 flex-1">
        <MessageScrollerViewport>
          <MessageScrollerContent className="mx-auto w-full max-w-3xl">
            {turns.map((turn, index) => (
              <MessageScrollerItem key={turn.turnId} messageId={turn.turnId} scrollAnchor>
                <Turn
                  turn={turn}
                  previous={turns[index - 1]}
                  last={index === turns.length - 1}
                  notifications={notifications}
                  client={client}
                  threadId={threadId}
                  instanceId={instanceId}
                  approvalCard={index === turns.length - 1 ? approvalCard : undefined}
                  takeoverCard={index === turns.length - 1 ? takeoverCard : undefined}
                />
              </MessageScrollerItem>
            ))}
          </MessageScrollerContent>
        </MessageScrollerViewport>
        <MessageScrollerButton />
      </MessageScroller>
      <LinkedTurn turns={turns} />
    </MessageScrollerProvider>
  )
}

/**
 * Scrolls to the turn the URL names once it is in the transcript. Each turn named is scrolled to
 * once, so the events that follow leave the reader where they are. A URL that names no turn
 * forgets the last one, so going Back to it scrolls there again.
 */
function LinkedTurn({ turns }: { turns: TurnBlock[] }) {
  const turnId = useSelectedTurnId()
  const present = turns.some((turn) => turn.turnId === turnId)
  const { scrollToMessage } = useMessageScroller()
  const reached = useRef<string>(undefined)
  useEffect(() => {
    if (turnId === undefined) reached.current = undefined
    if (turnId === undefined || !present || reached.current === turnId) return
    reached.current = turnId
    scrollToMessage(turnId)
  }, [turnId, present, scrollToMessage])
  return null
}

/** What started a turn the user did not: the instance acting on its own. */
const STARTED_BY_ICONS: Record<Exclude<TurnBlock["startedBy"]["kind"], "user">, LucideIcon> = {
  routine: RepeatIcon,
  "factory-run": FactoryIcon,
  "home-instance": HouseIcon,
  reminder: BellIcon,
  kinby: InfoIcon,
}

/**
 * The day the turn starts on, when the turn before it started on another. Then the user's request
 * in a bubble on the right, or a line naming what started the turn on its own. Then the
 * instance's replies as prose across the column, and the tool calls between them as one line in
 * words. Then how the turn ended, and a mark when the user compacted the thread after it.
 */
function Turn({
  turn,
  previous,
  last,
  notifications,
  client,
  threadId,
  instanceId,
  approvalCard,
  takeoverCard,
}: {
  turn: TurnBlock
  previous: TurnBlock | undefined
  last: boolean
  notifications: Notifications
  client: Pick<InstanceClient, "call">
  threadId: string
  instanceId: string
  approvalCard: ReactNode
  takeoverCard: ReactNode
}) {
  const { startedBy } = turn
  const thinking = turn.end === undefined && turn.steps.length === 0
  return (
    <div className="group/turn flex flex-col gap-4 px-6">
      {turn.startedOn !== previous?.startedOn && (
        <Marker variant="separator">
          <MarkerContent>{dayLabel(turn)}</MarkerContent>
        </Marker>
      )}
      {startedBy.kind === "user" ? (
        <Message align="end">
          <MessageContent>
            {turn.uploads.length > 0 && <SentUploads paths={turn.uploads} client={client} />}
            {/* A message may be only files. */}
            {turn.request !== "" && (
              <Bubble align="end" variant="secondary">
                <BubbleContent className="whitespace-pre-wrap">
                  <ReferencedText
                    text={turn.request}
                    references={referencesIn(turn.request, turn.skills)}
                  />
                </BubbleContent>
              </Bubble>
            )}
          </MessageContent>
        </Message>
      ) : (
        <div className="flex flex-col gap-2">
          <Marker>
            <MarkerIcon>
              <StartedByIcon kind={startedBy.kind} />
            </MarkerIcon>
            <MarkerContent>
              {originLabel(startedBy)} ·{" "}
              <time dateTime={turn.startedAt}>{startedAt(turn.startedAt)}</time>
            </MarkerContent>
          </Marker>
          {turn.request !== "" && (
            <p className="pl-6 text-sm whitespace-pre-wrap text-muted-foreground">
              <ReferencedText
                text={turn.request}
                references={referencesIn(turn.request, turn.skills)}
              />
            </p>
          )}
        </div>
      )}
      {grouped(turn.steps).map((run) =>
        run.kind === "text" ? (
          <Reply key={run.key} text={run.text} status={run.status} />
        ) : run.kind === "notification" ? (
          <RaisedNotification key={run.key} step={run.step} notifications={notifications} />
        ) : run.kind === "view" ? (
          <ViewLine key={run.key} step={run.step} instanceId={instanceId} />
        ) : run.kind === "compaction" ? (
          <CompactionMark key={run.key} automatic />
        ) : run.kind === "remembered" ? (
          <RememberedLine key={run.key} fact={run.fact} client={client} />
        ) : (
          <Fragment key={run.key}>
            <ToolRun steps={run.steps} approval={turn.approval} end={turn.end} />
            {run.steps.some((step) => step.callId === turn.approval?.callId) && approvalCard}
          </Fragment>
        ),
      )}
      {takeoverCard}
      {thinking && <span className="shimmer text-sm text-muted-foreground">Thinking</span>}
      <TurnEnd
        turn={turn}
        last={last}
        client={client}
        threadId={threadId}
        instanceId={instanceId}
      />
      {turn.compactedAfter && <CompactionMark automatic={false} />}
    </div>
  )
}

/** Where a compaction fell: the turns above it reach the model as its summary. */
function CompactionMark({ automatic }: { automatic: boolean }) {
  return (
    <Marker variant="separator">
      <MarkerContent>{automatic ? "Compacted automatically" : "Compacted"}</MarkerContent>
    </Marker>
  )
}

function StartedByIcon({ kind }: { kind: keyof typeof STARTED_BY_ICONS }) {
  const Icon = STARTED_BY_ICONS[kind]
  return <Icon />
}

type Run =
  | { kind: "text"; key: string; text: string; status?: TextStep["status"] }
  | { kind: "notification"; key: string; step: NotificationStep }
  | { kind: "view"; key: string; step: ViewStep }
  | { kind: "compaction"; key: string }
  | { kind: "remembered"; key: string; fact: RememberedFact }
  | { kind: "tools"; key: string; steps: ToolStep[] }

/**
 * A turn's steps with each stretch of consecutive tool calls gathered into one run. A `remember`
 * call that ran is a run of its own, so it shows apart from the calls around it.
 */
function grouped(steps: TurnBlock["steps"]): Run[] {
  const runs: Run[] = []
  steps.forEach((step, index) => {
    const last = runs.at(-1)
    if (step.kind === "text")
      runs.push({ kind: "text", key: `text-${index}`, text: step.text, status: step.status })
    else if (step.kind === "notification")
      runs.push({ kind: "notification", key: `notification-${step.raised}`, step })
    else if (step.kind === "view") runs.push({ kind: "view", key: `view-${index}`, step })
    else if (step.kind === "compaction")
      runs.push({ kind: "compaction", key: `compaction-${index}` })
    else {
      const fact = rememberedFact(step)
      if (fact !== undefined)
        runs.push({ kind: "remembered", key: `remembered-${step.callId}`, fact })
      else if (last?.kind === "tools") last.steps.push(step)
      else runs.push({ kind: "tools", key: step.callId, steps: [step] })
      // A script's calls stay in its trace, and what it remembered shows under its run.
      for (const call of step.calls ?? []) {
        const remembered = rememberedFact(call)
        if (remembered !== undefined)
          runs.push({ kind: "remembered", key: `remembered-${call.callId}`, fact: remembered })
      }
    }
  })
  return runs
}

/** How Streamdown renders a reply, built once so its memoization holds while a reply streams. */
const replyOptions = {
  // Streamdown draws bold as a styled span. A reply's bold stays a `strong`.
  components: { strong: "strong", a: ReplyLink },
  // Streamdown renders raw HTML through its `raw` plugin. Without it, HTML in a reply stays text.
  rehypePlugins: Object.entries(defaultRehypePlugins)
    .filter(([name]) => name !== "raw")
    .map(([, plugin]) => plugin),
  // An image would load its URL the moment the thread opens, so a reply can't carry one.
  disallowedElements: ["img"],
  plugins: { code },
  // Links open straight, without Streamdown's confirmation dialog.
  linkSafety: { enabled: false },
  // A reply reads in the serif that marks the instance's voice. Its headings stay below the
  // thread's own title, in kinby's heading face, and none is smaller than the prose.
  className:
    "font-reading text-base leading-7 [&_h1]:text-lg [&_:is(h2,h3,h4)]:text-base [&_:is(h1,h2,h3,h4)]:mt-5 [&_:is(h1,h2,h3,h4)]:font-heading [&_:is(h1,h2,h3,h4)]:font-semibold",
} satisfies StreamdownProps

/** What the instance wrote, as the Markdown it writes in, marked when it did not finish. */
function Reply({ text, status }: { text: string; status?: TextStep["status"] }) {
  const reply = <Streamdown {...replyOptions}>{text}</Streamdown>
  if (status !== "interrupted" && status !== "failed") return reply
  return (
    <div className="flex flex-col gap-1">
      {reply}
      <Marker>
        <MarkerIcon>
          <CircleAlertIcon />
        </MarkerIcon>
        <MarkerContent>
          {status === "interrupted" ? "Interrupted" : "Failed"} before it finished
        </MarkerContent>
      </Marker>
    </div>
  )
}

/**
 * A link in a reply. A page of the app opens in place, like the sidebar's links, and any other link
 * in a new tab.
 */
function ReplyLink({ href, title, children }: ComponentProps<"a"> & ExtraProps) {
  const className = "wrap-anywhere font-medium text-primary underline"
  // Streamdown's link hardening has already made a path like `//host` one on this origin.
  if (!href?.startsWith("/")) {
    return (
      <a className={className} href={href} title={title} rel="noreferrer" target="_blank">
        {children}
      </a>
    )
  }
  return (
    <a
      className={className}
      href={href}
      title={title}
      onClick={(event) => {
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)
          return
        event.preventDefault()
        navigate(href)
      }}
    >
      {children}
    </a>
  )
}

/** The day a turn started on, as its divider names it. */
function dayLabel({ startedAt, startedOn }: TurnBlock): string {
  const today = new Date()
  const yesterday = new Date(today)
  yesterday.setDate(today.getDate() - 1)
  if (startedOn === localDay(today.toISOString())) return "Today"
  if (startedOn === localDay(yesterday.toISOString())) return "Yesterday"
  return new Date(startedAt).toLocaleDateString("en", {
    weekday: "short",
    day: "numeric",
    month: "short",
    year: "numeric",
  })
}

/** The time a turn started, under the divider that names its day. */
function startedAt(timestamp: string): string {
  return new Date(timestamp).toLocaleTimeString("en", {
    hour: "numeric",
    minute: "2-digit",
    timeZoneName: "short",
  })
}

export function TranscriptSkeleton() {
  return (
    // Laid out like the transcript: a request bubble, then the reply as lines of text.
    <output
      aria-label="Loading the thread"
      className="mx-auto flex w-full max-w-3xl flex-col gap-6 px-6 py-6"
    >
      <Skeleton className="h-10 w-2/5 self-end" />
      <div className="flex flex-col gap-2">
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-5/6" />
        <Skeleton className="h-4 w-2/3" />
      </div>
      <Skeleton className="h-10 w-1/3 self-end" />
      <div className="flex flex-col gap-2">
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-1/2" />
      </div>
    </output>
  )
}
