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
