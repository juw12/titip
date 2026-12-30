"""Autopilot: reads new Gmail, answers what is safe to answer, keeps the rest for you.

One thread does all the work, one mail at a time:

    new mail -> machine sender? leave it -> ask the model (titip.brain) -> rules -> send, keep or leave

Every step is written to a journal the Autopilot page shows live. What it may never do is fixed in
code, not in a prompt: it answers only the sender of the mail it just read, sends at most
MAX_AUTO_PER_DAY answers per mailbox and day, answers a thread at most once per THREAD_QUIET_S, and
never forwards, deletes, opens a link or opens an attachment. Mail that needs a decision waits in
"Waiting for you" with a draft; Send there sends your wording.

State lives in <home>/autopilot.json (settings, journal, waiting mail). Mail it leaves or keeps for
you is marked unread again in Gmail, so it still looks new; only mail it answered stays read. With
the setting "leftRead" (command left, read=True) the mail it leaves alone stays read as well: then
only what waits for you, or is looked at again, is unread.

The state also says who wrote: "wrote" maps the address of every sender whose mail was read to the
time of the last one, whatever was done with that mail. Another program on this PC can read it to
tell that somebody answered, a follow-up that should no longer go out for one.

A mail it could not judge (the model did not answer, or the sender's address was not on the page) is
read again at the next check, MAX_TRIES times in all, before it is kept for you with that reason.

The tidy pass (setting "tidy", command tidy, on=True; off unless you ask) looks after the rest of the
unread inbox, which the answer pass never lists: mail your own programs send you, no-reply senders,
the other tabs, older mail. It reads up to MAX_TIDY_PER_CHECK of those per check, answers none of
them and asks the model one thing: do you have to do something yourself? If so the mail is marked
unread again and listed under "Waiting for you", without a draft. If not it stays read. So what is
still unread in the inbox is what needs you. It lists only mail that arrived after tidying was
switched on ("tidySince"), so what was unread before is never opened. Of a notice it keeps for you
that arrives again word for word, only the newest copy stays unread: the older ones are opened and
stay read.

The quiet pass (only with a file <home>/autopilot_quiet.txt: one Gmail search a line, # for a remark) comes
before both. Unread inbox mail one of those searches finds never needs you, however old it is: it is opened,
stays read, is taken off "Waiting for you", and no model is asked. MAX_QUIET_PER_CHECK a check. After it the
state says what is still unread in the inbox ("unread": the rows' text).
"""

from __future__ import annotations

import datetime as dt
import json
import queue
import re
import secrets
import threading
import time
from pathlib import Path

from . import brain

INTERVAL_S = 10 * 60
MAX_PER_CHECK = 3  # mails read per mailbox and check; the rest wait for the next one
MAX_AUTO_PER_DAY = 8
THREAD_QUIET_S = 12 * 3600
MAX_EVENTS = 150
MAX_SEEN = 2000
MAX_TRIES = 3  # looks at one mail that could not be judged, before it is kept for the owner
MAX_TRIED = 200  # mails remembered as "being tried again"; the oldest are forgotten first
# Windows refuses to replace a file that another program holds open for a moment (a virus scanner,
# a backup, a program that reads the state). The save is tried again for this long before it gives up.
SAVE_TRIES, SAVE_PAUSE_S = 12, 0.25
MODES = ("auto", "review")  # review: every answer waits for you
# Your own notes to yourself and no-reply senders are never opened: there is nobody to answer.
UNREAD_QUERY = "in:inbox is:unread category:primary newer_than:2d -from:me -from:noreply -from:no-reply"
TIDY_QUERY = "in:inbox is:unread"  # the tidy pass: everything unread, less what the answer pass lists


def tidy_query(since: int) -> str:
    """Unread mail that arrived after that moment (Gmail's search takes seconds since 1970)."""
    return f"{TIDY_QUERY} after:{int(since)}"
MAX_TIDY_PER_CHECK = 3
MAX_QUIET_PER_CHECK = 15
MAX_UNREAD_KEPT = 60
WHOLE_LIST = 50  # Gmail lists this many mails on a page


class SourceError(Exception):
    """The mailbox could not be read or the answer could not be sent. The message is shown as is."""


def thread_key(address: str, subject: str) -> str:
    subject = re.sub(r"^\s*((re|fwd?|aw|sv|bls|balas)\s*:\s*)+", "", subject or "", flags=re.I)
    return f"{(address or '').lower()}|{re.sub(r'\s+', ' ', subject).strip().lower()}"


def find_query(address: str, subject: str) -> str:
    words = re.sub(r'["(){}]', " ", thread_key("", subject).split("|", 1)[1])
    return f'in:anywhere from:({address}) subject:("{words}") newer_than:30d'


class Autopilot:
    def __init__(self, home: Path, source=None, ask=None, clock=time.time, interval: int = INTERVAL_S):
        self.home = Path(home)
        self.path = self.home / "autopilot.json"
        self.profile_path = self.home / "autopilot_profile.md"
        self.source = source  # None: no mailbox on this PC (the page says so)
        self.ask = ask
        self.clock = clock
        self.interval = interval
        self.on_change = None  # called with nothing after every change; the remote link listens
        self.busy = ""
        self._lock = threading.RLock()
        self._commands: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.state = self._load()

    # ------------------------------------------------------------ state
    def _load(self) -> dict:
        state = {
            "on": False, "mode": "auto", "accounts": [0], "seen": {}, "held": [], "events": [],
            "sent": {}, "answered": {}, "lastCheck": 0, "mailboxes": {}, "started": {}, "tries": {},
            "leftRead": False, "wrote": {}, "tidy": False, "tidySince": 0, "tidied": {}, "tidyTries": {},
            "unread": [],
        }
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                state.update({key: saved[key] for key in state if key in saved})
        except (OSError, ValueError):
            pass
        if state["mode"] not in MODES:
            state["mode"] = "auto"
        from .gmail import row_key  # here, because gmail imports this module

        for name in ("seen", "tries"):  # keys saved before 0.10.2 kept the time of a mail with an attachment
            state[name] = {row_key(key): value for key, value in state[name].items()}
        return state

    def _save(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        text = json.dumps(self.state, ensure_ascii=False, indent=1)
        for attempt in range(SAVE_TRIES):
            try:
                temporary.write_text(text, encoding="utf-8")
                temporary.replace(self.path)
                return
            except PermissionError:  # held by another program right now (SAVE_TRIES)
                if attempt == SAVE_TRIES - 1:
                    raise
                time.sleep(SAVE_PAUSE_S)

    def _changed(self) -> None:
        with self._lock:
            self._save()
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass  # the phone link is optional; mail handling goes on

    def profile(self) -> str:
        try:
            text = self.profile_path.read_text(encoding="utf-8").strip()
            return text or brain.DEFAULT_PROFILE
        except OSError:
            return brain.DEFAULT_PROFILE

    def _today(self) -> str:
        return dt.datetime.fromtimestamp(self.clock()).strftime("%Y-%m-%d")

    def _note(self, kind: str, text: str, mailbox: str = "", who: str = "", subject: str = "") -> None:
        with self._lock:
            self.state["events"].append({
                "id": secrets.token_hex(4), "at": int(self.clock()), "kind": kind, "text": text,
                "mailbox": mailbox, "who": who, "subject": subject,
            })
            del self.state["events"][:-MAX_EVENTS]
        self._changed()

    def _set_busy(self, text: str) -> None:
        self.busy = text
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass

    def snapshot(self) -> dict:
        with self._lock:
            state = self.state
            return {
                "available": self.source is not None,
                "on": state["on"],
                "mode": state["mode"],
                "leftRead": bool(state["leftRead"]),
                "tidy": bool(state["tidy"]),
                "busy": self.busy,
                "lastCheck": state["lastCheck"],
                "nextCheck": state["lastCheck"] + self.interval if state["on"] else 0,
                "mailboxes": [state["mailboxes"].get(str(index), f"Gmail account {index + 1}") for index in state["accounts"]],
                "sentToday": sum(count for key, count in state["sent"].items() if key.startswith(self._today())),
                "dailyLimit": MAX_AUTO_PER_DAY,
                "held": [{key: item[key] for key in item if key != "row"} for item in state["held"]],
                "events": list(reversed(state["events"])),
                "now": int(self.clock()),
            }

    # ------------------------------------------------------------ commands (any thread)
    def command(self, name: str, **details) -> dict:
        """switch(on), mode(mode), left(read), tidy(on), check, send(id, text), drop(id). Slow ones run on the worker thread."""
        if name == "switch":
            with self._lock:
                self.state["on"] = bool(details.get("on"))
            self._note("switch", "Autopilot is on." if self.state["on"] else "Autopilot is paused. Nothing is read or sent.")
            if self.state["on"]:
                self._commands.put(("check", {}))
        elif name == "mode" and details.get("mode") in MODES:
            with self._lock:
                self.state["mode"] = details["mode"]
            self._note("switch", "Answers go out on their own." if details["mode"] == "auto" else "Every answer waits for you.")
        elif name == "left" and isinstance(details.get("read"), bool):
            with self._lock:
                self.state["leftRead"] = details["read"]
            self._note("switch", "Mail that needs no answer stays read." if details["read"]
                       else "Mail that needs no answer is marked unread again.")
        elif name == "tidy" and isinstance(details.get("on"), bool):
            with self._lock:
                self.state["tidy"] = details["on"]
                self._tidy_from_now()
            self._note("switch", "The rest of the unread inbox is tidied from now on: mail that needs nothing from you "
                       "stays read. What is unread now is left as it is." if details["on"]
                       else "The rest of the unread inbox is left as it is.")
        elif name == "drop":
            item = self._take(str(details.get("id", "")))
            if item:
                self._note("dropped", "You chose not to answer.", item["mailbox"], item["sender"], item["subject"])
        elif name == "send":
            with self._lock:
                item = next((held for held in self.state["held"] if held["id"] == details.get("id")), None)
                if item is None:
                    raise ValueError("That mail is no longer waiting.")
                text = brain.clean_reply(details.get("text") or item["draft"])
                if not text:
                    raise ValueError("Write an answer first.")
                item["sending"] = True
            self._changed()
            self._commands.put(("send", {"id": item["id"], "text": text}))
        elif name == "check":
            self._commands.put(("check", {}))
        else:
            raise ValueError("Unknown request.")
        return self.snapshot()

    def _take(self, item_id: str) -> dict | None:
        with self._lock:
            for index, item in enumerate(self.state["held"]):
                if item["id"] == item_id:
                    return self.state["held"].pop(index)
        return None

    # ------------------------------------------------------------ the worker thread
    def start(self) -> None:
        if self._thread is None and self.source is not None:
            self._thread = threading.Thread(target=self._run, daemon=True, name="titip-autopilot")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                name, details = self._commands.get(timeout=2)
            except queue.Empty:
                name, details = "", {}
            try:
                if name == "send":
                    self.send_held(details["id"], details["text"])
                elif name == "check" or (self.state["on"] and self.clock() - self.state["lastCheck"] >= self.interval):
                    self.check()
            except Exception as error:  # one bad mail or a closed browser must not end the thread
                try:
                    self._note("error", f"Stopped this round: {type(error).__name__}.")
                except Exception:
                    pass  # the note could not be saved either (it is on the page): the next round still runs
            finally:
                self._set_busy("")

    def check(self) -> None:
        """One round: every mailbox, at most MAX_PER_CHECK unread mails each."""
        if not self.state["on"] or self.source is None:
            return
        with self._lock:
            self.state["lastCheck"] = int(self.clock())
        quiet = self.quiet_searches()
        for index in list(self.state["accounts"]):
            if quiet and str(index) in self.state["started"]:
                self._quiet_mailbox(index, quiet)
            answering = self._check_mailbox(index)
            if answering is not None and self.state["tidy"]:
                self._tidy_mailbox(index, answering)
            if quiet:
                self._list_unread(index)
        self._changed()

    def _check_mailbox(self, index: int) -> set | None:
        """The answer pass. Returns the keys of the mails it lists, None when the mailbox could not be read."""
        name = self.state["mailboxes"].get(str(index), f"Gmail account {index + 1}")
        self._set_busy(f"Looking for new mail in {name}")
        try:
            mailbox = self.source.open(index, UNREAD_QUERY)
            with self._lock:
                self.state["mailboxes"][str(index)] = mailbox
            listed = self.source.unread()
            answering = {row.key for row in listed}
            rows = [row for row in listed if row.key not in self.state["seen"]]
            if str(index) not in self.state["started"]:
                # The first look at a mailbox: what was already unread stays yours. Only mail that
                # arrives from now on is opened, so switching Autopilot on never answers a backlog.
                with self._lock:
                    self.state["started"][str(index)] = int(self.clock())
                    for row in rows:
                        self.state["seen"][row.key] = int(self.clock())
                waiting = f"{len(rows)} unread mails were" if len(rows) != 1 else "1 unread mail was"
                self._note("left", f"Watching {mailbox} from now on. {waiting} already there and left for you, unopened.", mailbox)
                return answering
            for position in range(min(len(rows), MAX_PER_CHECK)):
                if position:  # the list was left to read a mail: open it again and find the row by its text
                    self.source.open(index, UNREAD_QUERY)
                    current = {row.key: row for row in self.source.unread()}
                    row = current.get(rows[position].key)
                    if row is None:
                        continue
                else:
                    row = rows[0]
                self._handle(index, mailbox, row)
            return answering
        except SourceError as error:
            self._note("error", str(error), name)
            return None
        finally:
            try:
                self.source.close()
            except Exception:
                pass

    # ------------------------------------------------------------ the quiet pass
    def quiet_searches(self) -> list[str]:
        """The owner's Gmail searches for mail that never needs him; [] without the file."""
        try:
            lines = (self.home / "autopilot_quiet.txt").read_text(encoding="utf-8-sig").splitlines()
        except (OSError, ValueError):
            return []
        return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]

    def _quiet_mailbox(self, index: int, searches: list[str]) -> None:
        """Opens the unread mail those searches find, so that it is read. Nothing is answered or judged."""
        name = self.state["mailboxes"].get(str(index), f"Gmail account {index + 1}")
        self._set_busy(f"Reading routine mail in {name}")
        opened, left = 0, MAX_QUIET_PER_CHECK
        try:
            for search in searches:
                query, before = f"{TIDY_QUERY} ({search})", None
                while left > 0:
                    mailbox = self.source.open(index, query)
                    rows = self.source.unread()
                    if not rows or (rows[0].key, len(rows)) == before:  # none left, or this one does not stay read
                        break
                    before, left = (rows[0].key, len(rows)), left - 1
                    at_once = getattr(self.source, "mark_listed_read", None)
                    if at_once:  # all of them with one press, instead of opening each
                        done = at_once()
                        opened += done
                        if done:
                            with self._lock:
                                for row in rows:
                                    self.state["tidied"].pop(row.key, None)
                            self.source.close()
                            continue
                    mail = self.source.read(rows[0], mailbox)
                    opened += 1
                    with self._lock:
                        self.state["tidied"].pop(rows[0].key, None)
                        self.state["held"] = [item for item in self.state["held"] if item.get("sending") or
                                              item["mailbox"] != mailbox or not mail.subject or
                                              thread_key(item["address"], item["subject"]) != thread_key(mail.address, mail.subject)]
                    self.source.close()
        except SourceError as error:
            self._note("error", str(error), name)
        finally:
            try:
                self.source.close()
            except Exception:
                pass
        if opened:
            self._note("left", f"Routine mail that needs nothing from you: {opened} marked read.", name)

    def _list_unread(self, index: int) -> None:
        """Writes down what is still unread in the inbox (the first page), for the state."""
        try:
            self.source.open(index, TIDY_QUERY)
            rows = [row.text for row in self.source.unread()]
            with self._lock:
                self.state["unread"] = rows[:MAX_UNREAD_KEPT]
                if len(rows) < WHOLE_LIST:  # the whole inbox was seen: what is read by now waits for nobody
                    mailbox = self.state["mailboxes"].get(str(index), "")
                    self.state["held"] = [item for item in self.state["held"] if item.get("draft") or item.get("sending")
                                          or item["mailbox"] != mailbox or any(item["subject"] in row for row in rows)]
        except SourceError:
            pass  # the passes before said so already
        finally:
            try:
                self.source.close()
            except Exception:
                pass

    # ------------------------------------------------------------ the tidy pass
    def _tidy_mailbox(self, index: int, answering: set) -> None:
        """The unread mail the answer pass does not list, at most MAX_TIDY_PER_CHECK. None of it is answered."""
        name = self.state["mailboxes"].get(str(index), f"Gmail account {index + 1}")
        self._set_busy(f"Tidying {name}")

        if not self.state["tidySince"]:  # switched on by a version that kept no moment: from now
            with self._lock:
                self._tidy_from_now()
        query = tidy_query(self.state["tidySince"])

        def waiting() -> list:
            """(row, it is an older copy) of the mails to open, in Gmail's order: the newest first.

            Not the answer pass's mail (listed now, or handled before). A mail tidying keeps for you
            stays unread; the same row text further down is an older copy of it, and those are opened."""
            skip = answering | set(self.state["seen"])
            kept, found = set(), []
            for row in self.source.unread():
                if row.key in skip:
                    continue
                if row.key not in self.state["tidied"]:
                    found.append((row, False))
                elif row.key in kept:
                    found.append((row, True))
                kept.add(row.key)
            return found

        try:
            mailbox = self.source.open(index, query)
            rows = waiting()
            for position in range(min(len(rows), MAX_TIDY_PER_CHECK)):
                if position:  # the list was left to read a mail: open it again and find the row by its text
                    self.source.open(index, query)
                    current = {(row.key, older): row for row, older in reversed(waiting())}
                    row, older = current.get((rows[position][0].key, rows[position][1])), rows[position][1]
                    if row is None:
                        continue
                else:
                    row, older = rows[0]
                if older:
                    self._set_busy(f"Reading a mail in {mailbox}")
                    mail = self.source.read(row, mailbox)
                    self._note("left", "A newer copy of this mail waits for you, so this older one stays read.",
                               mailbox, mail.sender, mail.subject)
                else:
                    self._tidy(index, mailbox, row)
        except SourceError as error:
            self._note("error", str(error), name)
        finally:
            try:
                self.source.close()
            except Exception:
                pass

    def _tidy_from_now(self) -> None:
        """Tidying starts over: only mail that arrives from now on is listed. Call with the lock held."""
        self.state["tidySince"] = int(self.clock())
        self.state["tidied"] = {}
        self.state["tidyTries"] = {}

    def _kept_by_tidy(self, key: str) -> None:
        """Remembers a mail the tidy pass leaves unread, so it is not opened again. Call with the lock held."""
        tidied = self.state["tidied"]
        tidied[key] = int(self.clock())
        for old in sorted(tidied, key=tidied.get)[:-MAX_SEEN]:
            del tidied[old]

    def _tidy(self, index: int, mailbox: str, row) -> None:
        """Reads one mail and asks whether it needs you. It stays read only when the model clearly says no."""
        self._set_busy(f"Reading a mail in {mailbox}")
        mail = self.source.read(row, mailbox)
        if mail.address and mail.address.lower() != mailbox.lower():
            self._wrote(mail.address)
        self._set_busy(f"Thinking about a mail from {mail.sender or mail.address or mailbox}")
        verdict = brain.needs_owner(mail, self.ask)
        if self._try_again(row.key, verdict, seen="tidied", tries="tidyTries"):
            self._keep_unread()
            tries = self.state["tidyTries"][row.key]
            return self._note("retry", f"{verdict.reason} Trying again at the next check (try {tries} of {MAX_TRIES}).",
                              mailbox, mail.sender, mail.subject)
        if not verdict.needs:
            return self._note("left", f"Needs nothing from you, so it stays read: {verdict.reason}.",
                              mailbox, mail.sender, mail.subject)
        self._keep_unread()
        with self._lock:
            self._kept_by_tidy(row.key)
            self.state["held"].append({
                "id": secrets.token_hex(6), "at": int(self.clock()), "account": index, "mailbox": mailbox,
                "sender": mail.sender, "address": mail.address, "subject": mail.subject,
                "summary": verdict.summary, "reason": verdict.reason, "draft": "",
            })
        self._note("held", verdict.reason, mailbox, mail.sender, mail.subject)

    def _wrote(self, address: str) -> None:
        with self._lock:
            wrote = self.state["wrote"]
            wrote[address.lower()] = int(self.clock())
            for old in sorted(wrote, key=wrote.get)[:-MAX_SEEN]:
                del wrote[old]

    def _handle(self, index: int, mailbox: str, row) -> None:
        self._set_busy(f"Reading a mail in {mailbox}")
        mail = self.source.read(row, mailbox)
        with self._lock:
            self.state["seen"][row.key] = int(self.clock())
            for key in sorted(self.state["seen"], key=self.state["seen"].get)[:-MAX_SEEN]:
                del self.state["seen"][key]
        if mail.address.lower() == mailbox.lower():
            self._leave()
            return self._note("left", "Your own message, nothing to answer.", mailbox, mail.sender, mail.subject)
        if mail.address:
            self._wrote(mail.address)
        self._set_busy(f"Thinking about a mail from {mail.sender or mail.address}")
        decision = brain.decide(mail, self.profile(), self.ask)
        if self._try_again(row.key, decision):
            self._keep_unread()
            tries = self.state["tries"][row.key]
            return self._note("retry", f"{decision.reason} Trying again at the next check (try {tries} of {MAX_TRIES}).",
                              mailbox, mail.sender, mail.subject)
        if decision.action == brain.IGNORE:
            self._leave()
            return self._note("left", f"No answer needed: {decision.reason}.", mailbox, mail.sender, mail.subject)
        if decision.action == brain.REPLY:
            blocked = self._blocked(index, mail)
            if not blocked:
                self._set_busy(f"Answering {mail.sender or mail.address}")
                try:
                    self.source.reply(mail, decision.reply)
                except SourceError as error:
                    blocked = f"Sending failed: {error}"
                else:
                    with self._lock:
                        day = f"{self._today()}|{index}"
                        self.state["sent"] = {key: count for key, count in self.state["sent"].items() if key[:10] == self._today()}
                        self.state["sent"][day] = self.state["sent"].get(day, 0) + 1
                        self.state["answered"][thread_key(mail.address, mail.subject)] = int(self.clock())
                    return self._note("sent", decision.reply, mailbox, mail.sender, mail.subject)
            decision = brain.Decision(brain.HOLD, blocked, decision.summary, decision.reply)
        self._keep_unread()
        with self._lock:
            self.state["held"].append({
                "id": secrets.token_hex(6), "at": int(self.clock()), "account": index, "mailbox": mailbox,
                "sender": mail.sender, "address": mail.address, "subject": mail.subject,
                "summary": decision.summary, "reason": decision.reason, "draft": decision.reply,
            })
        self._note("held", decision.reason, mailbox, mail.sender, mail.subject)

    def _try_again(self, key: str, decision, seen: str = "seen", tries: str = "tries") -> bool:
        """True when this mail was not judged and gets another look at the next check. It is then
        forgotten as seen, so the next check opens it again; after MAX_TRIES looks it is kept instead.
        The tidy pass keeps its own two lists, named by seen and tries."""
        with self._lock:
            seen, tries = self.state[seen], self.state[tries]
            if not decision.retry:
                tries.pop(key, None)
                return False
            count = tries.pop(key, 0) + 1
            if count >= MAX_TRIES:
                return False
            tries[key] = count  # put back last, so the oldest entries are the first to go
            for old in list(tries)[:-MAX_TRIED]:
                del tries[old]
            seen.pop(key, None)
            return True

    def _leave(self) -> None:
        """A mail that needs no answer: unread again, unless you chose that it stays read ("leftRead")."""
        if not self.state["leftRead"]:
            self._keep_unread()

    def _keep_unread(self) -> None:
        """What is left for you should still look new in Gmail. Best effort: the mail is not opened twice either way."""
        keep = getattr(self.source, "keep_unread", None)
        if keep is None:
            return
        try:
            keep()
        except Exception:
            pass

    def _blocked(self, index: int, mail) -> str:
        """Why an answer the rules allow still waits for the owner; '' when it may go."""
        if self.state["mode"] == "review":
            return "You asked to see every answer first."
        if self.state["sent"].get(f"{self._today()}|{index}", 0) >= MAX_AUTO_PER_DAY:
            return f"Today's limit of {MAX_AUTO_PER_DAY} automatic answers is used up."
        last = self.state["answered"].get(thread_key(mail.address, mail.subject), 0)
        if self.clock() - last < THREAD_QUIET_S:
            return "This conversation already got an automatic answer today."
        return ""

    def send_held(self, item_id: str, text: str) -> None:
        """Send the owner's wording to the sender of a waiting mail."""
        with self._lock:
            item = next((held for held in self.state["held"] if held["id"] == item_id), None)
        if item is None or self.source is None:
            return
        self._set_busy(f"Sending your answer to {item['sender'] or item['address']}")
        try:
            self.source.open(item["account"], find_query(item["address"], item["subject"]))
            rows = self.source.unread(any_state=True)
            if not rows:
                raise SourceError("Could not find that mail in Gmail any more.")
            mail = self.source.read(rows[0], item["mailbox"])
            if mail.address.lower() == item["mailbox"].lower():
                raise SourceError("You already answered this conversation in Gmail. Nothing was sent.")
            if mail.address.lower() != item["address"].lower():
                raise SourceError("The mail found in Gmail is from someone else. Nothing was sent.")
            self.source.reply(mail, text)
        except SourceError as error:
            with self._lock:
                item.pop("sending", None)
                item["error"] = str(error)
            self._note("error", f"Not sent. {error}", item["mailbox"], item["sender"], item["subject"])
            return
        finally:
            try:
                self.source.close()
            except Exception:
                pass
        self._take(item_id)
        with self._lock:
            self.state["answered"][thread_key(item["address"], item["subject"])] = int(self.clock())
        self._note("sent", text, item["mailbox"], item["sender"], item["subject"])


# ------------------------------------------------------------ invented mail, for --demo and the tests

class DemoRow:
    def __init__(self, key: str, text: str):
        self.key, self.text = key, text


DEMO_MAIL = (
    ("Field Notes Weekly", "newsletter@fieldnotes.example", "Issue 48: paper sizes",
     "This week: why A4 won, and three notebooks worth their price. Unsubscribe any time."),
    ("Tomas Lind", "tomas@lind.example", "Can I use your template?",
     "Hi, I found your label template. Is it free to use for a school project? Thanks, Tomas"),
    ("Harbor Print Co.", "billing@harborprint.example", "Invoice 2291 is due",
     "Please transfer the payment for invoice 2291 to our bank account this week."),
)


class DemoGmail:
    """Three invented mails that arrive one per look, so every path of the page can be tried."""

    mailbox = "nadia@mail.example"

    def __init__(self):
        self.arrived = 0
        self.sent: list[tuple[str, str]] = []

    def open(self, account: int, query: str) -> str:
        if query == UNREAD_QUERY:
            self.arrived = min(self.arrived + 1, len(DEMO_MAIL) + 1)
            self.rows = [DemoRow(f"demo-{n}", f"unread, {DEMO_MAIL[n][0]} , {DEMO_MAIL[n][2]}") for n in range(max(0, self.arrived - 1))]
        else:
            self.rows = [DemoRow(f"demo-{n}", mail[2]) for n, mail in enumerate(DEMO_MAIL) if mail[1] in query]
        return self.mailbox

    def unread(self, any_state: bool = False) -> list:
        return list(self.rows)

    def read(self, row, mailbox: str) -> brain.Mail:
        sender, address, subject, text = DEMO_MAIL[int(row.key.split("-")[1])]
        return brain.Mail(mailbox, sender, address, subject, text)

    def reply(self, mail: brain.Mail, text: str) -> None:
        self.sent.append((mail.address, text))

    def keep_unread(self) -> bool:
        return True

    def close(self) -> None:
        pass


def demo_ask(prompt: str) -> str:
    """Stands in for the model in --demo: a fixed answer per invented mail."""
    if "Invoice 2291" in prompt:
        return json.dumps({"action": "reply", "reason": "a short answer helps", "summary": "They ask you to pay invoice 2291.",
                           "reply": "Hello,\n\nThank you for the reminder. I will check the invoice and come back to you.\n\nNadia"})
    if "template" in prompt:
        return json.dumps({"action": "reply", "reason": "a simple question about a public project",
                           "summary": "Tomas asks if the label template is free for a school project.",
                           "reply": "Hi Tomas,\n\nYes, it is free to use. Good luck with the project.\n\nNadia"})
    return json.dumps({"action": "ignore", "reason": "a newsletter", "summary": "", "reply": ""})
