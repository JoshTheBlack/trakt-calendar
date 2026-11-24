"""How many episodes of a season the viewer has seen, when two services may
have different answers.

ONE RULE, IN ONE PLACE, because it is asked in three: the row on the page, the
number a month is frozen with, and the section a season is bucketed into. The
rule itself is short and the reasoning behind it is the part worth keeping:

  AGREEMENT IS ONE NUMBER. Both services reporting the same watched set for a
  season is the overwhelmingly common case, and saying "6/8" twice with two
  badges beside it would make every ordinary row noisier to buy nothing.

  DISAGREEMENT IS BOTH NUMBERS, EACH LABELLED. Not a union, not an average, not
  a pick. The services genuinely know different things — one saw a play the
  other never received — and every way of collapsing that asserts something
  neither of them said. An average is the worst of them: it is a number nobody
  reported.

  A SEASON ONLY ONE SERVICE KNOWS ABOUT is that service's number with its badge,
  which is the same rule as disagreement with one side missing.

  A SERVICE THAT COULD NOT BE READ IS NOT AGREEMENT. Its absence this pass says
  nothing about what it holds, so the numbers shown are labelled as the ones that
  answered rather than presented as the whole picture.

  A NUMBER MOVING IS NOT THE SAME AS A VERDICT BEING WITHDRAWN. Only crossing the
  season's total either way changes whether a service says the season is
  finished, which is the one thing a completed record actually claims — see
  finished_by and no_longer_finished.

Everything here is PURE and takes the per-source dicts the watch state already
carries, so the rule can be tested without a database, a request or a provider.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import NamedTuple

# What the row shows between two services' numbers. A middle dot rather than a
# slash or a comma, because a slash already means "x of y" one character to the
# left and a comma reads as a list of episodes.
SEPARATOR = " · "

def as_numbers(per_source: Mapping[str, int] | int | None) -> dict[str, int]:
    """Per-source counts keyed by source name, each a plain int; {} for anything
    that is not a per-source map (a bare number, nothing).

    Every stored count is a number: the stored plays are counted episode by
    episode, and a frozen month's breakdown was written from such counts.
    """
    if not isinstance(per_source, Mapping):
        return {}
    return {str(source): int(count or 0) for source, count in per_source.items()}


def primary_count(per_source: Mapping[str, int] | int | None, order=()) -> int:
    """The ONE number for callers that can only carry one — a frozen month's
    `watched` column, the announcement post, a bucket comparison.

    It is the PRIMARY source's, which is the first entry of `order` that actually
    reported something (the registry's declared order; see
    providers.for_tracker_ports). Not the highest and not the union: those would
    each be a different number depending on which services happened to answer,
    and a frozen month has to keep meaning the same thing years later. With
    nothing in `order` present, the largest answer is taken, because a caller
    that did not state an order is asking for "how much of this have I seen" and
    the alternative is picking by dictionary iteration.

    A bare number is accepted and returned unchanged, so a caller holding a count
    from somewhere other than the watch state does not have to wrap it.
    """
    if per_source is None:
        return 0
    if not isinstance(per_source, Mapping):
        return int(per_source or 0)
    per_source = as_numbers(per_source)
    for source in order:
        if str(source) in per_source:
            return int(per_source[str(source)] or 0)
    return max((int(v or 0) for v in per_source.values()), default=0)


def agreed(per_source: Mapping[str, int] | None) -> bool:
    """Whether every source that answered reported the same count.

    One answer agrees with itself, which is what keeps an account reading a
    single service on exactly the path it was always on.
    """
    if not isinstance(per_source, Mapping) or not per_source:
        return True
    return len(set(int(v or 0) for v in per_source.values())) == 1


def finished_by(per_source: Mapping[str, int] | int | None, total) -> set[str]:
    """The services whose count says the WHOLE season has been seen.

    Its own reader because "how far through is this" and "does this service say it
    is done" are different questions, and only the second one can make a completed
    verdict true or false. A count that moves without crossing the total — three
    episodes becoming seven — says the viewer is getting on with it and says
    nothing at all about a verdict.

    A TOTAL OF ZERO NAMES NOBODY, for the reason lifecycle.is_finished refuses one:
    zero means the lookup could not say how long the season is, not that the season
    is empty, and reading it as "everything" would have every service claim to have
    finished every title a provider was briefly unable to answer about.
    """
    y = int(total or 0)
    if y <= 0:
        return set()
    return {name for name, count in as_numbers(per_source).items() if count >= y}


def unbacked_by_decider(now: Mapping[str, int] | int | None, total, order=()) -> str:
    """The service that DECIDES this account's counts and does not say the season
    is finished, or "" when it does say so — or when nothing decides.

    A SECOND WAY FOR A VERDICT TO STOP BEING BACKED, and it is not the same shape
    as `no_longer_finished` above. That one is a RETRACTION: a service the record
    credits with finishing the season now reports otherwise. This one is a CHANGE
    OF WHO IS ASKED — the record still stands exactly as the service that made it
    left it, but the account has since made a different service its decider, and
    that service does not report the season finished. Nobody withdrew anything;
    the question moved.

    IT NEEDS THE ORDER BECAUSE "THE DECIDER" IS NOT A PROPERTY OF THE NUMBERS.
    It is the first service this account trusts that has anything to say about
    this season — the same rule and the same order `primary_count` picks with, so
    the service named here is always the one whose number the row is showing.

    A SERVICE THAT SAID NOTHING THIS PASS DOES NOT DECIDE, which is why this walks
    the order looking for one that is PRESENT. Absence is "not read, or read and
    had no answer", never a zero, so a decider that went quiet hands the decision
    down rather than failing the verdict — the same reading `no_longer_finished`
    takes of the same absence, for the same reason.

    STILL NOT A DECISION. Like everything else here this only reports; whether to
    ask the viewer about it is lifecycle's, and withdrawing a verdict is only ever
    reopen(), and only ever because somebody said so.
    """
    if not isinstance(now, Mapping):
        return ""
    y = int(total or 0)
    still = finished_by(now, y)
    for name in order:
        if str(name) in now:
            return "" if str(name) in still else str(name)
    return ""


def no_longer_finished(recorded: Mapping[str, int] | int | None,
                       now: Mapping[str, int] | int | None, total) -> list[str]:
    """The services a settled verdict credits with FINISHING a season and which do
    not say so any more, in name order.

    THIS IS NOT "ANYTHING MOVED", and that is the whole design of it. A verdict is
    a claim that the season was finished; a number that changes without changing
    whether it was finished — a service catching up from three to seven, a second
    service arriving at a total the record never credited it with — leaves the
    claim standing exactly as it was. A question raised on every such move would be
    dismissed reflexively, and a prompt that is always dismissed protects nobody.
    What DOES falsify the claim is a service that the record says finished the
    season now reporting that it did not, which is the shape of somebody setting a
    season back to unwatched at the service.

    A SERVICE THAT SAID NOTHING THIS PASS WITHDRAWS NOTHING. Absence from `now` is
    not a zero — it is a service that was not read, or was read and had no answer —
    and treating it as a retraction would raise the question every time a service
    went quiet. It has to be present and it has to have stopped saying so.

    A RECORD THAT NEVER WROTE DOWN WHICH SERVICE SAID WHAT cannot be checked at
    all, and answers empty. Its `watched` is one number with no service attached
    to it, so there is nothing to test against a per-service reading; guessing at
    which service it came from would be inventing the very attribution the record
    is missing.
    """
    if not isinstance(now, Mapping):
        return []
    y = int(total or 0)
    still = finished_by(now, y)
    return sorted(name for name in finished_by(recorded, y)
                  if name in now and name not in still)


def counts_detail(per_source: Mapping[str, int] | int | None, total,
                  labels: Mapping[str, str] | None = None, order=(),
                  asked=(), dates: Mapping[str, str] | None = None,
                  linked=(), retired=()) -> str:
    """The whole story behind "x/y", one line per service, for a row's tooltip.

    WHAT THE ROW ITSELF CANNOT SAY. `counts_label` has one line to work with, so
    it shows the numbers and nothing else — and three different situations look
    identical in it: a service that agrees, a service nobody asked whose number
    is a leftover from before its link lapsed, and a service that holds no watch
    dates for the season. Telling those apart meant reading the
    database, which is not something a viewer can do.

    ONE LINE PER LINKED SERVICE, INCLUDING THE ONES HOLDING NOTHING. A service
    with no record of a title is exactly what somebody is looking for when they
    open this, and omitting its line would read as a rendering fault rather than
    as an answer.

    COMPOSED HERE, SERVER-SIDE, AS FINISHED TEXT that the client only displays.
    That is the same rule the row's other sentences follow, and for the same
    reason: a flag plus a branch in the browser is how two renderings of one fact
    come to disagree, and the one in JavaScript is the one no test covers.

    THE DATE IS EACH SERVICE'S OWN LAST WATCH rather than the season's finish
    date. The two differ precisely when the services disagree, which is when
    somebody is reading this. And "no watch dates" earns its place: a season can
    be complete and still never settle onto a month, because a month is named by
    the day the last episode was watched and not every service records one — so
    that line is the whole answer to "why is this finished thing still on my
    list".

    `asked` NARROWS TO THIS PASS and is what "not asked" is drawn from. Empty
    means the caller did not say — a frozen month re-rendered, a test — and then
    nothing is marked, because inferring staleness from silence would put the
    mark on every row of a month that is waiting on nobody.

    `retired` IS THE ACCOUNT'S OWN DECISION and reads differently from every other
    note here, which is why it gets its own word. "not asked" describes something
    that HAPPENED TO the row — a link lapsed, nobody could ask — and it is a state
    with no exit. "retired" is something the viewer DID, on purpose, and can undo
    from the same screen they did it on. The number is still shown because it is
    still stored: retiring stops it counting, it does not throw it away.
    """
    label_of = labels or {}
    if not isinstance(per_source, Mapping):
        # A MONTH FROZEN BEFORE RECORDS KEPT A PER-SERVICE BREAKDOWN has one bare
        # number and no attribution, so there is no service to name — and an empty
        # tooltip reads as a fault rather than as an answer. Saying WHY is the
        # useful part: the number is real, the missing half is a fact about when
        # the month was written, and no amount of looking will recover it.
        return (f"{int(per_source or 0)} of {int(total or 0)} — recorded before "
                f"this month kept each service's count separately")
    counts = as_numbers(per_source)
    when = dates or {}
    asked_names = {str(name) for name in asked}
    retired_names = {str(name) for name in retired}
    linked_names = {str(name) for name in linked}
    y = int(total or 0)

    # DECLARED ORDER FIRST, then anything else that turned up — the same ordering
    # every other per-service reading on the page uses, so a row and its tooltip
    # cannot name the services in two different sequences.
    ordered: list[str] = []
    for name in [str(n) for n in order] + sorted(counts) + sorted(linked_names):
        if name in ordered:
            continue
        if name in counts or name in linked_names:
            ordered.append(name)

    lines = []
    for name in ordered:
        shown = label_of.get(name, name)
        if name not in counts:
            lines.append(f"{shown}: nothing recorded")
            continue
        notes = []
        # RETIRED SUPPRESSES "not asked", because the two would both be true and
        # only one of them is the reason. A retired service is usually an unlinked
        # one, so a row saying "not asked, retired, not counted" reports the
        # mechanism and the decision as though they were separate findings — when
        # the decision is the whole answer and the only one the reader can act on.
        if name in retired_names:
            notes.append("retired, not counted")
        elif asked_names and name not in asked_names:
            notes.append("not asked")
        if when.get(name):
            notes.append(f"last watched {when[name]}")
        elif int(counts[name]) > 0:
            notes.append("no watch dates")
        line = f"{shown}: {int(counts[name])} of {y}"
        lines.append(line + (" — " + ", ".join(notes) if notes else ""))
    return "\n".join(lines)


def split(per_source: Mapping[str, int] | int | None, asked=()) -> bool:
    """Whether the services tell this season's count differently: they disagree,
    or only some of the services `asked` hold it at all.

    ONE TEST FOR THE TWO PLACES THAT ASK IT — `counts_label`, which then writes
    each service's number out, and `row_count`, which marks the one number it
    shows. Two copies of "is this a disagreement" is how a row would come to be
    drawn marked beside a post that reads as agreement.

    `asked` IS WHICH SERVICES WERE READ FOR THIS ACCOUNT, and it is what tells a
    season only ONE of two services knows about from a season both of them agree
    on. Both arrive as a single number, and they mean different things: the first
    is one service's claim that the other never made. With one service read —
    which is what almost every account has — nothing is ever split.
    """
    if not isinstance(per_source, Mapping) or not per_source:
        return False
    complete = len(asked) <= 1 or {str(source) for source in asked} <= set(per_source)
    return not (agreed(per_source) and complete)


class RowCount(NamedTuple):
    """The one "x/y" a tracker row has room for, and whether it stands for more.

    `watched` is the PRIMARY service's number (`primary_count`), which is the
    number a frozen month keeps and the announcement post prints, so the row and
    the post cannot show two different counts for one season. `split` says the
    services do not all say that — the row marks the number, and the whole story
    is the row's tooltip (`counts_detail`).
    """
    watched: int
    total: int
    split: bool

    @property
    def label(self) -> str:
        return f"{self.watched}/{self.total}"


def row_count(per_source: Mapping[str, int] | int | None, total, order=(),
              asked=()) -> RowCount:
    """The row's single count: the primary service's "x/y", marked when split.

    NOT `counts_label`, which writes every service's number out and is what the
    posts and the withdrawn-verdict sentences keep using, where there is a whole
    line for it. A row is a column every row on the page shares, and two labelled
    numbers ("2/2 (Trakt) · 3/2 (Simkl)") are too wide for it.
    """
    y = int(total or 0)
    return RowCount(primary_count(per_source, order), y, split(per_source, asked))


def counts_label(per_source: Mapping[str, int] | int | None, total,
                 labels: Mapping[str, str] | None = None, order=(), asked=()) -> str:
    """The "x/y" a row shows, which is two of them when the services disagree.

    `labels` maps a source name to what to call it on screen (the registry's
    `label`); a source with no entry is shown under its own name rather than
    dropped, because an unlabelled number is still better than a missing one.

    `asked` is which services were read for this account — see `split`, which is
    where a season only one of two services knows about is told apart from one
    they agree on. A split season carries each service's badge.
    """
    y = int(total or 0)
    if not isinstance(per_source, Mapping) or not per_source:
        return f"{int(per_source or 0)}/{y}"
    per_source = as_numbers(per_source)
    if not split(per_source, asked):
        return f"{primary_count(per_source, order)}/{y}"
    names = [str(s) for s in order if str(s) in per_source]
    names += [s for s in sorted(per_source) if s not in names]
    label_of = labels or {}
    return SEPARATOR.join(
        f"{int(per_source[name] or 0)}/{y} ({label_of.get(name, name)})" for name in names)
