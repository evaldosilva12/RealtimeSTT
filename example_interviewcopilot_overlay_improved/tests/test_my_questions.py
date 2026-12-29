"""Checks for "my questions" (my_questions.py and its flow in actions.py). No speech recognition
and no real model call.

Run from the app folder with the app's venv:
    python tests/test_my_questions.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
_folder = tempfile.TemporaryDirectory()
os.environ["INTERVIEW_COPILOT_DB"] = str(Path(_folder.name) / "test.sqlite3")

import answer_bank as ab  # noqa: E402
import my_questions as mq  # noqa: E402
import prompt_builder  # noqa: E402

LIST = (
    "Yes, a few.\n\n1. What is the team like?\n\n2. What are the priorities for the first six months?\n\n"
    "3. How do the teams use AI today?\n\n4. What are the next steps?"
)
BANK = [
    {"id": "questions-for-them", "title": "Questions", "question": "Do you have any questions for us?", "answer": LIST},
    {"id": "next-steps", "title": "Next steps", "question": "Anything else you want to ask?",
     "answer": "Yes, two quick ones.\n\nWhat does the process look like? And when would I start?\n\nI am available now."},
    {"id": "start-date", "title": "Start date", "question": "When would you be available to start?",
     "answer": "I can start in two weeks."},
]


def test_split() -> None:
    intro, questions = mq.split_questions(LIST)
    assert intro == "Yes, a few." and len(questions) == 4
    assert questions[1] == "What are the priorities for the first six months?"
    assert mq.split_questions(BANK[1]["answer"]) == ("", [])  # one line of questions: an answer, not a list
    assert mq.split_questions("I can start in two weeks.") == ("", [])
    assert mq.split_questions("- First one?\n* Second one?\n2) Third one?")[1] == ["First one?", "Second one?", "Third one?"]


def test_plan() -> None:
    plan = mq.QuestionPlan(*mq.split_questions(LIST), now=100.0)
    ids = lambda: [item["id"] for item in plan.open_items()]  # noqa: E731
    assert plan.current == "q1" and plan.first_text() == "Yes, a few.\n\nWhat is the team like?"
    # Do not ask, and put back.
    assert plan.set_status("q2", mq.SKIPPED) and ids() == ["q1", "q3", "q4"] and plan.current == "q1"
    assert plan.set_status("q2", mq.OPEN) and ids() == ["q1", "q2", "q3", "q4"]
    # Order: only among the questions still to ask; the one on screen follows the first place.
    assert plan.move("q4", -1) and ids() == ["q1", "q2", "q4", "q3"] and plan.current == "q1"
    assert not plan.move("q1", -1) and not plan.move("q3", 1)
    assert plan.move("q1", 1) and ids() == ["q2", "q1", "q4", "q3"] and plan.current == "q2"
    # Taking out the one on screen puts the next one there.
    assert plan.set_status("q2", mq.SKIPPED) and plan.current == "q1"
    # Ask this one now.
    assert plan.pick("q3")["id"] == "q3" and ids() == ["q3", "q1", "q4"] and plan.current == "q3"
    assert plan.pick("q2")["status"] == mq.OPEN and ids()[0] == "q2"  # a question that was out comes back
    # A written-ahead answer does not change the plan; opening it does.
    result = {"answered": ["q2", "q1"], "reaction": "Eight developers is a good size.", "closing": False}
    assert plan.preview(result) == "Eight developers is a good size.\n\nHow do the teams use AI today?"
    assert ids() == ["q2", "q3", "q1", "q4"] and plan.since == 100.0
    assert plan.apply(result, 200.0) == plan.preview({**result, "answered": []})
    assert ids() == ["q3", "q4"] and plan.current == "q3" and plan.since == 200.0
    # The end: nothing left, or the interviewer closes.
    assert plan.apply({"answered": ["q3"], "reaction": "", "closing": True}, 300.0) == mq.CLOSING_LINE
    assert not plan.active and plan.snapshot()["active"] is False
    plan = mq.QuestionPlan("", ["One?", "Two?"], now=0.0)
    assert plan.apply({"answered": ["q1", "q2"], "reaction": "Good to know."}, 1.0) == f"Good to know.\n\n{mq.CLOSING_LINE}"
    # A second list joins the first, without the questions it already has.
    plan = mq.QuestionPlan("", ["What is the team like?", "Two?"], now=0.0)
    plan.add(["What is the team like", "And what are the next steps?"])
    assert [item["text"] for item in plan.items][-1] == "And what are the next steps?" and len(plan.items) == 3


def test_reply() -> None:
    plan = mq.QuestionPlan(*mq.split_questions(LIST), now=0.0)
    plan.set_status("q4", mq.SKIPPED)
    plan.first_text()  # the first question is on screen
    good = '```json\n{"asks_me": false, "answered": ["q1", "q4", "zz"], "reaction": " Eight is \\n a good size. ", "closing": false}\n```'
    assert mq.parse_reply(good, plan) == {"asks_me": False, "answered": ["q1"], "reaction": "Eight is a good size.", "closing": False}
    assert mq.parse_reply('{"asks_me": true}', plan)["asks_me"] is True
    assert mq.parse_reply("no json here", plan) is None and mq.parse_reply("[1, 2]", plan) is None
    user = mq.build_messages(plan, "we are eight people")[1]["content"]
    assert '<asked_now id="q1">' in user and "q2: What are the priorities" in user and "q4" not in user


def test_echo() -> None:
    said = "You would manage two development teams, about 12 developers in total. They use GitHub Copilot every day for code review and tests."
    assert mq.echoes("Good to know, the two teams have 12 developers and already use Copilot for reviews and tests.", said)
    assert mq.echoes("You mentioned two development teams and Copilot for code review.", said)
    assert not mq.echoes("That is a good size for a team.", said)
    assert not mq.echoes("Good, so the tools are already part of the daily work.", said)
    assert not mq.echoes("", said)
    plan = mq.QuestionPlan("", ["One?", "Two?"], now=0.0)
    assert mq.plain_reaction(plan) in mq.PLAIN_REACTIONS


def test_flow() -> None:
    from actions import ActionService
    from storage import Storage

    class ScriptedLLM:
        enabled = secondary_enabled = False
        openai_enabled = True

        def __init__(self) -> None:
            self.turns: list[str] = []  # replies of the "my questions" request, in order
            self.answers: list[str] = []  # replies of the ordinary answer request
            self.said: list[str] = []

        async def complete_openai_chat(self, messages, on_delta, model=None, temperature=0.0, max_tokens=0) -> str:
            system = messages[0]["content"]
            if system.startswith(prompt_builder.PICK_SYSTEM):
                return "none"
            if system == mq.QUESTIONS_SYSTEM:
                self.said.append(messages[1]["content"].split("<interviewer_said>\n")[1].split("\n</interviewer_said>")[0])
                return self.turns.pop(0)
            reply = self.answers.pop(0)
            await on_delta(reply)
            return reply

    async def run() -> None:
        with tempfile.TemporaryDirectory() as folder:
            storage = Storage(Path(folder) / "myq.sqlite3")
            profile = storage.ensure_default_interview_profile()
            storage.replace_answer_bank(profile["id"], ab.validate_entries(BANK))
            storage.create_session("s1")
            events: list[dict] = []
            llm = ScriptedLLM()

            async def emit(event: dict) -> None:
                events.append(event)

            service = ActionService(storage, llm, emit)
            clock = [1000.0]
            service.now = lambda: clock[0]

            def hear(text: str) -> None:
                clock[0] += 30
                utterance = str(uuid.uuid4())
                storage.save_utterance(utterance, "s1", "other", "final", text)
                storage.connection.execute("UPDATE utterances SET created_at = ? WHERE id = ?", (clock[0], utterance))

            async def answer(text: str, **extra) -> dict:
                events.clear()
                action_id = str(uuid.uuid4())
                await service.request("s1", {"action_id": action_id, "action_type": "answer_last_n", "text": text, **extra})
                await service.running[action_id]
                return [event for event in events if event["type"] == "action.completed"][-1]

            def plan_state() -> dict:
                return [event for event in events if event["type"] == "myq.state"][-1]

            def statuses() -> dict:
                return {item["id"]: item["status"] for item in service.question_plans["s1"].items}

            # An ordinary prepared answer starts nothing.
            events.clear()
            await service.show_bank_answer("s1", {"action_id": "b0", "entry_id": "start-date"})
            assert "s1" not in service.question_plans and not [e for e in events if e["type"] == "myq.state"]

            # Opening the list of questions: the screen gets the lead-in and the first question only.
            await service.show_bank_answer("s1", {"action_id": "b1", "entry_id": "questions-for-them", "text": "any questions"})
            done = [event for event in events if event["type"] == "action.completed"][-1]
            assert done["response"] == "Yes, a few.\n\nWhat is the team like?" and done["bank_ids"] == ["questions-for-them"]
            assert plan_state()["active"] and plan_state()["current"] == "q1" and len(plan_state()["items"]) == 4

            # The invitation itself is nothing to react to: the question on screen stays.
            hear("Do you have any questions for us?")
            llm.turns = ['{"asks_me": false, "answered": [], "reaction": "", "closing": false}']
            done = await answer("Do you have any questions for us?")
            assert done["response"].startswith("(No question yet") and statuses()["q1"] == "open"

            # The interviewer answers q1 and, in passing, q3: reaction, then q2.
            hear("You would lead eight developers. They already use AI tools every day.")
            llm.turns = ['{"asks_me": false, "answered": ["q1", "q3"], "reaction": "Eight developers is a good size.", "closing": false}']
            done = await answer("You would lead eight developers. They already use AI tools every day.")
            assert done["response"] == "Eight developers is a good size.\n\nWhat are the priorities for the first six months?"
            assert done["kind"] == "my_question" and done["bank_ids"] == []
            assert statuses() == {"q1": "answered", "q2": "open", "q3": "answered", "q4": "open"}
            assert plan_state()["current"] == "q2"
            assert "Do you have any questions for us? You would lead eight" in llm.said[-1]  # all since the list opened
            log = storage.session_completed_actions("s1")
            assert log[-1]["response"] == done["response"]  # part of the interview record

            # By hand: q3 back, moved first, then taken out again; q4 not to be asked.
            for message in (
                {"type": "myq.restore", "id": "q3"},
                {"type": "myq.move", "id": "q3", "steps": -1},
            ):
                events.clear()
                await service.question_command("s1", message)
            assert [item["id"] for item in service.question_plans["s1"].open_items()] == ["q3", "q2", "q4"]
            shown = [event for event in events if event["type"] == "action.completed"]
            assert shown and shown[-1]["response"] == "How do the teams use AI today?"  # the screen follows the plan
            events.clear()
            await service.question_command("s1", {"type": "myq.skip", "id": "q3"})
            assert [event for event in events if event["type"] == "action.completed"][-1]["response"].startswith("What are the priorities")
            events.clear()
            await service.question_command("s1", {"type": "myq.skip", "id": "q4"})
            assert not [event for event in events if event["type"] == "action.completed"]  # not the one on screen
            assert statuses() == {"q1": "answered", "q2": "open", "q3": "skipped", "q4": "skipped"}

            # A draft (Auto: button) changes nothing until I open it.
            hear("Mostly the backlog, and page speed.")
            llm.turns = ['{"asks_me": false, "answered": ["q2"], "reaction": "Page speed is a clear place to start.", "closing": false}']
            done = await answer("Mostly the backlog, and page speed.", draft=True, auto=True)
            assert done["draft"] and done["response"] == f"Page speed is a clear place to start.\n\n{mq.CLOSING_LINE}"
            assert statuses()["q2"] == "open" and service.question_plans["s1"].active
            await service.accept_draft("s1", {"action_id": done["action_id"]})
            assert statuses()["q2"] == "answered" and not service.question_plans["s1"].active
            assert plan_state()["active"] is False

            # The list is closed: answers are ordinary again.
            llm.answers = ["I can start in two weeks, more or less."]
            done = await answer("When could you start?")
            assert done["response"] == llm.answers[0] if llm.answers else done["response"].startswith("I can start")

            # While asking, a question for me gets an ordinary answer and the plan stays.
            await service.question_command("s1", {"type": "myq.pick", "id": "q4"})
            assert service.question_plans["s1"].active and service.question_plans["s1"].current == "q4"
            hear("Before that, when could you start?")
            llm.turns = ['{"asks_me": true, "answered": [], "reaction": "", "closing": false}']
            llm.answers = ["I could start in about two weeks from an offer."]
            done = await answer("Before that, when could you start?")
            assert done["response"].startswith("I could start") and service.question_plans["s1"].current == "q4"
            assert not service.question_plans["s1"].waiting_to_show()  # q4 was on screen: still the one I asked
            # What they said before asking me is taken in, and is not read again on the next request.
            hear("The next step is a call with the director. And what salary do you expect?")
            llm.turns = ['{"asks_me": true, "answered": ["q4"], "reaction": "", "closing": false}']
            llm.answers = ["I am looking for a range that fits the role."]
            done = await answer("The next step is a call with the director. And what salary do you expect?")
            assert done["response"].startswith("I am looking") and statuses()["q4"] == "answered"
            assert service.question_plans["s1"].active
            hear("Okay, that works.")
            llm.turns = ['{"asks_me": false, "answered": [], "reaction": "", "closing": false}']
            done = await answer("Okay, that works.")
            # Nothing to react to, but my closing line was never on screen: now it is.
            assert llm.said[-1] == "Okay, that works." and done["response"] == mq.CLOSING_LINE

            # Done by hand.
            await service.question_command("s1", {"type": "myq.close"})
            assert plan_state()["active"] is False
            json.dumps(plan_state())  # what goes to the windows is plain JSON
            storage.connection.close()

    asyncio.run(run())


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_") and callable(test):
            test()
            print("ok", name)
    print("all my-questions checks passed")
