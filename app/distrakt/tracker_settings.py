"""The tracker's own settings: what its dialog draws and what each control saves.

ONE JOB — the preferences that are about the TRACKER, in one place the dialog
(templates/_distrakt_settings.html) and its routes share. They used to sit on the
account page beside the account's own settings, which is the wrong neighbourhood:
a viewer who wants to change which service decides a season is looking at the
tracker when they want to, and an account page that mentions the tracker at all
is one an account without it should not read (the tracker is not advertised).
What stays on /me is what is about the ACCOUNT — the metadata order, whether
share links publish a watch history, and linking.

FOUR PREFERENCES, THREE STORES:
  - the default emoji (distrakt/prefs.py), which has a field of its own;
  - which linked tracker decides a season, whose stored numbers still count, and
    which catalogue a season's episode total is asked of (sources/prefs.py) —
    three lists of service names, each a REORDERING or a SET and never a filter.

AND THE STORED HISTORY ITSELF: reading every linked service's whole history again,
and forgetting what an unlinked service left here — the one control in the
dialog that deletes, and so the one pressed twice (app/distrakt/
history_forgetting.py).

EVERY CONTROL SAVES ITSELF AND IS ANSWERED WITH ITS OWN SECTION, drawn from the
same context the dialog is (`panel`), so what an answer draws is what is stored
and a refused save puts the control back without anything remembering which way
it was. I/O is the three verbs at the bottom; everything above them is a function
of values the caller holds.
"""
from __future__ import annotations

import dataclasses
import time
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import NamedTuple
from zoneinfo import ZoneInfo

from . import history_forgetting, history_passes, watch_history
from .. import auth, providers
from ..providers.base import PassMode
from ..sources import prefs as source_prefs

# The two lists a press moves, by the name the dialog's buttons post and the field
# of SourcePrefs each one is stored in. A name that is not here is refused rather
# than read as one of them: a stale page posting a list this version no longer
# has must say so, not reorder something else.
ORDER_FIELDS = {
    "tracker_order": "tracker_priority",
    "season_totals": "season_totals_order",
}


class StatusLine(NamedTuple):
    """One service's read, said: where it has got (`text`), a line of nonsense to
    keep the viewer company while it runs (`quip`, "" once it has ended), whether
    it is still running, and whether it ended well."""
    text: str
    quip: str
    running: bool
    ok: bool


# KEEPING THE VIEWER COMPANY. A first read or a whole re-read of a long history is
# minutes of a service's allowance, spent at half pace on purpose; a status line
# that only counts pages reads like a stuck progress bar. One of these rides
# under it, changing every `QUIP_SECONDS` while the read runs — the server picks,
# by how long the read has run, so the page needs no script to rotate them.
QUIPS = (
    "Rewinding the tapes.",
    "Blowing on the cartridge.",
    "This would have been faster in Rust. Probably.",
    "Sipping from {label}'s API, not gulping. Manners.",
    "Counting every “just one more episode”.",
    "Skipping the intro.",
    "Still watching? Yes. Yes we are.",
    "Reticulating seasons.",
    "Fast-forwarding through the recaps.",
    "Checking behind the sofa for missing episodes.",
    "Arguing with the remote.",
    "Untangling a two-part crossover.",
    "Previously on your watch history…",
    "Waiting for the post-credits scene.",
    "Adjusting the rabbit ears.",
    "Pretending the finale was fine.",
)
QUIP_SECONDS = 8


def status_lines(reads: list, tz: ZoneInfo, now: float | None = None) -> list[StatusLine]:
    """Each read (history_passes.Progress) as the status line says it — a
    function of the reads and the clock, so the words are tested without one."""
    now = time.time() if now is None else now
    return [_status_line(shown, tz, now) for shown in reads]


def _status_line(shown, tz: ZoneInfo, now: float) -> StatusLine:
    label = providers.history_source(shown.source).label
    whole = shown.mode is PassMode.WHOLE
    if not shown.running:
        if not shown.finished:
            text = (f"{label} stopped answering part way through, so nothing was "
                    "replaced; try again in a while." if whole else
                    f"{label} stopped answering part way through. What was read is kept, "
                    "and the next visit carries on from there.")
            return StatusLine(text, "", False, False)
        written = shown.written
        changed = (f"{written.inserted:,} new, {written.removed:,} gone"
                   if written is not None else "")
        text = (f"{label}: all done — {shown.plays:,} play{'' if shown.plays == 1 else 's'} "
                f"read{', ' + changed if changed else ''}.")
        return StatusLine(text, "", False, True)
    if shown.storing:
        text = f"{label}: filing {shown.plays:,} plays where they belong…"
    elif not shown.pages:
        text = f"Knocking on {label}'s door…"
    else:
        reached = ""
        if shown.oldest is not None:
            reached = (" — back as far as "
                       + datetime.fromtimestamp(shown.oldest, tz).strftime("%B %Y"))
        text = (f"Reading through your {label} history: {shown.pages:,} "
                f"page{'' if shown.pages == 1 else 's'} read, {shown.plays:,} "
                f"play{'' if shown.plays == 1 else 's'} so far{reached}.")
    turn = int((now - shown.started) // QUIP_SECONDS) + zlib.crc32(shown.source.encode())
    return StatusLine(text, QUIPS[turn % len(QUIPS)].format(label=label), True, True)


@dataclass(frozen=True)
class Panel:
    """What the dialog draws, read once per answer."""
    prefs: source_prefs.SourcePrefs
    # Each list as the dialog offers it — {"source", "label"} entries in the order
    # they are currently asked in. EMPTY WHEN THERE IS NO ORDER TO STATE: with one
    # service answering, the control could only confuse.
    orders: dict[str, list[dict]]
    # Every tracker service, linked or not, with whether its stored numbers count.
    retirable: list[dict]
    # The linked services whose whole history can be read again — each history
    # source with a remote pass this account has linked, as {"source", "label"} —
    # less one linked to another account than its history was read from, which
    # reads nothing until the tracker's Replace question is answered.
    rereadable: list[dict] = dataclasses.field(default_factory=list)
    # The services NOT linked whose plays are still stored, as {"source",
    # "label", "count"}: each may be forgotten (deleted here), which is final,
    # where retiring one only stops it counting.
    forgettable: list[dict] = dataclasses.field(default_factory=list)
    # Each long read of this viewer's history, running or lately ended, as the
    # status line under "Re-read my whole history" says it (`status_lines`).
    progress: list[StatusLine] = dataclasses.field(default_factory=list)

    @property
    def reading(self) -> bool:
        """Whether a read is still running — and the status line asks again."""
        return any(line.running for line in self.progress)


def _entries(names) -> list[dict]:
    """Catalogues as the dialog lists them, each by its service's own label."""
    return [{"source": name, "label": providers.registered()[name].label} for name in names]


def _history_entries(names) -> list[dict]:
    """History sources as the dialog lists them, each by the label its history
    goes by (providers.history_source) — which names the app's own history too,
    where a service's label would refuse it."""
    return [{"source": name, "label": providers.history_source(name).label} for name in names]


def _deciding(linked: set[str], local_counts: bool) -> list[str]:
    """The history sources offered in the "which decides" list, in declared
    order: the tracker services this account has linked, and the app's own
    history where it counts for the account (watch_history.history_sources).
    The choice is between sources that actually answer — a service with no
    identity here decides nothing, and the app's own plays decide only where
    they are counted."""
    services = [str(source) for source in providers.registered()
                if str(source) in providers.tracker_sources() and str(source) in linked]
    return [*services, providers.LOCAL_HISTORY] if local_counts else services


def _askable_catalogues(settings) -> list[str]:
    """The catalogues this instance can be asked a season's length of, in declared
    order — a service whose catalogue credential is missing is not offered
    because naming it would be a preference nothing could act on."""
    return [str(source) for source, provider in providers.registered().items()
            if provider.detail_port is not None
            and provider.detail_port.catalogue_configured(settings)]


def build(prefs: source_prefs.SourcePrefs, linked: set[str], settings, *,
          withheld: frozenset[str] = frozenset(),
          forgettable: list[tuple[str, int]] = (),
          local_counts: bool = False) -> Panel:
    """The dialog's context from the account's preferences, the services it has
    linked, the settings its catalogues are asked under, the linked services
    withheld until the Replace question is answered (history_passes.withheld),
    the unlinked ones still holding plays (history_forgetting.forgettable) and
    whether the app's own history counts for the account (`local_counts`).

    EACH LIST IS ORDERED THROUGH THE FUNCTION THAT ACTS ON IT
    (`SourcePrefs.tracker_order`, `totals_order`) rather than by reading the
    stored list here: a screen with its own reading of a preference could
    disagree with the code acting on it, and a viewer would have no way to tell
    which was lying. A press reorders what was drawn.

    THE RETIRED LIST IS NOT NARROWED TO WHAT IS LINKED, and narrowing it would
    remove the only row that matters: the service somebody wants to retire is
    almost always one they have ALREADY unlinked, which is what left its numbers
    stranded and every row amber in the first place. NOR TO SERVICES THAT HAVE
    CONTRIBUTED — that fact is the tracker's own watch state, and a switch over a
    service that contributed nothing simply does nothing.
    """
    trackers = _deciding(linked, local_counts)
    catalogues = _askable_catalogues(settings)
    return Panel(
        prefs=prefs,
        orders={
            "tracker_order": (_history_entries(prefs.tracker_order(trackers))
                              if len(trackers) > 1 else []),
            "season_totals": (_entries(prefs.totals_order(catalogues))
                              if len(catalogues) > 1 else []),
        },
        retirable=[
            {"source": str(source), "label": provider.label,
             "linked": str(source) in linked, "counted": prefs.counts_tracker(source)}
            for source, provider in providers.registered().items()
            if str(source) in providers.tracker_sources()
        ],
        rereadable=_history_entries(name for name, source in providers.history_sources().items()
                                    if source.declared.has_remote_pass and name in linked
                                    and name not in withheld),
        forgettable=[{"source": source, "label": providers.history_sources()[source].label,
                      "count": count} for source, count in forgettable],
    )


def reread_sentence(started: list[str], busy: list[str]) -> str:
    """What the history section says after "Re-read my whole history": which
    services began reading, and which are busy reading already."""
    def names(sources: list[str]) -> str:
        return " and ".join(providers.registered()[source].label for source in sources)
    parts = []
    if started:
        parts.append(f"Reading your whole {names(started)} history again — it takes a minute "
                     "or two.")
    if busy:
        parts.append(f"{names(busy)} {'is' if len(busy) == 1 else 'are'} still reading your "
                     "history; try again once it is done.")
    return " ".join(parts) or "There is no linked history to read again."


async def load(user_id: int, settings) -> Panel:
    """The dialog's context for `user_id`, from what is stored now."""
    linked = {row["provider"] for row in await auth.list_identities(user_id)}
    counting = await watch_history.history_sources(settings, user_id)
    panel = build(await source_prefs.load(user_id), linked, settings,
                  withheld=await history_passes.withheld(user_id),
                  forgettable=await history_forgetting.forgettable(user_id, linked),
                  local_counts=providers.LOCAL_HISTORY in counting)
    return dataclasses.replace(panel, progress=reading_now(user_id, settings))


class Reading(NamedTuple):
    """The status block alone, as its two-second asking draws it — the part of
    the dialog's context it reads, without the rest of the dialog's reads."""
    progress: list[StatusLine]

    @property
    def reading(self) -> bool:
        return any(line.running for line in self.progress)


def reading_now(user_id: int, settings) -> list[StatusLine]:
    """`user_id`'s long reads as the status line says them, now."""
    return status_lines(history_passes.progress(user_id), watch_history.viewer_tz(settings))


async def move(user_id: int, settings, kind: str, source: str, direction: str) -> str:
    """Move `source` one place up or down in the list `kind` names, and save the
    whole list. Returns the sentence a refusal says, or "" when it moved.

    A MOVE, NOT THE WHOLE LIST FROM THE BROWSER. The server takes the list it
    would draw, moves the named service and stores the result, so the order a
    press starts from is the stored one rather than whatever another tab's page
    was left showing.

    STORED WHOLE rather than as "promote this one", because that is what it means:
    with a third service registered, "Simkl first" says nothing about the other
    two. `source_prefs.save` is what refuses a name this app has never heard of
    and one named twice.
    """
    field = ORDER_FIELDS.get(kind)
    if field is None:
        return "There is no such list."
    panel = await load(user_id, settings)
    names = [entry["source"] for entry in panel.orders[kind]]
    step = {"up": -1, "down": 1}.get(direction)
    if source not in names or step is None or not 0 <= names.index(source) + step < len(names):
        return "That service cannot move that way."
    at = names.index(source)
    names[at], names[at + step] = names[at + step], names[at]
    try:
        await source_prefs.save(dataclasses.replace(panel.prefs, **{field: names}))
    except ValueError as exc:
        return str(exc)
    return ""


async def set_retired(user_id: int, counted: dict[str, bool]) -> str:
    """State which services' stored numbers this account still counts. Returns the
    sentence a refusal says, or "" when it was saved.

    THE WHOLE SET IS THE ANSWER, like the orders and for the same reason: "retire
    this one" says nothing about the others. Every tracker service has to be
    mentioned — one the body does not name is a page that did not draw it, not a
    person who unticked it, and is refused rather than read as retired.

    NOTHING IS DELETED, HERE OR ANYWHERE THIS REACHES. The numbers stay where they
    are and the rows mark them "retired, not counted", because un-retiring has to
    be able to put them straight back. A FROZEN MONTH IS NOT TOUCHED AT ALL: what
    a month recorded is not a live claim.
    """
    trackers = [str(source) for source in providers.registered()
                if str(source) in providers.tracker_sources()]
    unknown = sorted(set(counted) - set(trackers))
    if unknown:
        return f"Unknown service: {', '.join(unknown)}."
    if any(name not in counted for name in trackers):
        return "Every service has to be stated. Reload the page and try again."
    prefs = await source_prefs.load(user_id)
    try:
        await source_prefs.save(dataclasses.replace(
            prefs, tracker_retired=[name for name in trackers if not counted[name]]))
    except ValueError as exc:
        return str(exc)
    return ""
