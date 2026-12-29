"""Checks for the answer bank that need no speech recognition and no model call.

Run from the app folder with the app's venv:
    python tests/test_answer_bank.py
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

BANK = [
    {"id": "about-yourself", "title": "About Yourself", "question": "Tell me a little bit about yourself.",
     "variants": ["Please introduce yourself briefly."], "answer": "I have fifteen years in software.\n\nI enjoy solving business problems."},
    {"id": "leaving-908", "title": "Leaving 908", "question": "Why did you leave 908 Engineering?",
     "answer": "The company closed its technology group."},
    {"id": "salary-expectations", "title": "Salary", "question": "What are your salary expectations?",
     "answer": "I was thinking around one hundred thousand."},
    {"id": "start-date", "title": "Start date", "question": "When would you be available to start?",
     "answer": "I can start in two weeks."},
]


def test_validate() -> None:
    entries = ab.validate_entries(BANK)
    assert [entry["id"] for entry in entries] == ["about-yourself", "leaving-908", "salary-expectations", "start-date"]
    assert entries[1]["variants"] == [] and entries[1]["category"] == ""
    assert ab.validate_entries([{"question": "Q?", "answer": "A."}])[0]["id"] == "item-1"
    for bad in ({}, [], [{"question": "Q?"}], [{"question": "Q", "answer": "A", "variants": "x"}],
                [{"id": "a b", "question": "Q", "answer": "A"}],
                [{"id": "a", "question": "Q", "answer": "A"}, {"id": "a", "question": "Q", "answer": "A"}]):
        try:
            ab.validate_entries(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def test_text_helpers() -> None:
    assert ab.normalize_speech("why did you leave  nine oh eight engineering") == "why did you leave 908 engineering"
    assert ab.normalize_speech("I have one dog") == "I have one dog"  # a single number word stays
    assert ab.split_parts("Tell me about yourself. Why did you leave? And how do you lead") == [
        "Tell me about yourself", "Why did you leave", "how do you lead"]
    assert ab.split_parts("what is your salary and when can you start") == ["what is your salary", "when can you start"]


def test_markers() -> None:
    by_id = {entry["id"]: entry for entry in ab.validate_entries(BANK)}
    text, ids = ab.expand_markers("[[salary-expectations]]\n[[start-date]]", by_id)
    assert ids == ["salary-expectations", "start-date"]
    assert text == "I was thinking around one hundred thousand.\n\nI can start in two weeks."
    text, ids = ab.expand_markers("[[start-date]]\n\nI am also open to a later date.", by_id)
    assert text == "I can start in two weeks.\n\nI am also open to a later date." and ids == ["start-date"]
    assert ab.expand_markers("[[no-such-entry]]", by_id) == ("", [])
    assert ab.expand_markers("Plain answer.", by_id) == ("Plain answer.", [])

    # Streaming: whatever the chunk borders, the screen never shows a piece of a marker,
    # and what was shown is always the start of the final text.
    raw = "[[about-yourself]]\n\nOne more thing: I like [brackets] too.\n[[start-date]]"
    final, _ = ab.expand_markers(raw, by_id)
    for size in (1, 2, 3, 5, 7, 50, 500):
        stream, shown = ab.MarkerStream(by_id), ""
        for start in range(0, len(raw), size):
            shown += stream.feed(raw[start : start + size])
            assert "[[" not in shown and final.startswith(shown), (size, shown)
        assert stream.finish() == (final, ["about-yourself", "start-date"])
    stream = ab.MarkerStream(by_id)
    assert stream.feed("[[about-") == "" and stream.feed("yourself]]").startswith("I have fifteen years")


def test_shared_words() -> None:
    answer = "We agreed it was a good time for me to move on after the two-year project ended in September."
    assert ab.shared_words("After the project ended, we agreed it was time to move on.", answer) > 0.9
    assert ab.shared_words("I enjoy building tools for people and solving problems.", answer) < 0.3
    assert ab.shared_words("", answer) == 0.0


def test_search() -> None:
    index = ab.AnswerIndex(ab.validate_entries(BANK))
    first = lambda text: [option["id"] for option in ab.pick_options(index.search(text))]  # noqa: E731
    assert first("Tell me about yourself")[:1] == ["about-yourself"]
    assert first("why did you leave nine oh eight engineering")[:1] == ["leaving-908"]
    assert first("Okay, give me a second to share my screen.") == []
    assert first("") == []
    if index.semantic:
        both = first("What are your salary expectations? When could you start?")
        assert both[:2] == ["salary-expectations", "start-date"], both
        assert len(index.nearest("something unrelated to anything", 3)) == 3
    else:
        print("  (local embedding model not available: semantic checks skipped)")


def test_long_speech() -> None:
    words = [f"w{number}" for number in range(100)]
    windows = ab.split_windows(" ".join(words))
    assert windows[0].split() == words[:24] and windows[1].split()[0] == "w12"
    assert windows[-1].split()[-1] == "w99" and all(len(window.split()) <= 24 for window in windows)
    # The speech goes on: the windows that were complete do not change.
    assert ab.split_windows(" ".join(words + ["more", "words"]))[: len(windows) - 1] == windows[:-1]
    assert ab.split_windows("a short piece") == ["a short piece"]
    long_text = " ".join(f"word{number}" for number in range(400))
    recent = ab.recent_speech(long_text)
    assert len(recent) <= ab.MAX_QUERY_CHARS and long_text.endswith(recent)
    assert (400 - len(recent.split())) % ab.WINDOW_STEP == 0
    assert ab.recent_speech("short") == "short"

    # A question at the end of a long speech with no punctuation is found, the small talk before it is not.
    index = ab.AnswerIndex(ab.validate_entries(BANK))
    talk = " ".join(["so we have an office there too and I travel a lot down to the other city you know"] * 6)
    ids = [option["id"] for option in ab.pick_options(index.search(f"{talk} so why did you leave 908 engineering"))]
    assert ids[:1] == ["leaving-908"], ids


def test_option_filter() -> None:
    steady = ab.OptionFilter()
    weak = {"id": "weak", "score": 0.6, "via": "semantic"}
    strong = {"id": "strong", "score": 0.7, "via": "both"}
    ids = lambda options: [option["id"] for option in options]  # noqa: E731
    assert ids(steady.filter("u1", [weak, strong], False, 10.0)) == ["strong"]  # a strong match shows at once
    assert ids(steady.filter("u1", [weak, strong], False, 11.0)) == ["strong"]
    assert ids(steady.filter("u1", [strong], False, 11.5)) == ["strong"]  # the weak one flashed by: never shown
    assert ids(steady.filter("u1", [weak, strong], False, 12.0)) == ["strong"]  # back: counted from now
    assert ids(steady.filter("u1", [weak, strong], False, 14.6)) == ["weak", "strong"]  # it stayed: shown
    assert ids(steady.filter("u2", [weak], False, 15.0)) == []  # new speech starts over
    assert ids(steady.filter("u2", [weak], True, 15.1)) == ["weak"]  # the end of the speech shows what fits
    assert strong["strong"] and not weak["strong"]  # the overlay keeps only these while Auto is on


def test_filler_words() -> None:
    entries = ab.validate_entries(BANK + [{"id": "ask", "question": "Do you have any questions for us?",
                                           "variants": ["What would you like to know?"], "answer": "Yes, two."}])
    index = ab.AnswerIndex(entries)
    first = lambda text: [option["id"] for option in ab.pick_options(index.search(text))]  # noqa: E731
    assert "ask" not in first("so it is like a ground floor role you know and we kind of build as we go")
    assert first("Do you have any questions for us?")[:1] == ["ask"]


def test_phantom_speech() -> None:
    from stt_service import is_phantom_speech

    for text in ("Thank you.", "Thank you very much.", "Thanks for watching!", " you ", "Mm-hmm.", "Uh."):
        assert is_phantom_speech(text), text
    for text in ("Okay.", "Yes.", "Why?", "Thank you, that was a great answer.", "Do you have any questions?"):
        assert not is_phantom_speech(text), text


def test_comment() -> None:
    import prompt_builder as pb

    assert pb.split_comment("(Comment) That fits what I did.") == ("That fits what I did.", True)
    assert pb.split_comment("(comment)\n\nNice.") == ("Nice.", True)
    assert pb.split_comment("(No question yet. Keep listening.)") == ("(No question yet. Keep listening.)", False)
    for raw in ("(Comment) That fits what I did at 908.", "(No question yet. Keep listening.)", "Yes, I did."):
        final, is_comment = pb.split_comment(raw)
        for size in (1, 2, 3, 5, 50):
            stream, shown = pb.CommentTagStream(), ""
            for start in range(0, len(raw), size):
                shown += stream.feed(raw[start : start + size])
                assert "(Com" not in shown and final.startswith(shown), (raw, size, shown)
            assert shown == final and stream.is_comment == is_comment, (raw, size, shown)
    asked = pb.build_user("answer_as_me", "we are employee owned", [], [], allow_comment=True)
    assert pb.COMMENT_TAG in asked
    assert pb.COMMENT_TAG not in pb.build_user("answer_as_me", "we are employee owned", [], [])  # automatic draft
    assert pb.COMMENT_TAG not in pb.build_user("ask_question", "x", [], [], allow_comment=True)
    assert pb.COMMENT_TAG not in pb.build_user("answer_as_me", "x", [], [], allow_comment=True, continuation=True)


def test_storage() -> None:
    from storage import Storage

    with tempfile.TemporaryDirectory() as folder:
        storage = Storage(Path(folder) / "bank.sqlite3")
        profile = storage.ensure_default_interview_profile()
        entries = ab.validate_entries(BANK)
        storage.replace_answer_bank(profile["id"], entries[:2])
        storage.replace_answer_bank("", [{**entries[1], "answer": "shared text"}, entries[2]])
        merged = storage.answer_bank(profile["id"])
        assert [entry["id"] for entry in merged] == ["about-yourself", "leaving-908", "salary-expectations"]
        assert merged[1]["answer"] == entries[1]["answer"]  # the interview wins over the shared bank
        assert storage.answer_bank_counts(profile["id"]) == {"profile": 2, "general": 2}
        storage.set_answer_bank_auto_variants(profile["id"], {"about-yourself": ["Who are you?"]})
        assert storage.answer_bank(profile["id"])[0]["auto_variants"] == ["Who are you?"]
        copy = storage.duplicate_interview_profile(profile["id"])
        assert len(storage.answer_bank_entries(copy["id"])) == 2
        storage.create_session("s1")
        storage.create_action("a1", "s1", "bank_answer", "q")
        storage.complete_action("a1", "text", bank_ids=["leaving-908"])
        storage.create_action("a2", "s1", "answer_last_n", "q")
        storage.complete_action("a2", "text", bank_ids=["about-yourself", "leaving-908"])
        assert storage.session_bank_ids("s1") == ["leaving-908", "about-yourself"]
        # A draft (written ahead, offered as a button) is not part of the interview until it is opened.
        storage.create_action("a3", "s1", "answer_last_n", "q3")
        storage.complete_action("a3", "draft text", status="draft", bank_ids=["start-date"])
        assert "start-date" not in storage.session_bank_ids("s1")
        assert [action["response"] for action in storage.session_completed_actions("s1")] == ["text", "text"]
        assert storage.accept_action("a3", "s1")["bank_ids"] == "start-date"
        assert storage.accept_action("a3", "s1") is None  # only once
        assert storage.session_bank_ids("s1")[-1] == "start-date"
        assert storage.session_completed_actions("s1")[-1]["response"] == "draft text"
        storage.connection.close()


def test_prompt() -> None:
    import prompt_builder

    entries = ab.validate_entries(BANK)
    profile = {"name": "Test", "resume_text": "Resume."}
    assert "answer_bank" not in prompt_builder.build_system(profile)  # no bank: the prompt is as before
    system = prompt_builder.build_system(profile, entries)
    assert "leaving-908: Why did you leave 908 Engineering?" in system
    assert entries[1]["answer"] not in system  # the answers stay out of the stable prompt
    user = prompt_builder.build_user("answer_last_n", "why did you leave", [], [], bank_candidates=entries[1:2],
                                     bank_used=["start-date"], has_bank=True)
    assert "<bank_candidates>" in user and entries[1]["answer"] in user and "<bank_used>\nstart-date" in user
    assert user.rstrip().endswith("</bank_check>")
    assert "bank_c" not in prompt_builder.build_user("ask_question", "x", [], [], has_bank=True)
    assert "bank_c" not in prompt_builder.build_user("answer_last_n", "x", [], [])


def test_plain_negatives() -> None:
    text = "I wouldn't call myself a specialist. Can’t say more, but I don't mind. We won't, they weren't."
    assert ab.plain_negatives(text) == (
        "I would not call myself a specialist. Cannot say more, but I don't mind. We will not, they were not."
    )
    assert ab.plain_negatives("I want to, and it isn't hard.") == "I want to, and it isn't hard."


def test_merge_helpers() -> None:
    first = "I've led teams for five years.\n\nAt Chroma Garden, I managed 15 direct reports for a year and a half."
    second = "At Chroma Garden, I had 15 direct reports.\n\nThe two environments were quite different."
    assert ab.repeated_sentences([first, second]) == ["At Chroma Garden, I had 15 direct reports."]
    assert ab.repeated_sentences([first]) == [] and ab.repeated_sentences([second, "Yes. Sure."]) == []
    assert ab.needs_merge([first, second], 500)  # says the same thing twice
    assert ab.without_repeated([first, second]) == first + "\n\nThe two environments were quite different."
    assert ab.without_repeated([first, "Budgets matter.\n\nSo does planning."]) == first + "\n\nBudgets matter.\n\nSo does planning."
    assert ab.needs_merge([first, "Something else entirely about budgets."], 10)  # too long together
    assert not ab.needs_merge([first, "Something else entirely about budgets."], 500)
    assert not ab.needs_merge([first], 5)  # one entry is shown as written, whatever its length
    for text in ("", "[", "[[", "[[about", "[[about-yourself]]", "[[a]]\n[[b", " [[a]] \n"):
        assert ab.only_markers(text), text
    for text in ("(No", "Yes. [[a]]", "[[a]]\nAlso", "[x]"):
        assert not ab.only_markers(text), text


def test_repeat_lock_and_merge() -> None:
    """The flow in actions.py with a scripted model: a repeated marker is refused, entries are merged."""
    import prompt_builder
    from actions import ActionService
    from storage import Storage

    bank = ab.validate_entries(BANK + [
        {"id": "team-size", "title": "Team size", "question": "How many direct reports have you had?",
         "answer": "I enjoy solving business problems.\n\nI managed fifteen direct reports at one company for about a year and a half, and later a smaller team of four people."},
    ])

    class ScriptedLLM:
        enabled = secondary_enabled = False
        openai_enabled = True

        def __init__(self, replies: list[str], pick: str = "none", pick_delay: float = 0.0) -> None:
            self.replies, self.calls = list(replies), []
            self.pick, self.pick_delay, self.pick_calls = pick, pick_delay, []

        async def complete_openai_chat(self, messages, on_delta, model=None, temperature=0.0, max_tokens=0) -> str:
            if messages[0]["content"].startswith(prompt_builder.PICK_SYSTEM):
                # The entry picker: a request of its own, next to the answer request.
                self.pick_calls.append(messages)
                await asyncio.sleep(self.pick_delay)
                return self.pick
            await asyncio.sleep(0.01)
            self.calls.append(messages)
            reply = self.replies.pop(0)
            for index in range(0, len(reply), 7):
                await on_delta(reply[index:index + 7])
            return reply

    async def run() -> None:
        with tempfile.TemporaryDirectory() as folder:
            storage = Storage(Path(folder) / "lock.sqlite3")
            profile = storage.ensure_default_interview_profile()
            storage.replace_answer_bank(profile["id"], bank)
            storage.create_session("s1")
            events: list[dict] = []

            async def emit(event: dict) -> None:
                events.append(event)

            async def ask(llm: ScriptedLLM, text: str) -> tuple[dict, str]:
                events.clear()
                service = ActionService(storage, llm, emit)
                storage.save_utterance(f"u{len(storage.session_utterances('s1'))}", "s1", "other", "final", text)
                await service.request("s1", {"action_id": str(uuid.uuid4()), "action_type": "answer_last_n", "text": text})
                await next(iter(service.running.values()))
                done = [event for event in events if event["type"] == "action.completed"][-1]
                # The next question comes a minute later, after I have said this answer.
                storage.connection.execute("UPDATE actions SET created_at = created_at - 60")
                storage.connection.execute("UPDATE utterances SET created_at = created_at - 60")
                return done, "".join(event["delta"] for event in events if event["type"] == "action.delta")

            # 1. A single entry: shown as written, in one piece.
            llm = ScriptedLLM(["[[leaving-908]]"])
            done, screen = await ask(llm, "Why did you leave 908 Engineering?")
            assert done["response"] == screen == BANK[1]["answer"] and done["bank_ids"] == ["leaving-908"]

            # 2. The same entry for a later, different question: refused, and never put on screen.
            written = "We chose to build our own system, because the company had needs no product covered."
            llm = ScriptedLLM(["[[leaving-908]]", written])
            done, screen = await ask(llm, "Tell me about a decision you made with the product team.")
            assert done["response"] == screen == written and done["bank_ids"] == []
            assert len(llm.calls) == 2 and "<repeat_check>" in llm.calls[1][1]["content"]
            assert "leaving-908 (already given" in llm.calls[0][1]["content"]
            assert "[[leaving-908]]" not in llm.calls[0][1]["content"].split("<bank_candidates>")[1].split("</bank_candidates>")[0]

            # 3. Two entries that say the same thing twice: the repeated sentence is dropped, no second call.
            import actions
            once = bank[0]["answer"] + "\n\n" + bank[4]["answer"].split("\n\n")[1]
            llm = ScriptedLLM(["[[about-yourself]]\n[[team-size]]"])
            done, screen = await ask(llm, "Tell me about yourself, and how many direct reports have you had?")
            assert done["response"] == screen == once and done["bank_ids"] == ["about-yourself", "team-size"]
            assert len(llm.calls) == 1
            storage.connection.execute("DELETE FROM actions WHERE bank_ids LIKE '%team-size%'")

            # Still too long for this interview: the model shortens it. A reply that is not made of
            # my own words, or is longer than the entries, is refused.
            actions.MERGE_MAX_WORDS_DEFAULT = 30
            llm = ScriptedLLM(["[[about-yourself]]\n[[team-size]]", (once + " ") * 3])
            done, screen = await ask(llm, "Tell me about yourself, and how many direct reports have you had?")
            assert done["response"] == once and screen.endswith(once)
            assert [event["type"] for event in events].count("action.reset") == 1
            storage.connection.execute("DELETE FROM actions WHERE bank_ids LIKE '%team-size%'")

            merged = ("I have fifteen years in software. I managed fifteen direct reports at one company "
                      "for about a year and a half, and later a smaller team of four people.")
            llm = ScriptedLLM(["[[about-yourself]]\n[[team-size]]", merged])
            done, screen = await ask(llm, "Tell me about yourself, and how many direct reports have you had?")
            assert done["response"] == screen == merged and done["bank_ids"] == ["about-yourself", "team-size"]
            assert llm.calls[1][0]["content"] == prompt_builder.MERGE_SYSTEM
            assert storage.session_bank_ids("s1") == ["leaving-908", "about-yourself", "team-size"]
            actions.MERGE_MAX_WORDS_DEFAULT = 170

            # The model writes an answer of its own for a question that has an entry: the picker's
            # entry takes its place, and the written text never reaches the screen.
            own_words = "I would be free to start quite soon, after a short notice period of two weeks or so."
            llm = ScriptedLLM([own_words], pick="salary-expectations")
            done, screen = await ask(llm, "What salary do you have in mind for this role?")
            assert done["response"] == screen == BANK[2]["answer"] and done["bank_ids"] == ["salary-expectations"]
            assert "<said>\nWhat salary do you have in mind" in llm.pick_calls[0][1]["content"]
            assert "about-yourself: Tell me a little bit about yourself. / Please introduce yourself briefly." in llm.pick_calls[0][0]["content"]
            assert "<closed>\nleaving-908 about-yourself team-size\n</closed>" in llm.pick_calls[0][1]["content"]
            # An entry that was already given is never picked, and neither is an unknown id.
            llm = ScriptedLLM([own_words], pick="leaving-908\nno-such-entry")
            done, screen = await ask(llm, "Why did you leave, and when could you join?")
            assert done["response"] == screen == own_words and done["bank_ids"] == []
            # "No question yet" is the answer model's call: the picker is not asked.
            llm = ScriptedLLM(["(No question yet. Keep listening.)"], pick="start-date")
            done, screen = await ask(llm, "We care a lot about start dates here.")
            assert done["response"].startswith("(No question") and done["bank_ids"] == []
            # A picker that is too slow does not hold the answer back for long.
            import actions as actions_module
            actions_module.PICK_WAIT_SECONDS = 0.05
            llm = ScriptedLLM([own_words], pick="start-date", pick_delay=1.0)
            done, screen = await ask(llm, "When would you be able to join us?")
            assert done["response"] == screen == own_words and done["bank_ids"] == []
            actions_module.PICK_WAIT_SECONDS = 1.2

            # 4. An entry opened while the interviewer is still talking stays open for the rest of that speech.
            service = ActionService(storage, ScriptedLLM([]), emit)
            await service.show_bank_answer("s1", {"action_id": "by-hand", "entry_id": "start-date", "text": "when could you"})
            llm = ScriptedLLM(["[[start-date]]"])
            done, screen = await ask(llm, "And when could you start with us, if we go ahead?")
            assert done["bank_ids"] == ["start-date"] and len(llm.calls) == 1

            # 5. Asking again for the same question: the entry given for it is not locked.
            llm = ScriptedLLM(["[[about-yourself]]"])
            events.clear()
            service = ActionService(storage, llm, emit)
            await service.request("s1", {"action_id": "again", "action_type": "answer_last_n",
                                         "text": "Tell me about yourself, and how many direct reports have you had?"})
            await next(iter(service.running.values()))
            done = [event for event in events if event["type"] == "action.completed"][-1]
            assert done["bank_ids"] == ["about-yourself"] and len(llm.calls) == 1
            storage.connection.close()

    asyncio.run(run())


def test_server_flow() -> None:
    """Import a bank, feed transcript events as speech recognition would, open an option."""
    import server
    from actions import ActionService

    sent: list[dict] = []

    class Client:
        async def send(self, payload: str) -> None:
            sent.append(json.loads(payload))

    def events(kind: str) -> list[dict]:
        return [event for event in sent if event["type"] == kind]

    async def settle() -> None:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if not server.bank_suggester.running and not server.background_tasks:
                return

    async def run() -> None:
        server.clients.add(Client())
        server.action_service = ActionService(server.storage, server.llm_service, server.emit)

        await server.handle_json({"type": "bank.import", "scope": "profile", "entries": [{"question": "only a question"}]})
        assert events("bank.current")[-1]["error"] and events("bank.current")[-1]["counts"]["profile"] == 0
        await server.handle_json({"type": "bank.import", "scope": "profile", "entries": BANK})
        current = events("bank.current")[-1]
        assert current["counts"] == {"profile": 4, "general": 0} and not current["error"], current
        semantic = current["semantic"]

        def say(text: str, final: bool, utterance: str = "u1") -> dict:
            return {"type": "transcript.final" if final else "transcript.partial", "utterance_id": utterance,
                    "source": "other", "text": text, "created_at": 100.0 + len(sent)}

        await server.emit_transcript(say("Okay so", False))
        await settle()
        assert not events("bank.suggestions")  # nothing fits: nothing is sent
        await server.emit_transcript(say("Okay so tell me a little bit about yourself", False))
        await settle()
        offered = events("bank.suggestions")[-1]
        assert [option["id"] for option in offered["options"]][:1] == ["about-yourself"] and not offered["final"]
        count = len(events("bank.suggestions"))
        await server.emit_transcript(say("Okay so tell me a little bit about yourself", False))
        await settle()
        assert len(events("bank.suggestions")) == count  # same options: not sent again
        await server.emit_transcript(say("Okay, so tell me a little bit about yourself.", True))
        await settle()
        assert events("bank.suggestions")[-1]["final"]

        # The recognizer cut one question in two utterances.
        await server.emit_transcript(say("And why did you leave", True, "u2"))
        await server.emit_transcript(say("908 Engineering?", True, "u3"))
        await settle()
        assert "leaving-908" in [option["id"] for option in events("bank.suggestions")[-1]["options"]]

        await server.handle_json({"type": "bank.show", "action_id": "act-1", "entry_id": "leaving-908",
                                  "text": "why did you leave 908 Engineering", "answered_up_to": 123.0})
        requested, completed = events("action.requested")[-1], events("action.completed")[-1]
        assert requested["action_type"] == "bank_answer" and requested["answered_up_to"] == 123.0
        assert completed["response"] == BANK[1]["answer"] and completed["bank_ids"] == ["leaving-908"]
        log = server.storage.session_completed_actions(server.session_id)
        assert log[-1]["response"] == BANK[1]["answer"]  # part of the interview record, like any answer

        await server.emit_transcript(say("Sorry, why did you leave 908 Engineering again?", True, "u4"))
        await settle()
        again = [option for option in events("bank.suggestions")[-1]["options"] if option["id"] == "leaving-908"]
        assert again and again[0]["used"]  # already said in this interview

        await server.handle_json({"type": "bank.show", "action_id": "act-2", "entry_id": "gone"})
        assert events("action.error")[-1]["action_id"] == "act-2"
        await server.handle_json({"type": "bank.clear", "scope": "profile"})
        assert events("bank.current")[-1]["counts"]["profile"] == 0
        if not semantic:
            print("  (local embedding model not available: word overlap only)")

    asyncio.run(run())
    server.storage.connection.close()


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_") and callable(test):
            test()
            print("ok", name)
    print("all answer bank checks passed")
