"""Aggregate per-turn metrics into UTC reporting buckets, read each plan's use and limits,
count each factory run's tokens, and count the work that recalled a fact."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

from kinby.contracts import (
    ApiUse,
    CompletionOutcome,
    DelegatedRun,
    DenyCounts,
    Event,
    FactoryRunOrigin,
    LiveFact,
    MemoryCallCounts,
    MemoryRecalled,
    NavigationMeans,
    NodeId,
    Origin,
    OriginUse,
    PlanLimit,
    PlanUse,
    RecallWeek,
    ReportedRun,
    RoutineName,
    RoutineOrigin,
    RunDelegated,
    RunTokens,
    SourceRuns,
    StatsBucket,
    StatsBucketSize,
    StatsSummary,
    SubscriptionUse,
    TokenTotals,
    ToolTime,
    TurnClosingKind,
    TurnMetrics,
    TurnStarted,
    TurnVerdict,
    UsageSource,
    WorkRecall,
)
from kinby.core.turn_metrics import RunRecall, RunRecap, StepRun, TurnKey
from kinby.core.usage import TimeRange

#: Every usage source that is counted, never priced, in the order results list them.
SUBSCRIPTION_SOURCES = tuple(source for source in UsageSource if source is not UsageSource.API)
#: Every subscription source's plan windows, in the order results list them: shortest first.
PLAN_WINDOWS = tuple(
    (source, length)
    for source in SUBSCRIPTION_SOURCES
    for length in (timedelta(hours=5), timedelta(days=7))
)


@dataclass(frozen=True)
class TurnRun:
    """A delegated run and the origin of the turn it ran in, None when it ran in no turn."""

    origin: Origin | None
    reported: ReportedRun


@dataclass
class _OriginTotals:
    turns: int = 0
    no_work: int = 0
    failed: int = 0
    cost: float | None = None
    runs: Counter[UsageSource] = field(default_factory=Counter)


@dataclass
class _BucketTotals:
    completed: int = 0
    failed: int = 0
    interrupted: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    recap_input_tokens: int = 0
    recap_output_tokens: int = 0
    cost: float | None = None
    tool_calls: Counter[str] = field(default_factory=Counter)
    memory_calls: Counter[str] = field(default_factory=Counter)
    turns_without_memory: int = 0
    memory_tokens: float = 0
    memory_carried_tokens: float = 0
    memory_carried_cost: float | None = None
    memory_estimated_turns: int = 0
    approvals_requested: int = 0
    denies: Counter[str] = field(default_factory=Counter)
    tool_duration: Counter[str] = field(default_factory=Counter)
    duration_seconds: float = 0
    durations: int = 0
    good_ratings: int = 0
    bad_ratings: int = 0
    navigation_turns: int = 0
    read_calls: int = 0
    navigation_duration_ms: int = 0
    tokens_before_first_write: int = 0
    navigation_repeat_opens: int = 0
    delegated_runs: list[DelegatedRun] = field(default_factory=list)
    #: By the routine that started the turns, None for chat.
    origins: dict[RoutineName | None, _OriginTotals] = field(default_factory=dict)

    def add(self, record: TurnMetrics) -> None:
        origin = self._origin_totals(record.origin)
        if record.outcome is CompletionOutcome.NO_WORK:
            origin.no_work += 1
        else:
            origin.turns += 1
        origin.failed += record.closing_kind is TurnClosingKind.FAILED
        origin.cost = _added_cost(origin.cost, record.cost)
        match record.closing_kind:
            case TurnClosingKind.COMPLETED:
                self.completed += 1
            case TurnClosingKind.FAILED:
                self.failed += 1
            case TurnClosingKind.INTERRUPTED:
                self.interrupted += 1
        self.input_tokens += record.input_tokens
        self.output_tokens += record.output_tokens
        self.cache_read_tokens += record.cache_read_tokens
        self.cache_creation_tokens += record.cache_creation_tokens
        self.recap_input_tokens += record.recap_input_tokens
        self.recap_output_tokens += record.recap_output_tokens
        self.cost = _added_cost(self.cost, record.cost)
        self.tool_calls.update(record.tool_calls)
        self.memory_calls.update(record.memory_calls.model_dump())
        self.turns_without_memory += not record.memory_consulted
        self.memory_tokens += record.memory_tokens
        self.memory_carried_tokens += record.memory_carried_tokens
        self.memory_carried_cost = _added_cost(self.memory_carried_cost, record.memory_carried_cost)
        self.memory_estimated_turns += not record.memory_measured
        self.approvals_requested += record.approvals_requested
        self.denies.update(record.denies.model_dump())
        self.tool_duration.update(record.tool_duration.model_dump())
        if record.duration_seconds is not None:
            self.duration_seconds += record.duration_seconds
            self.durations += 1
        if record.rating is not None and record.rating.verdict is TurnVerdict.GOOD:
            self.good_ratings += 1
        elif record.rating is not None and record.rating.verdict is TurnVerdict.BAD:
            self.bad_ratings += 1
        if record.navigation.write_calls > 0:
            self.navigation_turns += 1
            self.read_calls += record.navigation.read_calls
            self.navigation_duration_ms += record.navigation.duration_ms
            self.tokens_before_first_write += record.navigation.tokens_before_first_write
            self.navigation_repeat_opens += record.navigation.repeat_opens

    def add_run(self, run: TurnRun) -> None:
        self.delegated_runs.append(run.reported.run)
        self._origin_totals(run.origin).runs[run.reported.run.usage_source] += 1

    def _origin_totals(self, origin: Origin | None) -> _OriginTotals:
        return self.origins.setdefault(_routine(origin), _OriginTotals())


@dataclass
class _RunTotals:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost: float | None = None
    delegated_runs: list[DelegatedRun] = field(default_factory=list)
    recalled_fact: bool = False

    def add(self, tokens: TokenTotals, cost: float | None) -> None:
        self.input_tokens += tokens.input_tokens
        self.output_tokens += tokens.output_tokens
        self.cache_read_tokens += tokens.cache_read_tokens
        self.cache_creation_tokens += tokens.cache_creation_tokens
        self.cost = _added_cost(self.cost, cost)


def stats_buckets(
    records: Iterable[TurnMetrics],
    runs: Iterable[TurnRun],
    by: StatsBucketSize,
) -> list[StatsBucket]:
    """Group turns by their UTC close and subscription runs by their own timestamp."""
    totals_by_start: dict[date, _BucketTotals] = {}
    for record in records:
        start = bucket_start(record.closed_at, by)
        totals_by_start.setdefault(start, _BucketTotals()).add(record)
    for run in _subscription_runs(runs):
        start = bucket_start(run.reported.timestamp, by)
        totals_by_start.setdefault(start, _BucketTotals()).add_run(run)

    return [_stats_bucket(start, totals_by_start[start]) for start in sorted(totals_by_start)]


def stats_summary(records: Iterable[TurnMetrics], runs: Iterable[TurnRun]) -> StatsSummary:
    """Aggregate turns and subscription runs without a date boundary. Chat always has a row."""
    totals = _BucketTotals(origins={None: _OriginTotals()})
    for record in records:
        totals.add(record)
    for run in _subscription_runs(runs):
        totals.add_run(run)
    return _stats_summary(totals)


def run_tokens(
    records: Iterable[TurnMetrics],
    step_runs: Iterable[StepRun],
    recaps: Iterable[RunRecap],
    recalls: Iterable[RunRecall],
    facts: Collection[NodeId],
) -> list[RunTokens]:
    """Each factory run's tokens: its agent steps' turns, its client steps' runs and its recap.
    A run recalled a fact when one of its turns or steps read one of *facts*, even before it is
    recapped."""
    totals: dict[UUID, _RunTotals] = {}
    for record in records:
        if isinstance(record.origin, FactoryRunOrigin):
            run = totals.setdefault(record.origin.run_id, _RunTotals())
            run.add(record, record.cost)
            run.delegated_runs += (reported.run for reported in record.delegated_runs)
            run.recalled_fact |= any(node in facts for node in record.recalled)
    for step_run in step_runs:
        totals.setdefault(step_run.run_id, _RunTotals()).delegated_runs.append(
            step_run.reported.run
        )
    for recap in recaps:
        totals.setdefault(recap.run_id, _RunTotals()).add(recap.tokens, recap.cost)
    for recall in recalls:
        totals.setdefault(recall.run_id, _RunTotals()).recalled_fact |= any(
            node in facts for node in recall.nodes
        )
    return [
        RunTokens(
            run_id=run_id,
            api=ApiUse(
                input_tokens=run.input_tokens,
                output_tokens=run.output_tokens,
                cache_read_tokens=run.cache_read_tokens,
                cache_creation_tokens=run.cache_creation_tokens,
                cost=run.cost,
            ),
            subscriptions=[
                subscription_use(source, run.delegated_runs) for source in SUBSCRIPTION_SOURCES
            ],
            recalled_fact=run.recalled_fact,
        )
        for run_id, run in totals.items()
    ]


@dataclass
class _Work:
    at: datetime
    recalled_fact: bool = False


def work_recall(
    events: Iterable[Event],
    facts: Collection[NodeId],
    live_facts: Sequence[LiveFact],
    time_range: TimeRange,
    now: datetime,
) -> WorkRecall:
    """The range's work that recalled one of *facts*, and the live facts no work had recalled by
    the end of the range and of each of its weeks. *events* run from the log's start, since a
    recall before the range keeps a fact from counting as never recalled, and none after it
    counts."""
    end = now if time_range.until is None else min(time_range.until, now)
    #: Each turn's work, None for a dreaming stage's turn. A factory run's step turns share one.
    turn_work: dict[TurnKey, TurnKey | UUID | None] = {}
    work: dict[TurnKey | UUID, _Work] = {}
    first_recalls: dict[NodeId, datetime] = {}
    for event in events:
        if event.timestamp > end:
            continue
        key = TurnKey(event.thread_id, event.turn_id)
        payload = event.payload
        if isinstance(payload, TurnStarted):
            unit = turn_work[key] = _turn_work(key, payload.origin)
        elif key in turn_work:
            unit = turn_work[key]
        elif isinstance(payload, RunDelegated | MemoryRecalled) and payload.step is not None:
            # A client step's run or coding session, on its run's thread.
            unit = event.thread_id
        else:
            continue
        if unit is None:
            continue
        done = work.setdefault(unit, _Work(event.timestamp))
        if isinstance(payload, MemoryRecalled):
            done.recalled_fact |= any(node in facts for node in payload.nodes)
            for node in payload.nodes:
                first_recalls.setdefault(node, event.timestamp)

    in_range_work = [(unit, done) for unit, done in work.items() if time_range.includes(done.at)]
    in_range = [done for _, done in in_range_work]
    turns = [done for unit, done in in_range_work if isinstance(unit, TurnKey)]

    def never_recalled(before: datetime | None = None) -> list[LiveFact]:
        return [
            fact
            for fact in live_facts
            if (recalled := first_recalls.get(fact.node)) is None
            or (before is not None and recalled >= before)
        ]

    weeks: list[RecallWeek] = []
    first = time_range.since or min((done.at for done in in_range), default=None)
    start = None if first is None else bucket_start(first, StatsBucketSize.WEEK)
    while start is not None and start <= bucket_start(end, StatsBucketSize.WEEK):
        following = start + timedelta(weeks=1)
        week_work = [
            done for done in in_range if bucket_start(done.at, StatsBucketSize.WEEK) == start
        ]
        weeks.append(
            RecallWeek(
                start=start,
                work=len(week_work),
                recalled=sum(done.recalled_fact for done in week_work),
                facts=sum(fact.date < following for fact in live_facts),
                never_recalled=sum(
                    fact.date < following
                    for fact in never_recalled(datetime.combine(following, time(), UTC))
                ),
            )
        )
        start = following
    return WorkRecall(
        work=len(in_range),
        recalled=sum(done.recalled_fact for done in in_range),
        facts=len(live_facts),
        never_recalled=never_recalled(),
        weeks=weeks,
        turns=len(turns),
        turns_recalled=sum(done.recalled_fact for done in turns),
    )


def _turn_work(key: TurnKey, origin: Origin | None) -> TurnKey | UUID | None:
    match origin:
        case RoutineOrigin(dreaming_stage=True):
            return None
        case FactoryRunOrigin(run_id=run_id):
            return run_id
        case _:
            return key


def plan_use(events: Iterable[Event], now: datetime) -> list[PlanUse]:
    """Each subscription source's runs in each of its plan windows, the one ending at *now*."""
    reported = [
        (event.timestamp, event.payload.run.usage_source)
        for event in events
        if isinstance(event.payload, RunDelegated)
    ]
    return [
        PlanUse(
            usage_source=source,
            duration_seconds=int(length.total_seconds()),
            runs=sum(
                1
                for timestamp, reported_source in reported
                if reported_source is source and now - length < timestamp <= now
            ),
        )
        for source, length in PLAN_WINDOWS
    ]


def active_limits(events: Iterable[Event], now: datetime) -> list[PlanLimit]:
    """Each subscription source's latest limited run whose plan window resets after *now*."""
    latest: dict[UsageSource, PlanLimit] = {}
    for event in events:
        if not isinstance(event.payload, RunDelegated):
            continue
        run = event.payload.run
        if (
            run.usage_source in SUBSCRIPTION_SOURCES
            and run.resets_at is not None
            and run.resets_at > now
        ):
            latest[run.usage_source] = PlanLimit(
                usage_source=run.usage_source, resets_at=run.resets_at
            )
    return [latest[source] for source in SUBSCRIPTION_SOURCES if source in latest]


def _subscription_runs(runs: Iterable[TurnRun]) -> Iterable[TurnRun]:
    return (run for run in runs if run.reported.run.usage_source in SUBSCRIPTION_SOURCES)


def _routine(origin: Origin | None) -> RoutineName | None:
    """The routine that started a turn, or None for chat. A turn without an origin is chat."""
    return origin.name if isinstance(origin, RoutineOrigin) else None


def _added_cost(total: float | None, cost: float | None) -> float | None:
    """Add a turn's cost to a total that stays None until a turn was priced."""
    if cost is None:
        return total
    return cost if total is None else total + cost


def bucket_start(timestamp: datetime, by: StatsBucketSize) -> date:
    """The UTC day, or the Monday of the UTC week, *timestamp* falls in."""
    start = timestamp.astimezone(UTC).date()
    if by is StatsBucketSize.WEEK:
        start -= timedelta(days=start.weekday())
    return start


def _stats_bucket(start: date, totals: _BucketTotals) -> StatsBucket:
    summary = _stats_summary(totals)
    return StatsBucket(start=start, **summary.model_dump())


def _navigation_means(totals: _BucketTotals) -> NavigationMeans:
    if totals.navigation_turns == 0:
        return NavigationMeans()
    counted = totals.navigation_turns
    return NavigationMeans(
        turns=counted,
        read_calls=totals.read_calls / counted,
        duration_ms=totals.navigation_duration_ms / counted,
        tokens_before_first_write=totals.tokens_before_first_write / counted,
        repeat_opens=totals.navigation_repeat_opens / counted,
    )


def subscription_use(source: UsageSource, runs: Iterable[DelegatedRun]) -> SubscriptionUse:
    """What the *runs* the subscription *source* paid for counted."""
    paid = [run for run in runs if run.usage_source is source]
    return SubscriptionUse(
        usage_source=source,
        runs=len(paid),
        input_tokens=sum(run.input_tokens for run in paid),
        output_tokens=sum(run.output_tokens for run in paid),
        cache_read_tokens=sum(run.cache_read_tokens for run in paid),
        cache_creation_tokens=sum(run.cache_creation_tokens for run in paid),
        duration_ms=sum(run.duration_ms for run in paid),
    )


def _stats_summary(totals: _BucketTotals) -> StatsSummary:
    return StatsSummary(
        completed=totals.completed,
        failed=totals.failed,
        interrupted=totals.interrupted,
        input_tokens=totals.input_tokens,
        output_tokens=totals.output_tokens,
        cache_read_tokens=totals.cache_read_tokens,
        cache_creation_tokens=totals.cache_creation_tokens,
        recap_input_tokens=totals.recap_input_tokens,
        recap_output_tokens=totals.recap_output_tokens,
        cost=totals.cost,
        tool_calls=dict(totals.tool_calls),
        memory_calls=MemoryCallCounts.model_validate(totals.memory_calls),
        turns_without_memory=totals.turns_without_memory,
        memory_tokens=totals.memory_tokens,
        memory_carried_tokens=totals.memory_carried_tokens,
        memory_carried_cost=totals.memory_carried_cost,
        memory_estimated_turns=totals.memory_estimated_turns,
        approvals_requested=totals.approvals_requested,
        denies=DenyCounts.model_validate(totals.denies),
        tool_duration=ToolTime.model_validate(totals.tool_duration),
        mean_duration_seconds=(
            totals.duration_seconds / totals.durations if totals.durations else None
        ),
        good_ratings=totals.good_ratings,
        bad_ratings=totals.bad_ratings,
        navigation=_navigation_means(totals),
        subscriptions=[
            subscription_use(source, totals.delegated_runs) for source in SUBSCRIPTION_SOURCES
        ],
        origins=[
            _origin_use(routine, totals.origins[routine])
            for routine in sorted(totals.origins, key=_chat_first)
        ],
    )


def _chat_first(routine: RoutineName | None) -> tuple[bool, str]:
    return routine is not None, routine or ""


def _origin_use(routine: RoutineName | None, totals: _OriginTotals) -> OriginUse:
    return OriginUse(
        origin="user" if routine is None else "routine",
        routine=routine,
        turns=totals.turns,
        no_work=totals.no_work,
        failed=totals.failed,
        cost=totals.cost,
        runs=[
            SourceRuns(usage_source=source, runs=totals.runs[source])
            for source in SUBSCRIPTION_SOURCES
        ],
    )
