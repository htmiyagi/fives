"""
Tests for calendar_tab.py (the CALENDAR tab's logic). No internet: every Google call is a fake (mock.patch on
google_connect), and background threads are swapped for "just run it now" so the tests don't have to wait.

Run them:   .venv/bin/python -m unittest test_calendar_tab -v
"""

import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import calendar_parse as cp
import calendar_tab as ct
import confirm_box
from google_connect import GoogleError

NOW = datetime(2026, 12, 14, 9, 0)      # a Monday morning


def google_event(title, start, all_day=False, repeats=False):
    """What Google sends back for one event (only the parts we read)."""
    when = {"date": start} if all_day else {"dateTime": start}
    item = {"summary": title, "start": when}
    if repeats:
        item["recurringEventId"] = "abc"
    return item


class Base(unittest.TestCase):
    def setUp(self):
        ct.tab = ct.Tab()                                           # a fresh, empty tab for every test
        now_thread = mock.patch.object(ct, "in_background", side_effect=lambda job: job())
        now_thread.start()
        self.addCleanup(now_thread.stop)
        connected = mock.patch.object(ct.gc, "connected", return_value=True)
        connected.start()
        self.addCleanup(connected.stop)

    def fake(self, thing, name, **how):
        """Swap thing.name for a fake for this one test (undone afterwards)."""
        patcher = mock.patch.object(thing, name, **how)
        self.addCleanup(patcher.stop)
        return patcher.start()


class ReadingGoogle(Base):
    def test_timed_event(self):
        event = ct.read_event(google_event("Discussion", "2026-12-14T14:00:00-08:00"), here=timezone(timedelta(hours=-8)))
        self.assertEqual((event.title, event.start, event.all_day), ("Discussion", datetime(2026, 12, 14, 14, 0), False))

    def test_all_day_event(self):
        event = ct.read_event(google_event("Finals week", "2026-12-15", all_day=True))
        self.assertEqual((event.start, event.all_day), (datetime(2026, 12, 15), True))

    def test_recurring_gets_the_dot(self):
        self.assertTrue(ct.read_event(google_event("Gym", "2026-12-15", all_day=True, repeats=True)).repeats)

    def test_no_title_and_broken_items(self):
        self.assertEqual(ct.read_event({"start": {"date": "2026-12-15"}}).title, "(no title)")
        self.assertIsNone(ct.read_event({"summary": "x"}))                  # no start at all: skipped, not a crash
        self.assertIsNone(ct.read_event({"start": {"dateTime": "not a date"}}))

    def test_agenda_asks_for_the_right_days_in_order(self):
        reply = {"items": [google_event("Exam", "2026-12-15", all_day=True)]}
        with mock.patch.object(ct.gc, "call", return_value=reply) as called:
            events = ct.fetch_agenda(NOW, days=3)
        self.assertEqual([e.title for e in events], ["Exam"])
        params = called.call_args.kwargs
        self.assertEqual((params["singleEvents"], params["orderBy"]), ("true", "startTime"))
        self.assertTrue(params["timeMin"].startswith("2026-12-14T00:00:00"))   # from the start of today...
        self.assertTrue(params["timeMax"].startswith("2026-12-17T00:00:00"))   # ...for 3 whole days


class Agenda(Base):
    def test_refresh_fills_the_agenda(self):
        with mock.patch.object(ct, "fetch_agenda", return_value=[ct.Event("Exam", NOW, False, False)]):
            ct.refresh(force=True)
        self.assertEqual(len(ct.tab.events), 1)
        self.assertFalse(ct.tab.loading)

    def test_refresh_waits_between_checks(self):
        with mock.patch.object(ct, "fetch_agenda", return_value=[]) as fetch:
            ct.refresh(force=True)
            ct.refresh()                                            # too soon: no second trip to Google
        self.assertEqual(fetch.call_count, 1)

    def test_google_error_becomes_a_message(self):
        with mock.patch.object(ct, "fetch_agenda", side_effect=GoogleError("couldn't reach Google")):
            ct.refresh(force=True)
        self.assertEqual(ct.tab.agenda_error, "couldn't reach Google")
        self.assertFalse(ct.tab.loading)

    def test_not_connected_does_nothing(self):
        with mock.patch.object(ct.gc, "connected", return_value=False), \
                mock.patch.object(ct, "fetch_agenda") as fetch:
            ct.refresh(force=True)
        fetch.assert_not_called()

    def test_list_events_sentence(self):
        events = [ct.Event("Discussion", datetime(2026, 12, 14, 14, 0), False, True),
                  ct.Event("Exam", datetime(2026, 12, 15), True, False)]
        with mock.patch.object(ct, "fetch_agenda", return_value=events):
            said = ct.list_events(3, now=NOW)
        self.assertEqual(said, "Today: 2:00 pm Discussion. Tomorrow: all day Exam.")

    def test_list_events_when_empty_or_broken(self):
        with mock.patch.object(ct, "fetch_agenda", return_value=[]):
            self.assertIn("Nothing", ct.list_events(3, now=NOW))
        with mock.patch.object(ct, "fetch_agenda", side_effect=GoogleError("Google said no")):
            self.assertEqual(ct.list_events(3, now=NOW), "Couldn't read your calendar: Google said no.")

    def test_day_labels(self):
        self.assertEqual(ct.day_label(date(2026, 12, 14), NOW), "TODAY")
        self.assertEqual(ct.day_label(date(2026, 12, 15), NOW), "TOMORROW")
        self.assertEqual(ct.day_label(date(2026, 12, 16), NOW), "WED DEC 16")


class Typing(Base):
    def test_typing_and_backspace(self):
        ct.type_text("CS31 hw")
        ct.backspace()
        self.assertEqual(ct.tab.typed, "CS31 h")

    def test_control_characters_are_dropped_but_new_lines_stay(self):
        ct.type_text("a\x1b\tb\nc")
        self.assertEqual(ct.tab.typed, "ab\nc")

    def test_the_box_has_a_limit(self):
        ct.type_text("x" * (ct.MAX_TYPED + 50))
        self.assertEqual(len(ct.tab.typed), ct.MAX_TYPED)


class Drafts(Base):
    def test_parse_turns_lines_into_drafts_and_empties_the_box(self):
        ct.type_text("CS31 hw due Friday 11pm\nDiscussion every Mon/Wed 2pm until Dec 5")
        said = ct.parse_typed(now=NOW)
        self.assertEqual([d.title for d in ct.tab.drafts], ["CS31 hw due", "Discussion"])
        self.assertEqual(ct.tab.typed, "")
        self.assertIn("2 drafts", said)

    def test_parse_with_nothing_typed(self):
        self.assertIn("Type", ct.parse_typed(now=NOW))
        self.assertEqual(ct.tab.drafts, ())

    def test_remove_and_edit(self):
        ct.draft_from("Gym tomorrow 7am; Lunch with Sam Friday noon", now=NOW)
        ct.edit_draft(0)                                            # its sentence goes back in the box to fix
        self.assertEqual(ct.tab.typed, "Gym tomorrow 7am")
        self.assertEqual([d.title for d in ct.tab.drafts], ["Lunch with Sam"])
        ct.remove_draft(0)
        self.assertEqual(ct.tab.drafts, ())
        ct.remove_draft(5)                                          # a stale click: ignored, no crash

    def test_google_event_body(self):
        draft = cp.parse("Discussion every Mon/Wed 2pm until Dec 5", now=NOW)[0]
        body = ct.event_body(draft, "America/Los_Angeles")
        self.assertEqual(body["summary"], "Discussion")
        self.assertEqual(body["start"], {"dateTime": "2026-12-14T14:00:00", "timeZone": "America/Los_Angeles"})
        self.assertEqual(body["recurrence"], [draft.rrule])

    def test_card_line(self):
        self.assertEqual(ct.draft_when(cp.parse("Dentist Friday 3pm", now=NOW)[0]), "Fri Dec 18, 3:00 pm - 4:00 pm")
        repeating = ct.draft_when(cp.parse("Discussion every Mon/Wed 2pm until Dec 5", now=NOW)[0])
        self.assertTrue(repeating.startswith("Mon Dec 14, 2:00 pm - 3:00 pm  |  Weekly"), repeating)

    def test_one_time_event_has_no_recurrence(self):
        body = ct.event_body(cp.parse("Dentist Friday 3pm", now=NOW)[0], "America/Los_Angeles")
        self.assertNotIn("recurrence", body)


class Adding(Base):
    def test_add_sends_each_draft_and_clears_them(self):
        ct.draft_from("Gym tomorrow 7am; Dentist Friday 3pm", now=NOW)
        with mock.patch.object(ct.gc, "call", return_value={}) as called, \
                mock.patch.object(ct, "refresh") as refreshed:
            said = ct.add_all()
        self.assertEqual(called.call_count, 2)
        self.assertEqual(called.call_args.args[:2], ("POST", "/calendars/primary/events"))
        self.assertEqual(ct.tab.drafts, ())
        self.assertEqual(ct.tab.note, "Added 2 events to Google Calendar.")
        self.assertIn("Adding 2", said)
        refreshed.assert_called_once_with(force=True)               # so the new events show up in the agenda

    def test_a_failed_draft_stays_so_nothing_is_lost(self):
        ct.draft_from("Gym tomorrow 7am; Dentist Friday 3pm", now=NOW)
        with mock.patch.object(ct.gc, "call", side_effect=[{}, GoogleError("Google said no (400)")]), \
                mock.patch.object(ct, "refresh"):
            ct.add_all()
        self.assertEqual([d.title for d in ct.tab.drafts], ["Dentist"])
        self.assertIn("Added 1", ct.tab.note)
        self.assertIn("Google said no (400)", ct.tab.note)

    def test_only_the_cards_you_can_see_are_sent(self):
        ct.draft_from("A tomorrow 7am; B tomorrow 8am; C tomorrow 9am; D tomorrow 10am; asdf qwerty", now=NOW)
        with mock.patch.object(ct.gc, "call", return_value={}) as called, mock.patch.object(ct, "refresh"):
            ct.add_all()                                            # the hidden NEEDS REVIEW one doesn't block
        self.assertEqual(called.call_count, ct.CARDS_SHOWN)
        self.assertEqual([d.title for d in ct.tab.drafts][0], "D")   # the rest moved up, to check next

    def test_plans_parsed_while_adding_are_kept(self):
        ct.draft_from("Gym tomorrow 7am", now=NOW)
        def google_answers(*_):
            ct.draft_from("Dentist Friday 3pm", now=NOW)            # typed while the send was still going
            return {}
        with mock.patch.object(ct.gc, "call", side_effect=google_answers), mock.patch.object(ct, "refresh"):
            ct.add_all()
        self.assertEqual([d.title for d in ct.tab.drafts], ["Dentist"])

    def test_unexpected_errors_become_messages(self):
        with mock.patch.object(ct, "fetch_agenda", side_effect=KeyError("items")):
            ct.refresh(force=True)
        self.assertIn("unexpected", ct.tab.agenda_error)
        ct.draft_from("Gym tomorrow 7am", now=NOW)
        with mock.patch.object(ct.gc, "call", side_effect=ValueError("bad reply")), mock.patch.object(ct, "refresh"):
            ct.add_all()
        self.assertEqual(len(ct.tab.drafts), 1)
        self.assertIn("unexpected", ct.tab.note)

    def test_needs_review_blocks_adding(self):
        ct.draft_from("asdf qwerty", now=NOW)
        self.assertTrue(ct.tab.drafts[0].needs_review)
        with mock.patch.object(ct.gc, "call") as called:
            said = ct.add_all()
        called.assert_not_called()
        self.assertIn("NEEDS REVIEW", said)

    def test_nothing_to_add_and_not_connected(self):
        self.assertIn("No drafts", ct.add_all())
        ct.draft_from("Gym tomorrow 7am", now=NOW)
        with mock.patch.object(ct.gc, "connected", return_value=False):
            self.assertIn("isn't connected", ct.add_all())


class Actions(Base):
    def test_add_events_only_makes_drafts(self):
        import actions
        with mock.patch.object(ct.gc, "call") as called:
            said = actions.run("add_events", text="Gym tomorrow 7am")
        called.assert_not_called()                                  # show me first: nothing reached Google
        self.assertEqual(len(ct.tab.drafts), 1)
        self.assertIn("ADD TO CALENDAR", said)

    def test_calendar_actions_exist_and_never_crash(self):
        import actions
        with mock.patch.object(ct, "fetch_agenda", side_effect=RuntimeError("boom")):
            said = actions.run("list_events", days=2)
        self.assertIn("went wrong", said)
        for name in ("show_calendar", "list_events", "add_events", "parse_plans", "refresh_calendar", "add_drafts",
                     "connect_google"):
            self.assertIn(name, actions.ACTIONS)


class Deleting(Base):
    """delete_event: Rex's tool. Google and the passcode box are fakes; NOW is Monday Dec 14, 9 am."""
    def setUp(self):
        super().setUp()
        self.events = []                                            # what the fake Google calendar holds
        self.deleted = []                                           # ids the fake Google was told to delete
        self.searched = []                                          # the timeMin of each search
        self.box = self.fake(confirm_box, "ask", return_value=True)
        self.fake(ct, "_now", return_value=NOW)
        self.fake(ct.gc, "call", side_effect=self.fake_google)

    def add(self, title, start, event_id, repeats=False):
        item = google_event(title, start, repeats=repeats)
        item["id"] = event_id
        self.events.append(item)

    def fake_google(self, method, path, body=None, **params):
        if method == "DELETE":
            self.deleted.append(path.rsplit("/", 1)[1])
            return {}
        self.searched.append(params["timeMin"])
        return {"items": self.events}

    def test_deletes_only_after_the_box_says_yes(self):
        self.add("Dentist", "2026-12-18T15:00:00", "d1")
        reply = ct.delete_event("dentist")
        self.assertEqual(self.deleted, ["d1"])
        question = self.box.call_args.args[0]
        self.assertIn("'Dentist'", question)                        # the box shows the EXACT title...
        self.assertIn("Fri Dec 18", question)                       # ...and the day, so you know which one
        self.assertTrue(reply.startswith("Deleted 'Dentist'"))

    def test_nothing_is_deleted_when_the_box_says_no(self):
        self.add("Dentist", "2026-12-18T15:00:00", "d1")
        self.box.return_value = False
        reply = ct.delete_event("Dentist")
        self.assertEqual(self.deleted, [])
        self.assertEqual(reply, "Didn't delete 'Dentist': it wasn't confirmed in the passcode box.")

    def test_several_matches_deletes_nothing_and_lists_them(self):
        self.add("Gym", "2026-12-15T07:00:00", "g1")
        self.add("Gym", "2026-12-17T07:00:00", "g2")
        reply = ct.delete_event("gym")
        self.box.assert_not_called()                                # never guess which one
        self.assertEqual(self.deleted, [])
        self.assertTrue(reply.startswith("Didn't delete anything"))
        self.assertIn("Tue Dec 15", reply)
        self.assertIn("Thu Dec 17", reply)

    def test_a_day_narrows_the_search(self):
        self.add("Gym", "2026-12-15T07:00:00", "g1")
        ct.delete_event("gym", day="tomorrow")
        self.assertTrue(self.searched[0].startswith("2026-12-15T00:00:00"))   # only tomorrow was searched
        self.assertEqual(self.deleted, ["g1"])

    def test_exact_title_beats_a_partial_one(self):
        self.add("Gym", "2026-12-15T07:00:00", "g1")
        self.add("Gym with Sam", "2026-12-16T07:00:00", "g2")
        ct.delete_event("gym")
        self.assertEqual(self.deleted, ["g1"])

    def test_part_of_the_title_is_enough(self):
        self.add("CS31 lecture", "2026-12-15T10:00:00", "c1")
        ct.delete_event("cs31")
        self.assertEqual(self.deleted, ["c1"])

    def test_repeating_event_deletes_just_that_one(self):
        self.add("CS31 lecture", "2026-12-15T10:00:00", "c1_20261215T180000Z", repeats=True)
        ct.delete_event("CS31 lecture")
        self.assertIn("Just this one", self.box.call_args.args[0])
        self.assertEqual(self.deleted, ["c1_20261215T180000Z"])

    def test_nothing_called_that(self):
        reply = ct.delete_event("Dentist")
        self.box.assert_not_called()
        self.assertTrue(reply.startswith("Nothing called 'Dentist'"))

    def test_unreadable_day(self):
        reply = ct.delete_event("Gym", day="asdf")
        self.assertTrue(reply.startswith("Couldn't tell which day"))
        self.assertEqual(self.searched, [])

    def test_no_title(self):
        self.assertTrue(ct.delete_event("  ").startswith("Couldn't delete"))
        self.assertEqual(self.searched, [])

    def test_not_connected(self):
        with mock.patch.object(ct.gc, "connected", return_value=False):
            reply = ct.delete_event("Gym")
        self.assertTrue(reply.startswith("Couldn't delete"))
        self.assertIn("isn't connected", reply)
        self.assertEqual(self.searched, [])

    def test_google_saying_no_is_a_sentence(self):
        self.add("Dentist", "2026-12-18T15:00:00", "d1")
        ct.gc.call.side_effect = [{"items": self.events}, GoogleError("Google Calendar said no (410)", 410)]
        reply = ct.delete_event("Dentist")
        self.assertTrue(reply.startswith("Couldn't delete 'Dentist'"))
        self.assertIn("410", reply)

    def test_rex_has_the_tool_and_it_never_crashes(self):
        import tools
        rex_tool = {fn.__name__: fn for fn in tools.TOOLS}["delete_event"]
        ct.gc.call.side_effect = RuntimeError("boom")
        self.assertIn("went wrong", rex_tool("Gym"))


class AddingFromRex(Base):
    """add_event: Rex's tool. The model splits the sentence; the code works out the dates. NOW is Mon Dec 14, 9 am."""
    def setUp(self):
        super().setUp()
        self.sent = []                                              # what the fake Google was asked to add
        self.fake(ct, "_now", return_value=NOW)
        self.fake(ct, "local_zone", return_value="America/Los_Angeles")
        self.fake(ct.gc, "call", side_effect=lambda method, path, body=None, **_: self.sent.append(body) or {})

    def test_timed_event(self):
        reply = ct.add_event("date with Steffie", day="tonight", start="6pm", end="8pm")
        body = self.sent[0]
        self.assertEqual(body["summary"], "date with Steffie")
        self.assertEqual(body["start"]["dateTime"], "2026-12-14T18:00:00")
        self.assertEqual(body["end"]["dateTime"], "2026-12-14T20:00:00")
        self.assertEqual(reply, "Added 'date with Steffie' on Mon Dec 14, 6:00 pm - 8:00 pm.")

    def test_no_end_means_one_hour(self):
        ct.add_event("Dentist", day="Friday", start="3pm")
        self.assertEqual(self.sent[0]["end"]["dateTime"], "2026-12-18T16:00:00")

    def test_ending_after_midnight_ends_the_next_day(self):
        ct.add_event("Party", day="Friday", start="11pm", end="1am")
        self.assertEqual(self.sent[0]["end"]["dateTime"], "2026-12-19T01:00:00")

    def test_no_time_is_an_all_day_event(self):
        reply = ct.add_event("Exam", day="Dec 18")
        self.assertEqual(self.sent[0]["start"], {"date": "2026-12-18"})
        self.assertEqual(self.sent[0]["end"], {"date": "2026-12-19"})      # Google's all-day end is the next day
        self.assertEqual(reply, "Added 'Exam' on Fri Dec 18, all day.")

    def test_no_day_means_today(self):
        ct.add_event("Gym", start="6pm")
        self.assertEqual(self.sent[0]["start"]["dateTime"], "2026-12-14T18:00:00")

    def test_times_in_different_spellings(self):
        for spoken, clock in (("6:30 pm", "18:30"), ("18:00", "18:00"), ("6 P.M.", "18:00"), ("noon", "12:00"),
                              ("7am", "07:00"), ("12am", "00:00")):
            self.assertEqual(ct.read_clock(spoken).strftime("%H:%M"), clock, spoken)
        for unclear in ("6", "sixish", "25:00", ""):
            self.assertIsNone(ct.read_clock(unclear), unclear)

    def test_unclear_day_or_time_adds_nothing(self):
        self.assertTrue(ct.add_event("Gym", day="asdf").startswith("Couldn't tell which day"))
        self.assertTrue(ct.add_event("Gym", start="sixish").startswith("Couldn't tell what time"))
        self.assertTrue(ct.add_event("Gym", start="6pm", end="later").startswith("Couldn't tell what time"))
        self.assertTrue(ct.add_event("Gym", end="8pm").startswith("Couldn't add"))   # an end with no start
        self.assertTrue(ct.add_event("  ", start="6pm").startswith("Couldn't add"))
        self.assertEqual(self.sent, [])

    def test_not_connected(self):
        with mock.patch.object(ct.gc, "connected", return_value=False):
            self.assertIn("isn't connected", ct.add_event("Gym", start="6pm"))
        self.assertEqual(self.sent, [])

    def test_google_saying_no_is_a_sentence(self):
        ct.gc.call.side_effect = GoogleError("Google Calendar said no (400)", 400)
        reply = ct.add_event("Gym", start="6pm")
        self.assertTrue(reply.startswith("Couldn't add 'Gym'"))
        self.assertIn("400", reply)

    def test_rex_has_the_tool_and_it_never_crashes(self):
        import tools
        rex_tool = {fn.__name__: fn for fn in tools.TOOLS}["add_event"]
        ct.gc.call.side_effect = RuntimeError("boom")
        self.assertIn("went wrong", rex_tool("Gym", start="6pm"))


class Importing(unittest.TestCase):
    def test_the_fives_window_can_load_the_calendar(self):
        """hub.py imports calendar_tab, then defines its own Ticker class. If calendar_tab loaded confirm_box (which
        has a Ticker too) at import time, FIVES would crash on start. This runs that in a fresh Python."""
        import subprocess, sys
        code = "import calendar_tab, sys; assert 'confirm_box' not in sys.modules"
        self.assertEqual(subprocess.run([sys.executable, "-c", code]).returncode, 0)


class TimeZone(unittest.TestCase):
    def test_reads_the_macs_zone(self):
        with mock.patch.object(ct.os.path, "realpath", return_value="/var/db/timezone/zoneinfo/America/New_York"):
            self.assertEqual(ct.local_zone(), "America/New_York")

    def test_unknown_zone_sends_exact_times_instead(self):
        with mock.patch.object(ct.os.path, "realpath", return_value="/somewhere/odd"):
            self.assertEqual(ct.local_zone(), "")
        body = ct.event_body(cp.parse("Dentist Friday 3pm", now=NOW)[0], "")
        self.assertRegex(body["start"]["dateTime"], r"^2026-12-18T15:00:00[+-]\d\d:\d\d$")   # with the offset


if __name__ == "__main__":
    unittest.main()
