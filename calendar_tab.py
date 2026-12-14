"""
calendar_tab.py - the CALENDAR tab's logic: what's coming up, and turning typed plans into Google Calendar events.
No drawing here (hub.py draws the tab) and no sentence-reading rules (calendar_parse.py has those).

    you type "CS31 hw due Friday 11pm"
          │  PARSE
          ▼
    calendar_parse.parse() ──▶ drafts (shown as cards, you check them: "show me first")
          │  ADD TO CALENDAR
          ▼
    google_connect.call("POST", ...) ──▶ Google Calendar ──▶ the agenda refreshes and shows it

Slow things (talking to Google) run in a background thread, so the window never freezes. The tab's state lives in
`tab` below, and hub.py reads it every time it draws.

Try it from Terminal (after connecting Google in Settings):   python calendar_tab.py
"""

import os
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from datetime import time as TimeOfDay     # a time of day, like 6:00 pm (plain `time` is the clock module above)

import calendar_parse as cp
import google_connect as gc
from google_connect import GoogleError

AGENDA_DAYS = 4                  # the agenda shows today and the next 3 days
REFRESH_SECONDS = 300            # re-check Google every 5 minutes while the tab is open
MAX_EVENTS = 100                 # never ask Google for more than this many at once
MAX_TYPED = 2000                 # how many characters the type-your-plans box holds
SEARCH_DAYS = 14                 # delete_event looks this far ahead when no day is given
MATCHES_LISTED = 5               # how many matches it names when it can't tell which one you mean
CARDS_SHOWN = 3                  # draft cards the tab shows at once. ADD sends only these, so nothing goes unseen
EVENTS_PATH = "/calendars/primary/events"


@dataclass(frozen=True)
class Event:
    """One event in the agenda. start is a plain local time (all-day events start at midnight)."""
    title: str
    start: datetime
    all_day: bool
    repeats: bool                # part of a repeating event (the agenda draws a dot)
    id: str = ""                 # Google's name for it, needed to delete it ("" = unknown)


class Tab:
    """Everything the CALENDAR tab shows. Lists are tuples and get replaced whole, never changed in place, so a
    background thread and the drawing code can't catch each other halfway through a change."""
    def __init__(self):
        self.typed = ""                  # what's in the type-your-plans box
        self.drafts: tuple = ()          # calendar_parse.Draft cards, not added yet
        self.events: tuple = ()          # the agenda (Event)
        self.agenda_error = ""           # why the agenda couldn't load ("" = it's fine)
        self.note = ""                   # one line about the last PARSE / ADD ("Added 2 events ...")
        self.loading = False             # asking Google for the agenda right now
        self.adding = False              # sending drafts to Google right now
        self.loaded_at = 0.0             # when the agenda last loaded (time.time()), 0 = never


tab = Tab()


def in_background(job) -> None:
    """Run job() in its own thread. (Tests swap this for "run it right now".)"""
    threading.Thread(target=job, daemon=True).start()


# ---- reading Google ----------------------------------------------------------------------------------
def read_event(item: dict, here: tzinfo | None = None) -> Event | None:
    """One event from Google's reply, or None if it's missing its start. `here` is the time zone to show it in
    (None = this Mac's)."""
    start = item.get("start", {})
    try:
        if "dateTime" in start:          # a timed event, e.g. "2026-12-14T14:00:00-08:00"
            when = datetime.fromisoformat(start["dateTime"]).astimezone(here).replace(tzinfo=None)
            all_day = False
        elif "date" in start:            # an all-day event, e.g. "2026-12-15"
            when, all_day = datetime.fromisoformat(start["date"]), True
        else:
            return None
    except ValueError:
        return None
    return Event(item.get("summary") or "(no title)", when, all_day, "recurringEventId" in item, item.get("id", ""))


def fetch_agenda(now: datetime, days: int = AGENDA_DAYS) -> list[Event]:
    """Events from the start of today until `days` days later, in order. Raises GoogleError."""
    first = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone()   # local midnight, with its zone
    found = gc.call("GET", EVENTS_PATH, timeMin=first.isoformat(), timeMax=(first + timedelta(days=days)).isoformat(),
                    singleEvents="true", orderBy="startTime", maxResults=MAX_EVENTS)
    events = (read_event(item) for item in found.get("items", []))
    return [event for event in events if event is not None]


def refresh(force: bool = False) -> None:
    """Load the agenda again in the background, if it's been REFRESH_SECONDS (or force=True)."""
    if tab.loading or (not force and time.time() - tab.loaded_at < REFRESH_SECONDS):
        return                           # the cheap checks first: the hub asks 30 times a second
    if not gc.connected():               # (this one reads google_keys.json from disk)
        return
    tab.loading = True
    in_background(_load)


def _load() -> None:
    try:
        tab.events = tuple(fetch_agenda(datetime.now()))
        tab.agenda_error = ""
    except GoogleError as err:
        tab.agenda_error = str(err)
    except Exception as err:             # anything unexpected: say so, never a silent empty agenda
        tab.agenda_error = f"something unexpected went wrong ({err})"
    finally:
        tab.loading, tab.loaded_at = False, time.time()


# ---- words for the agenda ----------------------------------------------------------------------------
def day_label(day: date, now: datetime) -> str:
    """TODAY / TOMORROW / WED DEC 16."""
    gap = (day - now.date()).days
    if gap == 0:
        return "TODAY"
    if gap == 1:
        return "TOMORROW"
    return day.strftime("%a %b %d").upper().replace(" 0", " ")


def clock(moment: datetime) -> str:
    """'2:00 pm' (no leading zero)."""
    return moment.strftime("%I:%M %p").lstrip("0").lower()


def time_text(event: Event) -> str:
    """'2:00 pm', or 'all day'."""
    return "all day" if event.all_day else clock(event.start)


def draft_when(draft: cp.Draft) -> str:
    """A draft card's second line: 'Fri Dec 18, 3:00 pm - 4:00 pm', plus how it repeats, if it does."""
    when = f"{draft.start:%a %b} {draft.start.day}, {clock(draft.start)} - {clock(draft.end)}"
    return f"{when}  |  {cp.recurrence_summary(draft.rrule)}" if draft.rrule else when


def list_events(days: int = 3, now: datetime | None = None) -> str:
    """The next few days as one sentence, e.g. 'Today: 2:00 pm Discussion. Tomorrow: all day Exam.'"""
    now = now or datetime.now()
    try:
        events = fetch_agenda(now, max(1, min(int(days), 14)))
    except GoogleError as err:
        return f"Couldn't read your calendar: {str(err).rstrip('.')}."
    if not events:
        return f"Nothing on your calendar in the next {days} days."
    by_day: dict[date, list[str]] = {}
    for event in events:
        by_day.setdefault(event.start.date(), []).append(f"{time_text(event)} {event.title}")
    return " ".join(f"{day_label(day, now).capitalize()}: {', '.join(items)}." for day, items in by_day.items())


# ---- the type-your-plans box ---------------------------------------------------------------------------
def type_text(chars: str) -> None:
    """Typed or pasted characters. Keeps letters and new lines; drops tabs, Esc and other control keys."""
    kept = "".join(c for c in chars if c == "\n" or c.isprintable())
    tab.typed = (tab.typed + kept)[:MAX_TYPED]


def backspace() -> None:
    tab.typed = tab.typed[:-1]


# ---- drafts ------------------------------------------------------------------------------------------
def draft_from(text: str, now: datetime | None = None) -> str:
    """Turn sentences into draft cards (added to any already there). Returns a sentence saying what happened."""
    new = tuple(cp.parse(text, now))
    if not new:
        return "Type a plan first, like: CS31 hw due Friday 11pm"
    tab.drafts = tab.drafts + new
    review = sum(d.needs_review for d in new)
    said = f"Made {len(new)} draft{'s' if len(new) != 1 else ''}. Check them, then press ADD TO CALENDAR."
    if review:
        said += f" {review} NEEDS REVIEW: I couldn't read a date or time there."
    tab.note = said
    return said


def parse_typed(now: datetime | None = None) -> str:
    """PARSE: the box's text becomes drafts, and the box empties."""
    said = draft_from(tab.typed, now)
    if tab.drafts:
        tab.typed = ""
    return said


def remove_draft(index: int) -> None:
    if 0 <= index < len(tab.drafts):
        tab.drafts = tab.drafts[:index] + tab.drafts[index + 1:]


def edit_draft(index: int) -> None:
    """EDIT: put the draft's sentence back in the box (to fix and PARSE again), and take the card away."""
    if 0 <= index < len(tab.drafts):
        raw = tab.drafts[index].raw
        tab.typed = (tab.typed + "\n" if tab.typed else "") + raw
        remove_draft(index)


# ---- adding to Google ----------------------------------------------------------------------------------
def local_zone() -> str:
    """This Mac's time zone name, like "America/Los_Angeles" ("" if it can't tell). macOS keeps it as a link:
    /etc/localtime -> /var/db/timezone/zoneinfo/America/Los_Angeles."""
    target = os.path.realpath("/etc/localtime")
    return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else ""


def _when(moment: datetime, zone: str) -> dict:
    """Google's start/end. With a zone name: the plain local time plus the name (repeats follow daylight saving).
    Without one: the exact moment with its offset, e.g. 15:00:00-08:00."""
    if zone:
        return {"dateTime": moment.isoformat(timespec="seconds"), "timeZone": zone}
    return {"dateTime": moment.astimezone().isoformat(timespec="seconds"), "timeZone": "UTC"}


def event_body(draft: cp.Draft, zone: str) -> dict:
    """What we send Google to make one event."""
    body = {"summary": draft.title, "start": _when(draft.start, zone), "end": _when(draft.end, zone)}
    if draft.rrule:
        body["recurrence"] = [draft.rrule]
    return body


def add_all() -> str:
    """ADD TO CALENDAR: send the drafts you can see (the first CARDS_SHOWN) to Google, in the background.
    The rest move up to be checked next. Returns right away with a sentence, also shown as the tab's note."""
    batch = tab.drafts[:CARDS_SHOWN]
    refusal = _why_not_add(batch)
    if refusal:
        tab.note = refusal
        return refusal
    said = f"Adding {len(batch)} event{'s' if len(batch) != 1 else ''} to Google Calendar..."
    tab.note, tab.adding = said, True                # BEFORE the thread starts, so its result note always wins
    in_background(lambda: _add(batch))
    return said


def _why_not_add(batch: tuple) -> str:
    """Why ADD can't run right now, or "" if it can."""
    if not batch:
        return "No drafts to add. Type a plan and press PARSE first."
    if not gc.connected():
        return "Google Calendar isn't connected yet. Press CONNECT GOOGLE CALENDAR."
    if any(d.needs_review for d in batch):
        return "Fix or remove the drafts marked NEEDS REVIEW first."
    if tab.adding:
        return "Already adding, one moment."
    return ""


def _add(batch: tuple) -> None:
    zone, failed, problem = local_zone(), [], ""
    try:
        for draft in batch:
            try:
                gc.call("POST", EVENTS_PATH, event_body(draft, zone))
            except GoogleError as err:
                failed.append(draft)                 # keep it as a card, so nothing you typed is lost
                problem = str(err)
            except Exception as err:                 # anything unexpected: same, with a plain message
                failed.append(draft)
                problem = f"something unexpected went wrong ({err})"
        added = len(batch) - len(failed)
        # The batch's cards can't change while adding (EDIT / REMOVE are hidden), but new drafts may have been
        # PARSEd meanwhile: keep those, after the ones that failed.
        tab.drafts = tuple(failed) + tab.drafts[len(batch):]
        note = f"Added {added} event{'s' if added != 1 else ''} to Google Calendar."
        if failed:
            note += f" {len(failed)} didn't go in ({problem}); still shown below."
        tab.note = note
    finally:
        tab.adding = False
    refresh(force=True)                              # show the new events in the agenda


# ---- adding from Rex (Rex's add_event tool; tools.py puts it on the menu) ------------------------------------
# Hoyu's call (2026-12-14): Rex adds straight away, no draft card. Rex's reply names the exact day and time, so a
# wrong guess is easy to spot, and delete_event undoes it. The model splits the sentence into title / day / times
# (it's good at words); this code works out the dates (it knows today's date, the model doesn't).
CLOCK_FORMATS = ("%I%p", "%I:%M%p", "%H:%M")     # 6pm, 6:30pm, 18:00 (after spaces and dots are removed)
CLOCK_WORDS = {"noon": TimeOfDay(12, 0), "midday": TimeOfDay(12, 0), "midnight": TimeOfDay(0, 0)}


def read_clock(spoken: str) -> TimeOfDay | None:
    """'6pm' / '6:30 P.M.' / '18:00' / 'noon' -> a time. None if unclear (a bare '6' could be am or pm)."""
    squashed = spoken.lower().replace(" ", "").replace(".", "")
    if squashed in CLOCK_WORDS:
        return CLOCK_WORDS[squashed]
    for layout in CLOCK_FORMATS:
        try:
            return datetime.strptime(squashed, layout).time()
        except ValueError:
            pass                                 # not this layout: try the next one
    return None


def add_event(title: str, day: str = "", start: str = "", end: str = "") -> str:
    """Add one event to the user's Google Calendar right away. Use this to add events, never a Google Calendar link.
    Split what the user said into the parts below; don't work out dates yourself.

    Args:
        title: Just the event's name, for example "date with Steffie" or "CS31 homework due".
        day: Which day, in the user's words, for example "tonight", "tomorrow", "Friday", or "Dec 18". Empty = today.
        start: When it starts, for example "6pm" or "6:30 pm". Leave it empty for an all-day event.
        end: When it ends, for example "8pm". Leave it empty if the user didn't say (it lasts one hour).
    """
    if not title.strip():
        return "Couldn't add: what's the event called?"
    if end.strip() and not start.strip():
        return "Couldn't add: there's an end time but no start time. When does it start?"
    if not gc.connected():
        return "Couldn't add: Google Calendar isn't connected yet. Press CONNECT in Settings."
    now = _now()
    on = cp.parse_date(day, now) if day.strip() else now.date()
    if on is None:
        return f"Couldn't tell which day '{day}' means. Try 'tomorrow', 'Friday', or 'Dec 18'."
    times = [read_clock(t) if t.strip() else None for t in (start, end)]
    for spoken, read in zip((start, end), times):
        if spoken.strip() and read is None:
            return f"Couldn't tell what time '{spoken}' means. Try '6pm' or '6:30 pm'."
    body, said = _new_event(title.strip(), on, *times)
    try:
        gc.call("POST", EVENTS_PATH, body)
    except GoogleError as err:
        return f"Couldn't add '{title.strip()}': {str(err).rstrip('.')}."
    return f"Added '{title.strip()}' on {said}."


def _new_event(title: str, on: date, start: TimeOfDay | None, end: TimeOfDay | None) -> tuple[dict, str]:
    """What we send Google, and how the reply says when ('Mon Dec 14, 6:00 pm - 8:00 pm')."""
    if start is None:                            # all day. Google's all-day end is the day AFTER (it's exclusive)
        after = on + timedelta(days=1)
        body = {"summary": title, "start": {"date": on.isoformat()}, "end": {"date": after.isoformat()}}
        return body, f"{_day_text(on)}, all day"
    first = datetime.combine(on, start)
    last = datetime.combine(on, end) if end else first + cp.DEFAULT_LENGTH
    if last <= first:                            # "11pm to 1am" ends the next day
        last += timedelta(days=1)
    zone = local_zone()
    body = {"summary": title, "start": _when(first, zone), "end": _when(last, zone)}
    return body, f"{_day_text(on)}, {clock(first)} - {clock(last)}"


# ---- deleting (Rex's delete_event tool; tools.py puts it on the menu) ----------------------------------------
#   "delete the dentist on Friday"
#        │  find events whose title matches, on that day (or in the next SEARCH_DAYS)
#        ▼
#   exactly one? ──no──▶ a sentence: "Nothing called..." / "Didn't delete anything: 2 match..."
#        │ yes
#        ▼
#   confirm_box.ask("Delete 'Dentist' on Fri Dec 18, 3:00 pm?")  ──no──▶ "Didn't delete..."
#        │ yes
#        ▼
#   Google: DELETE that one event
def _now() -> datetime:
    """The time right now. (Its own function so tests can pretend it's a fixed day.)"""
    return datetime.now()


def delete_event(title: str, day: str = "") -> str:
    """Delete one event from the user's Google Calendar, found by its title. Before anything is deleted, a FIVES
    box pops up on screen and the user types their passcode there. You never need, ask for, or see the passcode.
    For a repeating event, only that one day's copy is deleted.

    Args:
        title: The event's title, or part of it, for example "dentist" or "CS31 lecture".
        day: Which day it's on, in plain words, for example "tomorrow", "Friday", or "Dec 18". Leave it empty to
            look through the next two weeks.
    """
    if not title.strip():
        return "Couldn't delete: which event? Say its title."
    if not gc.connected():
        return "Couldn't delete: Google Calendar isn't connected yet. Press CONNECT in Settings."
    now = _now()
    on = cp.parse_date(day, now) if day.strip() else None
    if day.strip() and on is None:
        return f"Couldn't tell which day '{day}' means. Try 'tomorrow', 'Friday', or 'Dec 18'."
    try:
        if on:
            found = fetch_agenda(datetime.combine(on, datetime.min.time()), days=1)
        else:
            found = fetch_agenda(now, days=SEARCH_DAYS)
    except GoogleError as err:
        return f"Couldn't read your calendar: {str(err).rstrip('.')}."
    return _delete_one(title, _matching(found, title), on)


def _matching(events: list[Event], title: str) -> list[Event]:
    """Events with exactly that title (any capitals). If there are none, events whose title contains it."""
    wanted = title.strip().lower()
    exact = [e for e in events if e.title.lower() == wanted]
    return exact or [e for e in events if wanted in e.title.lower()]


def _delete_one(title: str, matches: list[Event], on: date | None) -> str:
    """Delete matches[0] after the passcode box, but only if it's the ONLY match (never guess which one)."""
    if not matches:
        where = f"on {_day_text(on)}" if on else f"in the next {SEARCH_DAYS} days"
        return f"Nothing called '{title.strip()}' on your calendar {where}."
    if len(matches) > 1:
        names = "; ".join(_describe(e) for e in matches[:MATCHES_LISTED])
        return (f"Didn't delete anything: {len(matches)} events match '{title.strip()}' ({names}). "
                "Say which day, or the full title.")
    event = matches[0]
    if not event.id:
        return f"Couldn't delete '{event.title}': Google didn't say which event it is."
    # The box shows the EXACT title and day, so a wrong match gets caught by the person, not deleted
    just_one = " Just this one; the other repeats stay." if event.repeats else ""
    # Imported here, not at the top: confirm_box defines window classes (like Ticker) that clash with hub.py's
    # when the FIVES window loads this file. Only one class per name is allowed in a program.
    import confirm_box
    if not confirm_box.ask(f"Delete {_describe(event)}?{just_one}"):
        return f"Didn't delete '{event.title}': it wasn't confirmed in the passcode box."
    try:
        gc.call("DELETE", f"{EVENTS_PATH}/{urllib.parse.quote(event.id, safe='')}")
    except GoogleError as err:
        return f"Couldn't delete '{event.title}': {str(err).rstrip('.')}."
    if event.repeats:                                # one day's copy doesn't go to the Bin, so don't promise it
        return f"Deleted {_describe(event)}. The other repeats are still there."
    return f"Deleted {_describe(event)}. Google Calendar keeps it in its Bin for 30 days if you want it back."


def _day_text(day: date) -> str:
    """'Fri Dec 18' (no leading zero)."""
    return f"{day:%a %b} {day.day}"


def _describe(event: Event) -> str:
    """"'Dentist' on Fri Dec 18, 3:00 pm" """
    return f"'{event.title}' on {_day_text(event.start.date())}, {time_text(event)}"


if __name__ == "__main__":
    print(list_events(AGENDA_DAYS))
