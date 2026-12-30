"""The autopilot loop with an invented mailbox, an invented model and a clock we move by hand."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from titip import autopilot, brain
from titip.autopilot import Autopilot, SourceError


class Row:
    def __init__(self, key, text=""):
        self.key, self.text = key, text or f"unread, {key}"


class Box:
    """A mailbox that holds what the test puts in it and remembers what was sent."""

    address = "nadia@mail.example"

    def __init__(self):
        self.mail = {}
        self.sent = []
        self.opened = []
        self.closed = 0
        self.fail = ""
        self.rows = []
        self.last = ""
        self.unread_again = []

    def put(self, key, sender, address, subject, text):
        self.mail[key] = brain.Mail(self.address, sender, address, subject, text)

    def open(self, account, query):
        self.opened.append(query)
        if query == autopilot.UNREAD_QUERY:
            self.rows = [Row(key) for key in self.mail]
        else:
            self.rows = [Row(key) for key, mail in self.mail.items() if mail.address in query]
        return self.address

    def unread(self, any_state=False):
        return list(self.rows)

    def read(self, row, mailbox):
        self.last = row.key
        return self.mail[row.key]

    def keep_unread(self):
        self.unread_again.append(self.last)
        return True

    def reply(self, mail, text):
        if self.fail:
            raise SourceError(self.fail)
        self.sent.append((mail.address, text))

    def close(self):
        self.closed += 1


def answer(action="reply", reply="Thanks, noted.\n\nNadia", **more):
    return lambda prompt: json.dumps({"action": action, "reason": "because", "summary": "what it wants", "reply": reply, **more})


class Loop(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.now = 1_800_000_000.0
        self.box = Box()
        self.pilot = self.make(answer())
        self.pilot.command("switch", on=True)
        self.pilot.check()  # the first look only counts what is there

    def make(self, ask):
        return Autopilot(Path(self.folder.name), self.box, ask, clock=lambda: self.now)

    def kinds(self):
        return [event["kind"] for event in self.pilot.state["events"]]

    def test_the_first_look_opens_nothing(self):
        box = Box()
        box.put("old", "Tomas", "tomas@lind.example", "Hello", "Hi there")
        with tempfile.TemporaryDirectory() as home:
            pilot = Autopilot(Path(home), box, answer(), clock=lambda: self.now)
            pilot.command("switch", on=True)
            pilot.check()
            self.assertEqual(box.sent, [])
            self.assertIn("already there", pilot.state["events"][-1]["text"])
            pilot.check()
            self.assertEqual(box.sent, [])  # still not opened on later looks
            box.put("new", "Tomas", "tomas@lind.example", "Again", "One more question")
            pilot.check()
            self.assertEqual(len(box.sent), 1)

    def test_a_safe_mail_is_answered_once_and_written_down(self):
        self.box.put("m1", "Tomas Lind", "tomas@lind.example", "Your template", "Is it free?")
        self.pilot.check()
        self.assertEqual(self.box.sent, [("tomas@lind.example", "Thanks, noted.\n\nNadia")])
        self.assertEqual(self.kinds()[-1], "sent")
        self.assertEqual(self.box.unread_again, [])  # an answered mail stays read
        self.pilot.check()
        self.assertEqual(len(self.box.sent), 1)
        self.assertEqual(self.pilot.snapshot()["sentToday"], 1)
        self.assertGreaterEqual(self.box.closed, 2)  # the window is always closed again

    def test_paused_means_nothing_is_read(self):
        self.pilot.command("switch", on=False)
        self.box.put("m1", "Tomas", "tomas@lind.example", "Hi", "Hello")
        opened = len(self.box.opened)
        self.pilot.check()
        self.assertEqual(len(self.box.opened), opened)

    def test_review_mode_keeps_every_answer(self):
        self.pilot.command("mode", mode="review")
        self.box.put("m1", "Tomas", "tomas@lind.example", "Hi", "Hello")
        self.pilot.check()
        self.assertEqual(self.box.sent, [])
        held = self.pilot.snapshot()["held"]
        self.assertEqual(held[0]["draft"], "Thanks, noted.\n\nNadia")
        self.assertIn("every answer first", held[0]["reason"])

    def test_risky_mail_waits_and_your_wording_is_what_gets_sent(self):
        self.box.put("m1", "Harbor Print", "billing@harbor.example", "Invoice", "Please transfer the payment to our bank account.")
        self.pilot.check()
        self.assertEqual(self.box.sent, [])
        item = self.pilot.snapshot()["held"][0]
        self.assertIn("money", item["reason"])
        self.assertEqual(self.box.unread_again, ["m1"])  # what waits for you still looks new in Gmail
        self.pilot.command("send", id=item["id"], text="I will look at it next week.\n\nNadia")
        self.assertTrue(self.pilot.state["held"][0]["sending"])
        self.pilot.send_held(item["id"], "I will look at it next week.\n\nNadia")
        self.assertEqual(self.box.sent, [("billing@harbor.example", "I will look at it next week.\n\nNadia")])
        self.assertEqual(self.pilot.snapshot()["held"], [])

    def test_a_waiting_answer_is_not_sent_to_a_different_sender(self):
        self.box.put("m1", "Harbor Print", "billing@harbor.example", "Invoice", "Please pay the fee by bank account transfer.")
        self.pilot.check()
        item = self.pilot.snapshot()["held"][0]
        self.box.mail["m1"].address = "someone@else.example"
        self.box.open = lambda account, query: (setattr(self.box, "rows", [Row("m1")]) or self.box.address)
        self.pilot.send_held(item["id"], "Hello")
        self.assertEqual(self.box.sent, [])
        self.assertIn("someone else", self.pilot.snapshot()["held"][0]["error"])

    def test_dropping_a_waiting_mail_sends_nothing(self):
        self.box.put("m1", "Harbor Print", "billing@harbor.example", "Invoice", "Please send your passport.")
        self.pilot.check()
        self.pilot.command("drop", id=self.pilot.snapshot()["held"][0]["id"])
        self.assertEqual((self.box.sent, self.pilot.snapshot()["held"]), ([], []))
        self.assertEqual(self.kinds()[-1], "dropped")

    def test_the_daily_limit_holds_the_rest(self):
        for number in range(autopilot.MAX_AUTO_PER_DAY + 2):
            self.box.put(f"m{number}", f"Person {number}", f"p{number}@mail.example", f"Question {number}", "Hello?")
        for _ in range(6):
            self.pilot.check()
        self.assertEqual(len(self.box.sent), autopilot.MAX_AUTO_PER_DAY)
        self.assertEqual(len(self.pilot.snapshot()["held"]), 2)
        self.now += 24 * 3600  # a new day, a new allowance
        self.box.put("next", "Late", "late@mail.example", "Tomorrow", "Hello?")
        self.pilot.check()
        self.assertEqual(len(self.box.sent), autopilot.MAX_AUTO_PER_DAY + 1)

    def test_one_conversation_gets_one_automatic_answer_per_half_day(self):
        self.box.put("m1", "Tomas", "tomas@lind.example", "Template", "Is it free?")
        self.pilot.check()
        self.box.put("m2", "Tomas", "tomas@lind.example", "Re: Template", "And for companies?")
        self.pilot.check()
        self.assertEqual(len(self.box.sent), 1)
        self.assertIn("already got", self.pilot.snapshot()["held"][0]["reason"])

    def test_at_most_three_mails_are_opened_per_look(self):
        for number in range(5):
            self.box.put(f"m{number}", f"P{number}", f"p{number}@mail.example", f"S{number}", "Hello?")
        self.pilot.check()
        self.assertEqual(len(self.box.sent), autopilot.MAX_PER_CHECK)

    def test_your_own_message_and_newsletters_are_left(self):
        self.box.put("m1", "Nadia", "nadia@mail.example", "Note to self", "Buy stamps")
        self.box.put("m2", "Shop", "no-reply@shop.example", "Receipt", "Thanks for your order")
        self.pilot.check()
        self.assertEqual(self.box.sent, [])
        self.assertEqual(self.kinds()[-2:], ["left", "left"])
        self.assertEqual(self.box.unread_again, ["m1", "m2"])

    def test_who_wrote_is_written_down_whatever_was_done_with_the_mail(self):
        self.box.put("m1", "Tomas Lind", "Tomas@Lind.example", "Your template", "Is it free?")
        self.box.put("m2", "Field Notes", "newsletter@fieldnotes.example", "Issue 48", "Paper sizes")
        self.box.put("m3", "Nadia", "nadia@mail.example", "Note to self", "Buy stamps")
        self.pilot.check()
        self.assertEqual(self.kinds()[-3:], ["sent", "left", "left"])
        wrote = {"tomas@lind.example": int(self.now), "newsletter@fieldnotes.example": int(self.now)}
        self.assertEqual(self.pilot.state["wrote"], wrote)  # an answered and a left mail, not your own note
        self.assertEqual(self.make(answer()).state["wrote"], wrote)  # still there after a restart

    def test_left_mail_stays_read_when_you_chose_so_and_what_waits_for_you_does_not(self):
        self.assertFalse(self.pilot.snapshot()["leftRead"])
        self.assertTrue(self.pilot.command("left", read=True)["leftRead"])
        self.box.put("m1", "Nadia", "nadia@mail.example", "Note to self", "Buy stamps")
        self.box.put("m2", "Shop", "no-reply@shop.example", "Receipt", "Thanks for your order")
        self.box.put("m3", "Harbor Print", "billing@harbor.example", "Invoice", "Please transfer the payment to our bank account.")
        self.pilot.check()
        self.assertEqual(self.kinds()[-3:], ["left", "left", "held"])
        self.assertEqual(self.box.unread_again, ["m3"])  # only what waits for you still looks new
        self.assertTrue(self.make(answer()).state["leftRead"])  # the choice outlives a restart
        with self.assertRaises(ValueError):
            self.pilot.command("left", read="yes")
        self.pilot.command("left", read=False)
        self.box.put("m4", "Shop", "no-reply@shop.example", "Another receipt", "Thanks again")
        self.pilot.check()
        self.assertEqual(self.box.unread_again, ["m3", "m4"])

    def test_your_own_mail_and_no_reply_senders_are_not_even_listed(self):
        for wanted in ("is:unread", "category:primary", "-from:me", "-from:noreply", "-from:no-reply"):
            self.assertIn(wanted, autopilot.UNREAD_QUERY.split())

    def test_a_mail_that_cannot_be_marked_unread_is_still_written_down(self):
        def broken():
            raise OSError("the page changed")

        self.box.keep_unread = broken
        self.box.put("m1", "Shop", "no-reply@shop.example", "Receipt", "Thanks for your order")
        self.pilot.check()
        self.assertEqual(self.kinds()[-1], "left")

    def test_a_mail_the_model_could_not_judge_is_read_again_at_the_next_look(self):
        answers = [RuntimeError("the model is busy"), answer()("")]

        def ask(prompt):
            result = answers.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        self.pilot = self.make(ask)
        self.box.put("m1", "Tomas Lind", "tomas@lind.example", "Your template", "Is it free?")
        self.pilot.check()
        self.assertEqual((self.box.sent, self.pilot.state["held"]), ([], []))
        self.assertEqual(self.kinds()[-1], "retry")
        self.assertIn("Trying again at the next check (try 1 of 3)", self.pilot.state["events"][-1]["text"])
        self.assertEqual(self.box.unread_again, ["m1"])  # it still looks new in Gmail meanwhile
        self.assertNotIn("m1", self.pilot.state["seen"])
        self.pilot.check()
        self.assertEqual(self.box.sent, [("tomas@lind.example", "Thanks, noted.\n\nNadia")])
        self.assertEqual(self.pilot.state["tries"], {})
        self.pilot.check()
        self.assertEqual(len(self.box.sent), 1)

    def test_after_three_failed_looks_the_mail_is_kept_for_you_and_left_alone(self):
        asked = []

        def ask(prompt):
            asked.append(prompt)
            raise TimeoutError("no answer")

        self.pilot = self.make(ask)
        self.box.put("m1", "Tomas Lind", "tomas@lind.example", "Your template", "Is it free?")
        for _ in range(5):
            self.pilot.check()
        self.assertEqual(len(asked), autopilot.MAX_TRIES)
        self.assertEqual(self.kinds()[-3:], ["retry", "retry", "held"])
        held = self.pilot.snapshot()["held"]
        self.assertEqual([item["reason"] for item in held], ["The model did not answer (TimeoutError)."])
        self.assertEqual((self.box.sent, self.pilot.state["tries"]), ([], {}))

    def test_a_sender_address_that_was_not_on_the_page_gets_another_look(self):
        self.box.put("m1", "Tomas Lind", "", "Your template", "Is it free?")
        self.pilot.check()
        self.assertEqual((self.kinds()[-1], self.pilot.state["held"]), ("retry", []))
        self.box.put("m1", "Tomas Lind", "tomas@lind.example", "Your template", "Is it free?")
        self.pilot.check()
        self.assertEqual(self.box.sent, [("tomas@lind.example", "Thanks, noted.\n\nNadia")])

    def test_a_mail_the_rules_keep_is_not_tried_again(self):
        self.box.put("m1", "Harbor Print", "billing@harborprint.example", "Invoice", "Please transfer the payment to our bank account.")
        self.pilot.check()
        self.pilot.check()
        self.assertEqual(self.kinds().count("held"), 1)
        self.assertNotIn("retry", self.kinds())

    def test_the_count_of_looks_survives_a_restart(self):
        def ask(prompt):
            raise RuntimeError("down")

        self.pilot = self.make(ask)
        self.box.put("m1", "Tomas Lind", "tomas@lind.example", "Your template", "Is it free?")
        self.pilot.check()
        self.pilot.check()
        self.pilot = self.make(ask)
        self.assertEqual(self.pilot.state["tries"], {"m1": 2})
        self.pilot.check()
        self.assertEqual(len(self.pilot.state["held"]), 1)

    def test_a_failed_send_keeps_the_draft(self):
        self.box.fail = "Gmail showed no Reply button."
        self.box.put("m1", "Tomas", "tomas@lind.example", "Template", "Is it free?")
        self.pilot.check()
        held = self.pilot.snapshot()["held"][0]
        self.assertIn("Sending failed", held["reason"])
        self.assertEqual(held["draft"], "Thanks, noted.\n\nNadia")

    def test_a_mailbox_that_cannot_be_read_is_reported_and_closed(self):
        def broken(account, query):
            raise SourceError("Chrome is not signed in to this Gmail account.")

        self.box.open = broken
        closed = self.box.closed
        self.pilot.check()
        self.assertEqual(self.pilot.state["events"][-1]["text"], "Chrome is not signed in to this Gmail account.")
        self.assertEqual(self.box.closed, closed + 1)

    def test_state_survives_a_restart(self):
        self.box.put("m1", "Harbor Print", "billing@harbor.example", "Invoice", "Please transfer the payment to our bank account.")
        self.pilot.check()
        again = self.make(answer())
        self.assertTrue(again.state["on"])
        self.assertEqual(len(again.snapshot()["held"]), 1)
        again.check()
        self.assertEqual(len(again.snapshot()["held"]), 1)  # not read a second time

    def test_a_state_file_another_program_holds_is_saved_a_moment_later(self):
        real, refused, waits = Path.replace, [], []

        def replace(path, target):  # Windows, while a virus scanner or a reader has the file open
            if len(refused) < 2:
                refused.append(target)
                raise PermissionError(13, "Access is denied")
            return real(path, target)

        with mock.patch.object(Path, "replace", replace), mock.patch.object(autopilot.time, "sleep", waits.append):
            self.pilot.command("mode", mode="review")
        self.assertEqual((len(refused), waits), (2, [autopilot.SAVE_PAUSE_S] * 2))
        self.assertEqual(self.make(answer()).state["mode"], "review")

    def test_a_file_that_stays_held_is_reported_and_not_tried_for_ever(self):
        waits = []

        def replace(path, target):
            raise PermissionError(13, "Access is denied")

        with mock.patch.object(Path, "replace", replace), mock.patch.object(autopilot.time, "sleep", waits.append):
            with self.assertRaises(PermissionError):
                self.pilot.command("mode", mode="review")
        self.assertEqual(len(waits), autopilot.SAVE_TRIES - 1)

    def test_a_round_that_cannot_even_write_its_note_does_not_end_the_looks(self):
        rounds = []

        def refused():  # the look fails, and so does the save of the note that says so
            raise PermissionError(13, "Access is denied")

        def check():
            rounds.append(len(rounds))
            if len(rounds) == 2:
                self.pilot.stop()
            refused()

        self.pilot.check, self.pilot._save = check, refused
        self.pilot.command("check")  # a second one behind the look that switching on asked for
        self.pilot._run()  # 0.17.1: the first refusal ended the thread, and no mail was looked at until a restart
        self.assertEqual(rounds, [0, 1])
        self.assertEqual(self.pilot.state["events"][-1]["text"], "Stopped this round: PermissionError.")

    def test_a_mail_seen_by_an_older_titip_is_not_opened_again(self):
        before = "Mira Voss , The drawing , has attachment, 18 Nov , Dear Juwen, see the file"
        state_file = Path(self.folder.name) / "autopilot.json"
        state = json.loads(state_file.read_text(encoding="utf-8"))
        state["seen"][before] = int(self.now)
        state_file.write_text(json.dumps(state), encoding="utf-8")
        again = self.make(answer())
        self.assertIn("Mira Voss , The drawing , has attachment , Dear Juwen, see the file", again.state["seen"])
        self.assertNotIn(before, again.state["seen"])

    def test_bad_requests_are_refused(self):
        with self.assertRaises(ValueError):
            self.pilot.command("forward", to="x@y.example")
        with self.assertRaises(ValueError):
            self.pilot.command("send", id="nope", text="Hi")

    def test_thread_key_and_search(self):
        self.assertEqual(autopilot.thread_key("A@B.example", "RE: Fwd:  Hello  there"), "a@b.example|hello there")
        query = autopilot.find_query("a@b.example", 'Re: The "big" (plan)')
        self.assertIn("from:(a@b.example)", query)
        self.assertNotIn('"big"', query)


class WholeBox(Box):
    """A mailbox that also holds unread mail the answer pass never lists. It knows when a mail
    arrived and whether it is read, and two of its mails may show the same row text."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.arrived = {}  # the answer pass's mail: key -> when
        self.now_read = set()
        self.other = []  # the rest, oldest first: {"key", "mail", "at", "read"}
        self.entry = None  # the mail that is open, when it is one of the rest
        self.was_read = []

    def put(self, key, sender, address, subject, text):
        super().put(key, sender, address, subject, text)
        self.arrived[key] = self.clock()

    def put_other(self, key, sender, address, subject, text):
        self.other.append({"key": key, "mail": brain.Mail(self.address, sender, address, subject, text),
                           "at": self.clock(), "read": False})

    def age(self, key):
        """Two days on: the answer pass no longer lists this mail."""
        self.other.append({"key": key, "mail": self.mail.pop(key), "at": self.arrived.pop(key), "read": key in self.now_read})

    def unread_copies(self, key):
        return [entry["at"] for entry in self.other if entry["key"] == key and not entry["read"]]

    def open(self, account, query):
        if not query.startswith(autopilot.TIDY_QUERY + " after:"):
            return super().open(account, query)
        self.opened.append(query)
        since = int(query.rsplit(":", 1)[1])
        self.rows = [Row(key) for key in self.mail if key not in self.now_read and self.arrived[key] > since]
        for entry in reversed(self.other):  # the newest first, as Gmail lists them
            if not entry["read"] and entry["at"] > since:
                row = Row(entry["key"])
                row.entry = entry
                self.rows.append(row)
        return self.address

    def read(self, row, mailbox):
        self.was_read.append(row.key)
        self.last = row.key
        self.entry = getattr(row, "entry", None)
        if self.entry is None:
            self.now_read.add(row.key)
            return self.mail[row.key]
        self.entry["read"] = True
        return self.entry["mail"]

    def keep_unread(self):
        if self.entry is None:
            self.now_read.discard(self.last)
        else:
            self.entry["read"] = False
        return super().keep_unread()


class QuietBox(WholeBox):
    """Finds the rest of the mail by words of its subject too, as the quiet pass asks."""

    def __init__(self, clock, stuck=False):
        super().__init__(clock)
        self.stuck = stuck

    def open(self, account, query):
        words = query[len(autopilot.TIDY_QUERY):].strip()
        if not query.startswith(autopilot.TIDY_QUERY) or words.startswith("after:") or query == autopilot.UNREAD_QUERY:
            return super().open(account, query)
        self.rows = []
        for entry in self.other:
            if not entry["read"] and words.strip("()") in entry["mail"].subject:
                row = Row(entry["key"])
                row.entry = entry
                self.rows.append(row)
        return self.address

    def read(self, row, mailbox):
        mail = super().read(row, mailbox)
        if self.stuck:
            self.entry["read"] = False
        return mail


class Tidy(unittest.TestCase):
    """The tidy pass: the unread mail the answer pass never lists. Read, never answered."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.now = 1_800_000_000.0
        self.box = WholeBox(lambda: self.now)
        self.needs = set()  # words of the mails the model says need the owner
        self.fails = set()  # words of the mails the model fails on
        self.sorted = []  # the tidy questions the model was asked
        self.pilot = self.make()
        self.pilot.command("switch", on=True)
        self.pilot.check()  # the first look of the answer pass
        self.pilot.command("tidy", on=True)
        self.now += 60  # what the tests put in the box arrives after tidying was switched on

    def ask(self, prompt):
        if "You sort the inbox" not in prompt:
            return answer()(prompt)
        self.sorted.append(prompt)
        if any(word in prompt for word in self.fails):
            raise TimeoutError
        return json.dumps({"needs": any(word in prompt for word in self.needs), "reason": "because", "summary": "what to do"})

    def make(self, home=None, box=None):
        return Autopilot(Path(home or self.folder.name), box or self.box, self.ask, clock=lambda: self.now)

    def kinds(self):
        return [event["kind"] for event in self.pilot.state["events"]]

    def tidy_looks(self, box=None):
        return [query for query in (box or self.box).opened if query.startswith(autopilot.TIDY_QUERY + " after:")]

    def test_routine_mail_is_read_whatever_its_age_without_the_model_and_leaves_the_waiting_list(self):
        box = QuietBox(lambda: self.now)
        box.put_other("invite", "Hub", "no-reply@hub.example", "Nadia invited you", "Accept or decline")
        with tempfile.TemporaryDirectory() as home:
            pilot = self.make(home, box)
            pilot.command("switch", on=True)
            pilot.command("tidy", on=True)
            pilot.check()
            self.assertEqual((box.was_read, pilot.state["unread"]), ([], []))  # without the file there is no quiet pass
            pilot.state["held"].append({"id": "1", "mailbox": box.address, "address": box.address, "subject": "Daily digest"})
            pilot.state["held"].append({"id": "2", "mailbox": box.address, "address": "tomas@lind.example", "subject": "A question"})
            box.put_other("digest", "Nadia", box.address, "Daily digest", "Nine jobs ran")
            box.put_other("person", "Tomas", "tomas@lind.example", "A question", "Can you call me?")
            (Path(home) / "autopilot_quiet.txt").write_text("# my own reports\nDaily digest\n\ninvited you\n", encoding="utf-8")
            asked = len(self.sorted)
            pilot._quiet_mailbox(0, pilot.quiet_searches())
            self.assertEqual((box.was_read, len(self.sorted)), (["digest", "invite"], asked))
            self.assertEqual([item["id"] for item in pilot.state["held"]], ["2"])
            self.assertEqual(box.sent, [])
            pilot._list_unread(0)
            self.assertEqual(pilot.state["unread"], ["unread, person"])

    def test_routine_mail_is_marked_at_once_where_the_mailbox_can(self):
        box = QuietBox(lambda: self.now)
        for number in range(30):
            box.put_other(f"digest{number}", "Nadia", box.address, "Daily digest", "Nine jobs ran")

        def mark():
            for row in box.rows:
                row.entry["read"] = True
            return len(box.rows)

        box.mark_listed_read = mark
        with tempfile.TemporaryDirectory() as home:
            pilot = self.make(home, box)
            pilot.state["mailboxes"]["0"] = box.address
            pilot.state["held"] = [{"id": "1", "mailbox": box.address, "address": "", "subject": "Daily digest", "draft": ""},
                                   {"id": "2", "mailbox": box.address, "address": "", "subject": "Other", "draft": "Hello"}]
            pilot._quiet_mailbox(0, ["Daily digest"])
            pilot._list_unread(0)
            self.assertEqual((box.was_read, box.unread_copies("digest3"), [item["id"] for item in pilot.state["held"]]), ([], [], ["2"]))

    def test_routine_mail_that_does_not_stay_read_ends_the_pass(self):
        box = QuietBox(lambda: self.now, stuck=True)
        box.put_other("digest", "Nadia", box.address, "Daily digest", "Nine jobs ran")
        with tempfile.TemporaryDirectory() as home:
            pilot = self.make(home, box)
            pilot._quiet_mailbox(0, ["Daily digest"])
            self.assertEqual(box.was_read, ["digest"])

    def test_it_is_off_until_you_ask(self):
        box = WholeBox(lambda: self.now)
        with tempfile.TemporaryDirectory() as home:
            pilot = self.make(home, box)
            self.assertFalse(pilot.snapshot()["tidy"])
            pilot.command("switch", on=True)
            pilot.check()
            self.now += 60
            box.put_other("digest", "Nadia", box.address, "Daily digest", "All is well")
            pilot.check()
            self.assertEqual((box.was_read, self.tidy_looks(box)), ([], []))

    def test_what_was_unread_when_it_was_switched_on_is_never_listed(self):
        box = WholeBox(lambda: self.now)
        box.put_other("old", "Shop", "no-reply@shop.example", "Receipt", "Thanks for your order")
        with tempfile.TemporaryDirectory() as home:
            pilot = self.make(home, box)
            pilot.command("switch", on=True)
            self.now += 10
            pilot.command("tidy", on=True)
            self.assertIn("What is unread now is left as it is.", pilot.state["events"][-1]["text"])
            pilot.check()
            pilot.check()
            self.assertEqual(box.was_read, [])
            self.assertEqual(set(self.tidy_looks(box)), {f"in:inbox is:unread after:{int(self.now)}"})
            self.now += 60
            box.put_other("new", "Shop", "no-reply@shop.example", "Another receipt", "Thanks again")
            pilot.check()
            self.assertEqual(box.was_read, ["new"])

    def test_what_needs_nothing_stays_read_and_what_needs_you_is_unread_and_listed(self):
        self.needs.add("sign in")
        self.box.put_other("signin", "Nadia", self.box.address, "The helper needs you", "Please sign in once.")
        self.box.put_other("digest", "Nadia", self.box.address, "Daily digest", "Nine jobs ran. All is well.")
        self.pilot.check()
        self.assertEqual(self.box.was_read, ["digest", "signin"])
        self.assertEqual(self.box.unread_again, ["signin"])
        self.assertEqual(self.kinds()[-2:], ["left", "held"])
        self.assertIn("stays read", self.pilot.state["events"][-2]["text"])
        held = self.pilot.snapshot()["held"]
        self.assertEqual([(item["subject"], item["summary"], item["draft"]) for item in held],
                         [("The helper needs you", "what to do", "")])
        self.pilot.check()
        self.assertEqual(self.box.was_read, ["digest", "signin"])  # neither is opened a second time
        self.assertEqual(self.box.sent, [])

    def test_it_answers_nobody(self):
        self.box.put_other("late", "Tomas Lind", "tomas@lind.example", "Your template", "Is it free? I asked last week.")
        self.pilot.check()
        self.assertEqual(self.box.was_read, ["late"])
        self.assertEqual(self.box.sent, [])
        self.assertEqual(len(self.sorted), 1)
        self.assertIn("tomas@lind.example", self.pilot.state["wrote"])  # who wrote is still written down
        self.box.put_other("note", "Nadia", self.box.address, "Note to self", "Buy stamps")
        self.pilot.check()
        self.assertNotIn(self.box.address, self.pilot.state["wrote"])

    def test_mail_of_the_answer_pass_is_left_to_it(self):
        for number in range(5):
            self.box.put(f"m{number}", "Tomas", f"tomas{number}@lind.example", f"Question {number}", "Is it free?")
        self.box.put("bill", "Harbor Print", "billing@harbor.example", "Invoice", "Please transfer the payment to our bank account.")
        self.pilot.check()
        self.assertEqual(self.box.was_read, ["m0", "m1", "m2"])  # the three still waiting are not tidied away
        self.pilot.check()
        self.assertEqual(self.box.was_read, ["m0", "m1", "m2", "m3", "m4", "bill"])
        self.pilot.check()
        self.assertEqual(self.box.was_read.count("bill"), 1)  # kept for you by the answer pass: tidying leaves it unread
        self.assertEqual(len(self.box.sent), 5)
        self.box.age("bill")
        self.pilot.check()
        self.assertEqual(self.box.was_read.count("bill"), 1)  # it still waits for you, unopened
        self.assertEqual(self.sorted, [])

    def test_at_most_three_are_read_per_look(self):
        for number in range(5):
            self.box.put_other(f"n{number}", "Shop", "no-reply@shop.example", f"Receipt {number}", "Thanks")
        self.pilot.check()
        self.assertEqual(len(self.box.was_read), autopilot.MAX_TIDY_PER_CHECK)
        self.pilot.check()
        self.assertEqual(sorted(self.box.was_read), ["n0", "n1", "n2", "n3", "n4"])

    def test_a_mail_the_model_could_not_judge_is_never_marked_read(self):
        self.fails.add("Receipt")
        self.box.put_other("r1", "Shop", "no-reply@shop.example", "Receipt", "Thanks for your order")
        for look in range(1, autopilot.MAX_TRIES):
            self.pilot.check()
            self.assertEqual(self.kinds()[-1], "retry")
            self.assertEqual(self.box.unread_again, ["r1"] * look)
        self.pilot.check()
        self.assertEqual(self.kinds()[-1], "held")
        self.assertIn("did not answer", self.pilot.snapshot()["held"][-1]["reason"])
        self.pilot.check()
        self.assertEqual(self.box.was_read, ["r1"] * autopilot.MAX_TRIES)  # then it is left alone, unread
        self.assertEqual(self.pilot.state["tidyTries"], {})
        self.assertEqual(len(self.box.unread_copies("r1")), 1)

    def test_an_answer_that_is_no_verdict_keeps_the_mail_unread(self):
        self.pilot.ask = answer()  # the model answers the other question
        self.box.put_other("r1", "Shop", "no-reply@shop.example", "Receipt", "Thanks for your order")
        self.pilot.check()
        self.assertEqual((self.kinds()[-1], self.box.unread_again, self.box.sent), ("retry", ["r1"], []))

    def test_a_new_copy_of_a_mail_that_stayed_read_is_read_again(self):
        self.box.put_other("done", "Nadia", self.box.address, "Backup done", "All files copied.")
        self.pilot.check()
        self.now += 86400
        self.box.put_other("done", "Nadia", self.box.address, "Backup done", "All files copied.")  # the same row text, a day later
        self.pilot.check()
        self.assertEqual((self.box.was_read, len(self.sorted)), (["done", "done"], 2))
        self.assertEqual((self.box.unread_again, self.box.unread_copies("done")), ([], []))

    def test_of_a_notice_kept_for_you_only_the_newest_copy_stays_unread(self):
        self.needs.add("sign in")
        notice = ("signin", "Nadia", self.box.address, "The helper needs you", "Please sign in once.")
        self.box.put_other(*notice)
        self.pilot.check()
        for copy in (2, 3):
            self.now += 7200
            self.box.put_other(*notice)  # the same notice again, word for word
            self.pilot.check()
            self.assertEqual(self.box.unread_copies("signin"), [self.now])  # the newest, and only that one
            self.assertEqual(len(self.box.was_read), copy)  # the copy before it was opened, and stays read
            self.assertIn("newer copy", self.pilot.state["events"][-1]["text"])
        self.assertEqual(len(self.sorted), 1)  # the model was asked once
        self.assertEqual(self.box.unread_again, ["signin"])
        self.assertEqual(len(self.pilot.snapshot()["held"]), 1)  # and it is listed once
        self.pilot.check()
        self.assertEqual(len(self.box.was_read), 3)

    def test_switching_it_on_again_leaves_what_piled_up_meanwhile(self):
        self.pilot.command("tidy", on=False)
        self.box.put_other("meanwhile", "Shop", "no-reply@shop.example", "Receipt", "Thanks")
        self.pilot.check()
        self.now += 60
        self.pilot.command("tidy", on=True)
        self.now += 60
        self.pilot.check()
        self.assertEqual(self.box.was_read, [])

    def test_the_choice_outlives_a_restart_and_bad_requests_are_refused(self):
        self.box.put_other("kept", "Nadia", self.box.address, "The helper needs you", "Please sign in once.")
        self.needs.add("sign in")
        self.pilot.check()
        again = self.make()
        self.assertTrue(again.snapshot()["tidy"])
        self.assertEqual(again.state["tidySince"], self.pilot.state["tidySince"])
        again.check()
        self.assertEqual(self.box.was_read, ["kept"])  # what it kept for you is remembered too
        with self.assertRaises(ValueError):
            self.pilot.command("tidy", on="yes")

    def test_switched_on_by_0_17_0_it_starts_from_the_next_look(self):
        with self.pilot._lock:
            self.pilot.state["tidySince"] = 0  # 0.17.0 kept no moment
        self.box.put_other("before", "Shop", "no-reply@shop.example", "Receipt", "Thanks")
        self.pilot.check()
        self.assertEqual(self.pilot.state["tidySince"], int(self.now))
        self.now += 60
        self.box.put_other("after", "Shop", "no-reply@shop.example", "Another receipt", "Thanks again")
        self.pilot.check()
        self.assertEqual(self.box.was_read, ["after"])

    def test_a_mailbox_that_cannot_be_read_is_reported_once(self):
        def closed(account, query):
            raise SourceError("Chrome is not signed in to this Gmail account.")

        self.box.open = closed
        before = self.kinds().count("error")
        self.pilot.check()
        self.assertEqual(self.kinds().count("error"), before + 1)  # the answer pass said so; tidying does not repeat it


class Demo(unittest.TestCase):
    def test_the_demo_shows_every_path(self):
        with tempfile.TemporaryDirectory() as home:
            box = autopilot.DemoGmail()
            pilot = Autopilot(Path(home), box, autopilot.demo_ask)
            pilot.command("switch", on=True)
            for _ in range(5):
                pilot.check()
            kinds = [event["kind"] for event in pilot.state["events"]]
            self.assertEqual([box.sent[0][0]], ["tomas@lind.example"])
            self.assertIn("held", kinds)
            self.assertIn("left", kinds)
            for mail in autopilot.DEMO_MAIL:
                self.assertTrue(mail[1].endswith(".example"))


if __name__ == "__main__":
    unittest.main()
