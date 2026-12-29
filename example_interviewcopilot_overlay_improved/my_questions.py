"""My questions for the interviewer, asked one at a time.

When I open a prepared answer that is a list of questions ("Do you have any questions for us?"),
the list becomes a small plan: the screen shows one question to ask now, and while the interviewer
answers, a small model request (QUESTIONS_SYSTEM) says which of my other questions they have
already answered and writes one short sentence to say before the next question.

The plan is mine to change at any moment: a question can be taken out ("do not ask"), put back,
moved up or down, or picked to be asked now. The model never changes the order.

actions.py keeps one plan per session and calls the model; the overlay shows the plan
(js/my_questions.js). Nothing here is stored: a plan lives as long as the server runs.
"""

from __future__ import annotations

import json
import re
from typing import Any

MIN_QUESTIONS = 2  # an entry with fewer question lines is an answer, not a list of questions
CLOSING_LINE = "Those are all my questions. Thank you, this was very helpful."

OPEN, ANSWERED, SKIPPED = "open", "answered", "skipped"

_NUMBER = re.compile(r"^\s*(?:\d+\s*[.)]|[-*•])\s*")


def split_questions(answer: str) -> tuple[str, list[str]]:
    """(what I say first, my questions) of a prepared answer. One question per line that ends with
    a question mark; list numbers are dropped. Lines before the first question are the lead-in
    ("Yes, a few."). The list is empty when the entry is not a list of questions."""
    intro: list[str] = []
    questions: list[str] = []
    for raw in str(answer or "").splitlines():
        line = _NUMBER.sub("", raw).strip()
        if not line:
            continue
        if line.endswith("?"):
            questions.append(line)
        elif not questions:
            intro.append(line)
    if len(questions) < MIN_QUESTIONS:
        return "", []
    return " ".join(intro), questions


def _same(first: str, second: str) -> bool:
    words = lambda text: set(re.findall(r"[a-z0-9]{3,}", text.lower()))  # noqa: E731
    one, two = words(first), words(second)
    return bool(one) and len(one & two) / len(one | two) >= 0.7


class QuestionPlan:
    def __init__(self, intro: str, questions: list[str], now: float) -> None:
        self.intro = intro
        self.items: list[dict[str, str]] = []
        self.current = ""  # id of the question to ask now
        self.shown = ""  # id of the last question put on screen: the one I most likely asked
        self.since = now  # interviewer speech after this time has not been looked at yet
        self.active = True
        self.add(questions)

    # ---- Reading

    def item(self, item_id: str) -> dict[str, str] | None:
        return next((item for item in self.items if item["id"] == item_id), None)

    def open_items(self) -> list[dict[str, str]]:
        return [item for item in self.items if item["status"] == OPEN]

    def next_item(self) -> dict[str, str] | None:
        return next(iter(self.open_items()), None)

    def snapshot(self) -> dict[str, Any]:
        return {
            "type": "myq.state",
            "active": self.active,
            "current": self.current,
            "items": [dict(item) for item in self.items],
        }

    def first_text(self) -> str:
        """What goes on screen when the list is opened: the lead-in and the first question."""
        first = self.next_item()
        self.shown = first["id"] if first else ""
        return "\n\n".join(part for part in (self.intro, first["text"] if first else "") if part)

    # ---- Changes I make by hand

    def add(self, questions: list[str]) -> None:
        """Questions of another list (for example one for each interviewer) join the end."""
        for text in questions:
            if not any(_same(text, item["text"]) for item in self.items):
                self.items.append({"id": f"q{len(self.items) + 1}", "text": text, "status": OPEN})
        self._settle()

    def set_status(self, item_id: str, status: str) -> bool:
        item = self.item(item_id)
        if not item or status not in (OPEN, ANSWERED, SKIPPED):
            return False
        item["status"] = status
        self._settle()
        return True

    def move(self, item_id: str, steps: int) -> bool:
        """Up (-1) or down (+1) among the questions still to ask."""
        item = self.item(item_id)
        if not item or item["status"] != OPEN or steps not in (-1, 1):
            return False
        waiting = self.open_items()
        place = waiting.index(item) + steps
        if not 0 <= place < len(waiting):
            return False
        other = waiting[place]
        first, second = self.items.index(item), self.items.index(other)
        self.items[first], self.items[second] = self.items[second], self.items[first]
        # The question I am asking stays the same unless it was one of the two.
        self._settle(keep_current=self.current not in (item["id"], other["id"]))
        return True

    def pick(self, item_id: str) -> dict[str, str] | None:
        """Ask this one now: it goes before the other questions still to ask."""
        item = self.item(item_id)
        if not item:
            return None
        item["status"] = OPEN
        self.items.remove(item)
        waiting = self.open_items()
        self.items.insert(self.items.index(waiting[0]) if waiting else len(self.items), item)
        self.current = self.shown = item["id"]
        self.active = True
        return item

    def _settle(self, keep_current: bool = True) -> None:
        """The question on screen must be one still to ask: otherwise it is the next one."""
        current = self.item(self.current)
        if keep_current and current and current["status"] == OPEN:
            return
        following = self.next_item()
        self.current = following["id"] if following else ""

    # ---- After the interviewer answered

    def apply(self, result: dict[str, Any], now: float) -> str:
        """Take in what the model found. Returns what I say next: the reaction and the next question."""
        for item_id in result.get("answered", []):
            item = self.item(item_id)
            if item and item["status"] == OPEN:
                item["status"] = ANSWERED
        self.since = now
        self._settle(keep_current=False)
        reaction = str(result.get("reaction") or "").strip()
        following = None if result.get("closing") else self.item(self.current)
        if not following:
            self.active = False
            self.current = ""
            return "\n\n".join(part for part in (reaction, CLOSING_LINE) if part)
        self.shown = following["id"]
        return "\n\n".join(part for part in (reaction, following["text"]) if part)

    def note(self, result: dict[str, Any], now: float) -> None:
        """The interviewer answered some of my questions and then asked me something: the screen
        gets my answer to that, and the plan only moves on to the next question."""
        shown = self.shown
        self.apply({"answered": result.get("answered", []), "closing": False}, now)
        self.shown = shown  # the next question is not on screen yet: my answer is
        if not self.current:
            self.active = True  # the closing line is said after my answer, on the next request

    def waiting_to_show(self) -> bool:
        """The question to ask now was never on screen (I was answering a question of theirs)."""
        return self.shown != self.current

    def preview(self, result: dict[str, Any]) -> str:
        """The same text as apply(), without changing the plan (an answer written ahead)."""
        answered = set(result.get("answered", []))
        reaction = str(result.get("reaction") or "").strip()
        following = None
        if not result.get("closing"):
            following = next((item for item in self.open_items() if item["id"] not in answered), None)
        return "\n\n".join(part for part in (reaction, following["text"] if following else CLOSING_LINE) if part)


QUESTIONS_SYSTEM = """
I am the candidate in a job interview, and it is my turn to ask questions. You follow what the interviewer answers and help me with what to say next. I am a Brazilian Portuguese speaker with non-fluent English.

<asked_now> is the question I most likely just asked; "(none)" means I have not asked one since they last spoke. <open_questions> are the other questions I still plan to ask: an id, then the question. <interviewer_said> is what the interviewer said since then, from automatic speech recognition: it can have wrong words and no punctuation.

Reply with one JSON object and nothing else, in this form:
{"asks_me": false, "answered": ["q2"], "reaction": "...", "closing": false}

- "answered": the ids of the questions, from <asked_now> and <open_questions>, that the interviewer has now answered. Count <asked_now> as answered when they spoke about its subject, also when the answer was short or when they said that someone else can tell me more. It is not answered when they spoke about something else, or only said a filler such as "perfect" or "okay". Count an open question as answered only when what they said already gives its answer, so that asking it now would sound as if I had not listened. When in doubt about an open question, leave it out.
- "reaction": one short sentence that I say before my next question. It is my own comment on one thing they just said, the one that matters most for me: what I think of it, or what it means for me in the role. It is not a report of what they said. It points at the subject with one or two words at most and never repeats their facts: no numbers, no names of tools or people, no list of the things they named. Someone who hears only my sentence learns my view, not their answer. At most 12 words. Short, everyday words that are easy to pronounce. Good: "That is a good size for a team." / "Good, so the tools are already part of the daily work." / "That makes the first months clear for me." / "Okay, that balance fits what I like to do." Bad: "Good to know, the two teams have twelve developers and use Copilot for reviews and tests." (their facts again) / "You mentioned the next step is a technical interview." (a recap) / "That's great!" or "That sounds interesting." (empty praise) / "A good mix of leadership and hands-on work." (two things, and words they did not use). No question, no claim about my past experience, and no fact they did not say. Never write wouldn't, couldn't, shouldn't, can't, won't or weren't. Use "" when they have not said anything with content yet: a filler, "sure, go ahead", or only the invitation to ask my questions.
- "asks_me": true only when the interviewer asked me something that I have to answer with a fact or an opinion of mine (for example "when could you start?", "and you, have you used it?"). "Does that answer your question?", "does that make sense?" and "anything else?" are not such questions.
- "closing": true only when the interviewer clearly ends the interview, or says there is no time for more questions.
""".strip()


def build_messages(plan: QuestionPlan, said: str) -> list[dict[str, str]]:
    current = None if plan.waiting_to_show() else plan.item(plan.current)
    others = [item for item in plan.open_items() if item is not current]
    asked = f'<asked_now id="{current["id"]}">\n{current["text"]}\n</asked_now>' if current else "<asked_now>\n(none)\n</asked_now>"
    listed = "\n".join(f"{item['id']}: {item['text']}" for item in others) or "(none)"
    user = f"{asked}\n\n<open_questions>\n{listed}\n</open_questions>\n\n<interviewer_said>\n{said}\n</interviewer_said>"
    return [{"role": "system", "content": QUESTIONS_SYSTEM}, {"role": "user", "content": user}]


ECHO_MIN_WORDS = 4  # this many of their words in my sentence...
ECHO_MIN_SHARE = 0.6  # ...making up this share of it: I am saying their answer back
PLAIN_REACTIONS = ("Thanks, that helps.", "Okay, that is clear.", "Good, that makes sense.")
_COMMON = set(
    "that this with have from they them their your about what when which would could should there then than "
    "good know make makes sense okay thanks helps clear already more most also very just like well will been "
    "into role team teams work first next step steps".split()
)


def echoes(reaction: str, said: str) -> bool:
    """True when the reaction is mostly the interviewer's own words: a recap, not a comment."""
    words = lambda text: [word for word in re.findall(r"[a-z0-9]+", text.lower()) if (len(word) > 3 or word.isdigit()) and word not in _COMMON]  # noqa: E731
    mine, theirs = words(reaction), set(words(said))
    shared = [word for word in mine if word in theirs]
    return len(shared) >= ECHO_MIN_WORDS and len(shared) / len(mine) >= ECHO_MIN_SHARE


def plain_reaction(plan: QuestionPlan) -> str:
    """A neutral sentence in place of a recap; a different one as the questions go by."""
    done = sum(1 for item in plan.items if item["status"] == ANSWERED)
    return PLAIN_REACTIONS[done % len(PLAIN_REACTIONS)]


def parse_reply(reply: str, plan: QuestionPlan) -> dict[str, Any] | None:
    """The model's JSON as {"asks_me", "answered", "reaction", "closing"}. None when it is not usable."""
    match = re.search(r"\{.*\}", reply or "", re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    known = {item["id"] for item in plan.open_items()}
    answered = data.get("answered") if isinstance(data.get("answered"), list) else []
    reaction = re.sub(r"\s+", " ", str(data.get("reaction") or "")).strip()
    return {
        "asks_me": data.get("asks_me") is True,
        "answered": [item_id for item_id in answered if item_id in known],
        "reaction": reaction,
        "closing": data.get("closing") is True,
    }
