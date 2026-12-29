from __future__ import annotations

import asyncio
import base64
import datetime
import json
import logging
import re
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from answer_bank import (
    AnswerIndex,
    MARKER,
    MarkerStream,
    expand_markers,
    needs_merge,
    without_repeated,
    only_markers,
    pick_options,
    plain_negatives,
    shared_words,
)
import my_questions as mq
from config import settings
from llm_service import LLMRequestError, LLMService
from prompt_builder import (
    MERGE_MAX_WORDS,
    MERGE_MAX_WORDS_DEFAULT,
    CommentTagStream,
    build_merge_messages,
    build_pick_messages,
    build_system,
    build_user,
    prepared_answers_text,
    split_comment,
)
from storage import Storage


Emit = Callable[[dict[str, Any]], Awaitable[None]]

# Own logger with its own level: RealtimeSTT forces the root logger to WARNING.
logger = logging.getLogger("interview_copilot.actions")
logger.setLevel(logging.INFO)


ACTION_LABELS = {
    "answer_as_me": "Interview answer",
    "answer_last_n": "Answer recent question",
    "clarify": "Clarify",
    "ask_question": "Question to ask",
    "push_back": "Handle concern",
    "give_example": "Example answer",
    "recover_answer": "Recover answer",
    "summarize_context": "Interview notes",
    "next_step": "Follow-up",
    "improve_answer": "Improve",
    "objection_response": "Concern response",
    "screenshot_code_help": "Screenshot code help",
    "bank_answer": "Prepared answer",
    "my_question": "My question",
}

# The whole interview is sent with every request. A one hour interview is about 50,000 characters
# (interviewer speech plus suggested answers), so this cap is only a safety net for longer sessions.
INTERVIEW_LOG_MAX_CHARS = 80000
INTERVIEW_LOG_DROP_STEP_CHARS = 20000
OMITTED_LINE = "(The earliest part of the interview is not shown.)"
LATER_ANSWERS_LIMIT = 3
SUMMARY_ROUND_NAMES = {
    "hr_screening": "HR screening",
    "hiring_manager": "hiring manager or team",
    "technical": "technical interview",
    "executive": "director or executive",
}
ANSWERED_START_MIN_CHARS = 15  # letters; shorter pieces are not treated as a question of their own
ANSWER_LABEL = "Me (suggested answer)"
QUESTION_ACTIONS = {"ask_question", "clarify", "my_question"}
QUESTION_ACTIONS_LABEL = "Me (suggested question to ask)"
# Private notes and screenshot help are not something I said in the interview.
NOT_SPOKEN_ACTIONS = {"summarize_context", "screenshot_code_help"}
QUICK_RESPONSE_MAX_TOKENS = 380
DEFAULT_RESPONSE_MAX_TOKENS = 450
NO_QUESTION_MARKER = "(No question yet."
BANK_CANDIDATES = 5  # full texts of the nearest entries sent with each answer request
# The model sometimes retells a prepared answer in its own words, mostly late in a long interview
# and when the entry is longer than the length rules. That text is replaced by the entry when the
# local search is sure of the entry for this question and most of the text is made of its words.
RETOLD_MIN_SEARCH_SCORE = 0.8
RETOLD_MIN_SHARED_WORDS = 0.6
RETOLD_MIN_WORDS = 30
# A merged answer is kept only when it is made of the words of the entries and is not longer than them.
MERGE_MIN_SHARED_WORDS = 0.85
MERGE_MIN_WORDS = 25
# To tell where a speech started from the time it ended (the same estimate as in overlay.js).
# How long a written answer is kept off the screen for the entry picker (it usually answers before
# the first word of the answer arrives). After that the written answer is shown and stays.
PICK_WAIT_SECONDS = 1.2
PICK_MAX_ENTRIES = 3
PICK_ACTIONS = {"answer_as_me", "answer_last_n"}
SPEECH_WORDS_PER_SECOND = 2.5
SPEECH_START_MARGIN_SECONDS = 2.0
BANK_VARIANTS_BATCH = 30
BANK_VARIANTS_PER_ENTRY = 5
WARM_INTERVAL_SECONDS = 240


class ActionStopped(Exception):
    """Raised inside a delta callback so the LLM worker thread stops reading its stream."""


class ActionService:
    def __init__(
        self,
        storage: Storage,
        llm: LLMService,
        emit: Emit,
    ) -> None:
        self.storage = storage
        self.llm = llm
        self.emit = emit
        self.running: dict[str, asyncio.Task[Any]] = {}
        self._stopped: set[str] = set()
        self._last_warm: dict[str, float] = {}
        self._background: set[asyncio.Task[Any]] = set()
        self._bank_index: tuple[tuple[Any, ...], AnswerIndex] | None = None
        self.now: Callable[[], float] = time.time  # replay_session.py sets the recorded time here
        # My questions for the interviewer, one plan per session (my_questions.py).
        self.question_plans: dict[str, mq.QuestionPlan] = {}
        self._question_drafts: dict[str, dict[str, Any]] = {}  # written ahead, not opened yet

    async def request(self, session_id: str, payload: dict[str, Any]) -> None:
        action_type = payload.get("action_type", "answer_as_me")
        action_id = payload.get("action_id") or str(uuid.uuid4())

        task = asyncio.create_task(self._run_action(session_id, action_id, action_type, payload))
        self.running[action_id] = task

        def finished(_: asyncio.Task[Any]) -> None:
            self.running.pop(action_id, None)
            self._stopped.discard(action_id)

        task.add_done_callback(finished)

    # ---- Answer bank

    def bank_index(self) -> AnswerIndex:
        """Search index over the answer bank of the active interview. Rebuilt when the bank changes.
        The first call after a change embeds every question (well under a second for 150 entries)."""
        profile = self.storage.get_active_interview_profile()
        entries = self.storage.answer_bank(profile["id"]) if profile else []
        key = tuple(
            (entry["id"], entry["question"], tuple(entry["variants"]), tuple(entry["auto_variants"]), entry["answer"])
            for entry in entries
        )
        if self._bank_index is None or self._bank_index[0] != key:
            # What I read on screen has the risky negative contractions written in full.
            # The stored entries stay as I wrote them.
            shown = [{**entry, "answer": plain_negatives(entry["answer"])} for entry in entries]
            self._bank_index = (key, AnswerIndex(shown))
        return self._bank_index[1]

    def bank_options(self, session_id: str, text: str) -> list[dict[str, Any]]:
        """Entries to offer for a stretch of interviewer speech. Local, no model call."""
        index = self.bank_index()
        if not len(index):
            return []
        used = set(self.storage.session_bank_ids(session_id))
        options = []
        for option in pick_options(index.search(text)):
            entry = index.by_id[option["id"]]
            options.append(
                {
                    "id": entry["id"],
                    "title": entry["title"],
                    "category": entry["category"],
                    "part": option["part"],
                    "score": option["score"],
                    "via": option["via"],
                    "used": entry["id"] in used,
                }
            )
        return options

    def _retold_entry(self, session_id: str, question: str, response: str) -> dict[str, Any] | None:
        """The entry that `response` retells, when the model wrote sentences in place of its marker."""
        if len(response.split()) < RETOLD_MIN_WORDS or response.startswith(NO_QUESTION_MARKER):
            return None
        index = self.bank_index()
        best = pick_options(index.search(question), 1)
        if not best or best[0]["score"] < RETOLD_MIN_SEARCH_SCORE:
            return None
        entry = index.by_id[best[0]["id"]]
        if entry["id"] in self.storage.session_bank_ids(session_id):
            return None  # already given: a new wording is what the rules ask for
        return entry if shared_words(response, entry["answer"]) >= RETOLD_MIN_SHARED_WORDS else None

    async def show_bank_answer(self, session_id: str, payload: dict[str, Any]) -> None:
        """Show one entry as it was written. It is recorded like any other answer of the interview."""
        index = self.bank_index()
        entry = index.by_id.get(str(payload.get("entry_id") or ""))
        action_id = payload.get("action_id") or str(uuid.uuid4())
        if not entry:
            await self.emit({"type": "action.error", "action_id": action_id, "message": "That prepared answer is no longer in the bank."})
            return
        source_text = str(payload.get("text") or "").strip() or entry["question"]
        self.storage.create_action(action_id, session_id, "bank_answer", source_text)
        await self.emit(
            {
                "type": "action.requested",
                "action_id": action_id,
                "action_type": "bank_answer",
                "source_text": source_text,
                "source_label": "answer bank",
                "context_debug": {"system": "(answer bank: no model call)", "user": entry["question"]},
                "context_inspector": {
                    "source_label": "answer bank",
                    "profile_name": "",
                    "question_detection": {
                        "target": entry["question"],
                        "confidence": "manual",
                        "method": "answer_bank",
                        "reason": "Prepared answer opened from the answer bank.",
                    },
                    "blocks": {},
                    "prompt_chars": {"system": 0, "user": 0, "total": 0},
                    "context_priority": ["Stored answer, shown as written"],
                },
                "label": f"{ACTION_LABELS['bank_answer']}: {entry['title']}",
                "response_mode": "normal",
                "auto": False,
                "answered_up_to": payload.get("answered_up_to"),
                "bank_title": entry["title"],
            }
        )
        # A list of my questions is asked one at a time: the screen gets the first one.
        response = await self._open_questions(session_id, entry) or entry["answer"]
        self.storage.complete_action(action_id, response, bank_ids=[entry["id"]])
        await self.emit(
            {"type": "action.completed", "action_id": action_id, "response": response, "bank_ids": [entry["id"]]}
        )

    # ---- My questions for the interviewer (my_questions.py)

    async def emit_question_plan(self, session_id: str) -> None:
        plan = self.question_plans.get(session_id)
        await self.emit(plan.snapshot() if plan else {"type": "myq.state", "active": False, "current": "", "items": []})

    async def _open_questions(self, session_id: str, entry: dict[str, Any]) -> str:
        """Start the plan when `entry` is a list of my questions. Returns what to show now
        ("" when the entry is an ordinary answer)."""
        intro, questions = mq.split_questions(entry["answer"])
        if not questions:
            return ""
        plan = self.question_plans.get(session_id)
        if plan and plan.active:
            plan.add(questions)  # a second list joins the first
            current = plan.item(plan.current)
            text = current["text"] if current else ""
        else:
            plan = self.question_plans[session_id] = mq.QuestionPlan(intro, questions, self.now())
            text = plan.first_text()
        await self.emit_question_plan(session_id)
        return text

    def _said_since(self, session_id: str, since: float, source_text: str) -> str:
        rows = [row for row in self.storage.session_utterances(session_id) if row["created_at"] > since]
        said = " ".join(re.sub(r"\s+", " ", str(row["text"])).strip() for row in rows).strip()
        source_text = re.sub(r"\s+", " ", source_text).strip()
        if source_text and source_text[-40:] not in said:
            said = f"{said} {source_text}".strip()  # speech that is still being said
        return said

    async def _questions_turn(
        self, session_id: str, action_id: str, action_type: str, source_text: str, payload: dict[str, Any], draft: bool
    ) -> bool:
        """While I am asking my questions, an answer request means: the interviewer answered, what
        do I say next. False when this request is not that (no plan, or the interviewer asked me
        something): the caller then writes an ordinary answer."""
        plan = self.question_plans.get(session_id)
        if (
            not plan
            or not plan.active
            or action_type not in PICK_ACTIONS
            or payload.get("continuation")
            or not self.llm.openai_enabled
        ):
            return False
        said = self._said_since(session_id, plan.since, source_text)

        async def nothing(_: str) -> None:
            return None

        try:
            reply = await self.llm.complete_openai_chat(
                mq.build_messages(plan, said), nothing, model=settings.openai_text_model, max_tokens=200
            )
        except Exception as exc:  # noqa: BLE001 - the ordinary answer path still works
            logger.warning("my questions: the request failed (%s)", exc)
            return False
        result = mq.parse_reply(reply, plan)
        if result is None:
            return False
        if result["asks_me"]:
            # My answer to their question goes on screen; what they said is not looked at again.
            if draft:
                self._question_drafts[action_id] = result
            else:
                plan.note(result, self.now())
                await self.emit_question_plan(session_id)
            return False
        if mq.echoes(result["reaction"], said):
            logger.info("my questions: reaction was a recap, replaced (%s)", result["reaction"])
            result["reaction"] = mq.plain_reaction(plan)
        self._ensure_live(action_id)
        if not (result["reaction"] or result["answered"] or result["closing"] or plan.waiting_to_show()):
            # Nothing to react to yet (the invitation to ask, a filler): the question on screen stays.
            response = "(No question yet. Keep listening.)"
        elif draft:
            response = plan.preview(result)
            self._question_drafts[action_id] = result
        else:
            response = plan.apply(result, self.now())
            await self.emit_question_plan(session_id)
        logger.info("my questions: answered=%s closing=%s", result["answered"], result["closing"])
        await self.emit({"type": "action.delta", "action_id": action_id, "delta": response})
        self.storage.complete_action(action_id, response, status="draft" if draft else "completed")
        await self.emit(
            {
                "type": "action.completed",
                "action_id": action_id,
                "response": response,
                "bank_ids": [],
                "bank_titles": [],
                "draft": draft,
                "kind": "my_question",
            }
        )
        return True

    async def _show_question(self, session_id: str, item: dict[str, str], action_id: str = "") -> None:
        """Put one of my questions on screen as the thing to say now. Recorded like any answer."""
        action_id = action_id or str(uuid.uuid4())
        self.storage.create_action(action_id, session_id, "my_question", "My questions")
        await self.emit(
            {
                "type": "action.requested",
                "action_id": action_id,
                "action_type": "my_question",
                "source_text": "My questions",
                "source_label": "my questions",
                "context_debug": {"system": "(my questions: no model call)", "user": item["text"]},
                "context_inspector": {
                    "source_label": "my questions",
                    "profile_name": "",
                    "question_detection": {"target": item["text"], "confidence": "manual", "method": "my_questions", "reason": "A question I chose to ask now."},
                    "blocks": {},
                    "prompt_chars": {"system": 0, "user": 0, "total": 0},
                    "context_priority": ["My own question, shown as written"],
                },
                "label": ACTION_LABELS["my_question"],
                "response_mode": "normal",
                "auto": False,
            }
        )
        self.storage.complete_action(action_id, item["text"])
        await self.emit(
            {"type": "action.completed", "action_id": action_id, "response": item["text"], "bank_ids": [], "kind": "my_question"}
        )

    async def question_command(self, session_id: str, message: dict[str, Any]) -> None:
        """Changes I make to the plan by hand: myq.skip, myq.restore, myq.done, myq.move, myq.pick, myq.close."""
        plan = self.question_plans.get(session_id)
        if not plan:
            return
        kind = str(message.get("type") or "")
        item_id = str(message.get("id") or "")
        before = plan.current
        shown: dict[str, str] | None = None
        if kind == "myq.close":
            plan.active = False
        elif kind == "myq.pick":
            shown = plan.pick(item_id)
            plan.since = self.now()  # what was said before is not an answer to this one
        elif kind == "myq.move":
            plan.move(item_id, int(message.get("steps") or 0))
        elif kind in ("myq.skip", "myq.restore", "myq.done"):
            plan.set_status(item_id, {"myq.skip": mq.SKIPPED, "myq.restore": mq.OPEN, "myq.done": mq.ANSWERED}[kind])
        if plan.active and not shown and plan.current != before:
            shown = plan.item(plan.current)  # the one on screen was taken out or moved: show the next
        if shown:
            plan.shown = shown["id"]
        await self.emit_question_plan(session_id)
        if shown:
            await self._show_question(session_id, shown, str(message.get("action_id") or ""))

    async def accept_draft(self, session_id: str, payload: dict[str, Any]) -> None:
        """I opened a draft: it becomes an answer of the interview, for every window."""
        action_id = str(payload.get("action_id") or "")
        row = self.storage.accept_action(action_id, session_id)
        if not row:
            return
        plan = self.question_plans.get(session_id)
        result = self._question_drafts.pop(action_id, None)
        if result and plan and plan.active:
            (plan.note if result["asks_me"] else plan.apply)(result, self.now())
            await self.emit_question_plan(session_id)
        else:
            by_id = self.bank_index().by_id
            for entry_id in row["bank_ids"].split():
                if entry_id in by_id:
                    await self._open_questions(session_id, by_id[entry_id])
        await self.emit(
            {
                "type": "action.accepted",
                "action_id": action_id,
                "answered_up_to": payload.get("answered_up_to"),
                "bank_ids": row["bank_ids"].split(),
            }
        )

    async def generate_bank_variants(self, entries: list[dict[str, Any]]) -> dict[str, list[str]]:
        """Other ways an interviewer could ask each question, for the local search only.
        One model call per batch of entries, all at once. Returns {entry id: [wordings]}."""
        async def one_batch(batch: list[dict[str, Any]]) -> dict[str, list[str]]:
            listing = "\n".join(f"{entry['id']}: {entry['question']}" for entry in batch)
            messages = [
                {
                    "role": "system",
                    "content": (
                        "You help prepare a search index of job interview questions. For each question, you write "
                        "other ways a real interviewer could ask the same thing out loud."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"<questions>\n{listing}\n</questions>\n\n"
                        f"For each line (an id, then a question), write {BANK_VARIANTS_PER_ENTRY} other wordings of the same "
                        "question. They must ask for the same answer, not for a related topic. Make them different "
                        "from each other and from the original: one short and casual, one indirect or as a scenario "
                        "(\"Let's say...\", \"Tell me about a time...\"), one that uses other words for the key terms, "
                        "and the rest as an interviewer would naturally say it. Spoken English, no lists, at most 22 "
                        "words each. Keep names of companies and products as they are.\n"
                        "Return ONLY a JSON object: each key is an id, each value is the array of wordings."
                    ),
                },
            ]
            raw = await self.llm.complete_chat(
                messages, model=settings.openai_analysis_model, temperature=0.4, max_tokens=6000, prefer_openai=True
            )
            start_at, end_at = raw.find("{"), raw.rfind("}")
            try:
                data = json.loads(raw[start_at : end_at + 1]) if start_at >= 0 and end_at > start_at else {}
            except json.JSONDecodeError:
                data = {}
            known = {entry["id"] for entry in batch}
            return {
                entry_id: [str(value).strip() for value in values if str(value).strip()][: BANK_VARIANTS_PER_ENTRY + 2]
                for entry_id, values in (data.items() if isinstance(data, dict) else [])
                if entry_id in known and isinstance(values, list)
            }

        batches = [entries[start : start + BANK_VARIANTS_BATCH] for start in range(0, len(entries), BANK_VARIANTS_BATCH)]
        result: dict[str, list[str]] = {}
        for part in await asyncio.gather(*(one_batch(batch) for batch in batches)):
            result.update(part)
        return result

    @staticmethod
    def _warm_key(model: str, system_text: str) -> str:
        return f"{model}:{hash(system_text)}"

    def warm_in_background(self) -> None:
        task = asyncio.create_task(self.warm_cache())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def warm_cache(self) -> None:
        """Keep the provider's prompt cache warm for the active profile (system prompt only)."""
        if not self.llm.openai_enabled:
            return
        profile = self.storage.get_active_interview_profile()
        if not profile:
            return
        model = settings.openai_text_model
        system_text = build_system(profile, self.storage.answer_bank(profile["id"]))
        key = self._warm_key(model, system_text)
        if time.time() - self._last_warm.get(key, 0) < WARM_INTERVAL_SECONDS:
            return
        self._last_warm[key] = time.time()
        try:
            bank_entries = self.storage.answer_bank(profile["id"])
            warm = [self.llm.warm_openai(
                [{"role": "system", "content": system_text}, {"role": "user", "content": "Reply with one word: ok"}],
                model,
            )]
            if bank_entries:
                warm.append(self.llm.warm_openai(build_pick_messages(bank_entries, "Hello.", []), model))
            await asyncio.gather(*warm)
        except Exception as exc:
            self._last_warm.pop(key, None)
            logging.warning("Cache warm-up failed: %s", exc)

    async def _pick_entries(self, said: str, closed: list[str]) -> list[str]:
        """Ids of the entries that answer `said`, chosen by a small request of its own. [] when
        there is none, and when the request fails: the answer request then stands alone."""
        index = self.bank_index()

        async def nothing(_: str) -> None:
            return None

        try:
            reply = await self.llm.complete_openai_chat(
                build_pick_messages(index.entries, said, closed),
                nothing,
                model=settings.openai_text_model,
                max_tokens=60,
            )
        except Exception as exc:  # noqa: BLE001 - never fatal: the answer request is still running
            logger.warning("answer bank: the entry picker failed (%s)", exc)
            return []
        picked: list[str] = []
        for word in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.-]*", reply):
            if word in index.by_id and word not in closed and word not in picked:
                picked.append(word)
        return picked[:PICK_MAX_ENTRIES]

    def _ensure_live(self, action_id: str) -> None:
        """Cancelling the task does not stop the worker thread, so the next delta stops it here."""
        if action_id in self._stopped or action_id not in self.running:
            raise ActionStopped(action_id)

    async def cancel(self, action_id: str) -> None:
        task = self.running.get(action_id)
        if task:
            self._stopped.add(action_id)
            task.cancel()
            await self.emit({"type": "action.cancelled", "action_id": action_id, "message": "Action cancelled."})

    async def _run_action(
        self,
        session_id: str,
        action_id: str,
        action_type: str,
        payload: dict[str, Any],
    ) -> None:
        try:
            if action_type == "screenshot_code_help":
                await self._run_screenshot_action(session_id, action_id)
                return

            # A draft is written ahead, to be offered as a button. It is stored apart ("draft") and
            # counts as an answer of the interview only when I open it (accept_draft).
            draft = bool(payload.get("draft"))
            source_text = self._resolve_source_text(session_id, payload)
            source_label = self._resolve_source_label(action_type, payload, source_text)
            response_mode = self._resolve_response_mode(payload)
            messages, context_debug, context_inspector = self._build_messages(
                session_id,
                action_type,
                source_text,
                source_label,
                payload,
                response_mode,
            )
            self.storage.create_action(action_id, session_id, action_type, source_text)
            await self.emit(
                {
                    "type": "action.requested",
                    "action_id": action_id,
                    "action_type": action_type,
                    "source_text": source_text,
                    "source_label": source_label,
                    "context_debug": context_debug,
                    "context_inspector": context_inspector,
                    "label": ACTION_LABELS.get(action_type, action_type),
                    "response_mode": response_mode,
                    "auto": bool(payload.get("auto")),
                    "draft": draft,
                    "answered_up_to": None if draft else payload.get("answered_up_to"),
                }
            )

            if await self._questions_turn(session_id, action_id, action_type, source_text, payload, draft):
                return

            first_delta_seen = False
            # With an answer bank, the model may write [[entry-id]] in place of an answer:
            # the marker is replaced by the stored text before anything reaches the screen.
            bank = self.bank_index().by_id if context_inspector.get("answer_bank", {}).get("entries") else {}
            # Entries already given for an earlier question. Their marker is not accepted again
            # (see below), and their text is kept off the screen while the reply is streamed.
            locked = set(context_inspector.get("answer_bank", {}).get("locked", [])) if bank else set()
            markers = MarkerStream({key: ({**entry, "answer": ""} if key in locked else entry) for key, entry in bank.items()})
            tag = CommentTagStream()
            # A reply that is nothing but markers is held back until it is complete (a few tokens):
            # only then is it known whether the entries are shown as written, merged or refused.
            holding = bool(bank)
            held = ""
            shown_chars = 0
            # The entry picker runs next to the answer request. It is asked only when the answer
            # model starts to write an answer of its own: an entry that fits wins over that text.
            pick_task: asyncio.Task[list[str]] | None = None
            if (
                bank
                and self.llm.openai_enabled
                and action_type in PICK_ACTIONS
                and not payload.get("continuation")
            ):
                pick_task = asyncio.create_task(
                    self._pick_entries(
                        context_inspector["question_detection"]["target"],
                        list(context_inspector["answer_bank"]["used"]),
                    )
                )
            picked: list[str] = []  # entries that replace the written answer
            picked_shown = False

            def entries_text(entry_ids: list[str]) -> str:
                return "\n\n".join(bank[entry_id]["answer"] for entry_id in entry_ids)

            def merge_limit() -> int:
                profile = self.storage.get_active_interview_profile() or {}
                return MERGE_MAX_WORDS.get(str(profile.get("interview_type") or ""), MERGE_MAX_WORDS_DEFAULT)

            async def ask_picker() -> bool:
                """Called once, when the answer model starts to write. True: entries take its place."""
                nonlocal picked, picked_shown
                if pick_task is None or picked:
                    return bool(picked)
                try:
                    found = await asyncio.wait_for(asyncio.shield(pick_task), PICK_WAIT_SECONDS)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    return False
                if not found:
                    return False
                picked = found
                logger.info("answer bank: the picker chose %s in place of a written answer", ", ".join(picked))
                answers = [bank[entry_id]["answer"] for entry_id in picked]
                if not needs_merge(answers, merge_limit()):
                    picked_shown = True  # shown now; a merge waits for the end of the answer request
                    await show(entries_text(picked))
                return True

            async def show(text: str) -> None:
                nonlocal shown_chars
                was_decided = tag.decided
                text = tag.feed(text) if text else ""
                if tag.is_comment and not was_decided:
                    await self.emit({"type": "action.kind", "action_id": action_id, "kind": "comment"})
                if text:
                    shown_chars += len(text)
                    await self.emit({"type": "action.delta", "action_id": action_id, "delta": text})

            async def on_delta(delta: str) -> None:
                nonlocal first_delta_seen, holding, held
                self._ensure_live(action_id)
                first_delta_seen = True
                if not bank:
                    await show(delta)
                    return
                if picked:
                    return  # entries took the place of this text
                text = markers.feed(delta)
                if holding:
                    held += text
                    if only_markers(markers.raw):
                        return
                    # The model writes. A reply in brackets ("no question yet", a comment) and a
                    # reply that has a marker in it are the model's call; a written answer is not.
                    written = not markers.raw.lstrip().startswith("(") and not MARKER.search(markers.raw)
                    if written and await ask_picker():
                        return
                    holding = False
                    text, held = held, ""
                await show(text)

            def on_retry() -> None:
                nonlocal tag, holding, held, shown_chars
                markers.raw = markers.shown = ""
                tag = CommentTagStream()
                holding = bool(bank)
                held = ""
                shown_chars = 0

            async def clear_screen() -> None:
                if shown_chars:
                    await self.emit({"type": "action.reset", "action_id": action_id})
                on_retry()

            model = settings.openai_improve_model if action_type == "improve_answer" else settings.openai_text_model
            notice_task = asyncio.create_task(
                self._emit_wait_notice(action_id, lambda: first_delta_seen)
            )
            try:
                result = await self._stream_with_fallback(
                    action_id,
                    messages,
                    on_delta,
                    action_type=action_type,
                    primary_model=model,
                    response_mode=response_mode,
                    on_retry=on_retry,
                    bank=bank,
                )
            finally:
                notice_task.cancel()
                if pick_task is not None:
                    pick_task.cancel()
            response, bank_ids = result["text"], result["bank_ids"]
            if picked:
                response, bank_ids = entries_text(picked), list(picked)
                holding = not picked_shown  # not on screen yet: merged or shown below

            # Repetition lock: the model pointed at an entry I already gave for an earlier question.
            # Ask once more for an answer written for this question; that entry cannot be used again.
            repeated = [entry_id for entry_id in bank_ids if entry_id in locked]
            if repeated:
                logger.info("answer bank: refused %s (already given); asking again", ", ".join(repeated))
                await clear_screen()
                open_bank = {key: entry for key, entry in bank.items() if key not in locked}
                markers = MarkerStream(open_bank)
                retry_messages, _, _ = self._build_messages(
                    session_id, action_type, source_text, source_label, payload, response_mode, repeated_ids=repeated
                )
                try:
                    result = await self._stream_with_fallback(
                        action_id,
                        retry_messages,
                        on_delta,
                        action_type=action_type,
                        primary_model=model,
                        response_mode=response_mode,
                        on_retry=on_retry,
                        bank=open_bank,
                    )
                    response, bank_ids = result["text"], result["bank_ids"]
                except RuntimeError as exc:
                    # Better the same answer again than no answer.
                    logger.warning("answer bank: the second request failed (%s); showing the entry again", exc)
                    await clear_screen()
                    held = response

            if holding:
                # Nothing but markers, and nothing on screen yet.
                entries = [bank[entry_id] for entry_id in bank_ids if entry_id in bank]
                max_words = merge_limit()
                merged = ""
                answers = [entry["answer"] for entry in entries]
                if needs_merge(answers, max_words):
                    # Each fact once. That alone may be enough; the model is asked only to shorten.
                    response = without_repeated(answers)
                    if len(response.split()) > max_words:
                        merged = await self._merge_entries(action_id, source_text, entries, max_words, model, show)
                if merged:
                    response = merged
                else:
                    if shown_chars:
                        await clear_screen()  # a merge that was refused after part of it was shown
                    await show(response)
                holding = False
            response, is_comment = split_comment(response)
            if bank and not bank_ids and not is_comment and action_type in ("answer_as_me", "answer_last_n") and not payload.get("continuation"):
                retold = self._retold_entry(session_id, source_text, response)
                if retold:
                    logging.info("answer bank: the model retold %s; showing the stored text", retold["id"])
                    response, bank_ids = retold["answer"], [retold["id"]]
            if result["provider"] == "openai":
                self._last_warm[self._warm_key(result["model"], messages[0]["content"])] = time.time()
            if len(bank_ids) == 1 and bank_ids[0] in bank and not is_comment:
                # A list of my questions is asked one at a time. A draft only shows how it starts:
                # the plan begins when I open it (accept_draft).
                intro, questions = mq.split_questions(bank[bank_ids[0]]["answer"])
                if questions and draft:
                    response = "\n\n".join(part for part in (intro, questions[0]) if part)
                elif questions:
                    response = await self._open_questions(session_id, bank[bank_ids[0]]) or response
            self.storage.complete_action(
                action_id, response, status="draft" if draft else "completed", bank_ids=bank_ids
            )
            await self.emit(
                {
                    "type": "action.completed",
                    "action_id": action_id,
                    "response": response,
                    "bank_ids": bank_ids,
                    "bank_titles": [bank[entry_id]["title"] for entry_id in bank_ids if entry_id in bank],
                    "draft": draft,
                    "kind": "comment" if is_comment else "answer",
                    "model_info": {
                        "provider": result["provider"],
                        "provider_label": result["provider_label"],
                        "model": result["model"],
                        "fallbacks": result["fallbacks"],
                        "planned_chain": result["planned_chain"],
                    },
                }
            )
        except asyncio.CancelledError:
            self.storage.complete_action(action_id, "", status="cancelled")
            raise
        except Exception as exc:
            self.storage.complete_action(action_id, "", status="error")
            await self.emit({"type": "action.error", "action_id": action_id, "message": str(exc)})

    async def _merge_entries(
        self,
        action_id: str,
        question: str,
        entries: list[dict[str, Any]],
        max_words: int,
        model: str,
        show: Callable[[str], Awaitable[None]],
    ) -> str:
        """One answer made of the entries given together: each fact once, within the word limit.
        Returns "" when the merge failed or is not made of my own words; the caller then shows
        the entries as written."""
        together = "\n\n".join(entry["answer"] for entry in entries)
        try:
            result = await self._stream_with_fallback(
                action_id,
                build_merge_messages(question, entries, max_words),
                show,
                action_type="merge_entries",
                primary_model=model,
                response_mode="normal",
                temperature=0.2,
            )
        except RuntimeError as exc:
            logger.warning("answer bank: merge failed (%s); showing the entries as written", exc)
            return ""
        merged = result["text"].strip()
        words = len(merged.split())
        if (
            words < MERGE_MIN_WORDS
            or words > len(together.split())
            or shared_words(merged, together) < MERGE_MIN_SHARED_WORDS
        ):
            logger.warning("answer bank: merge refused (%s words); showing the entries as written", words)
            return ""
        logger.info(
            "answer bank: merged %s: %s -> %s words", ", ".join(entry["id"] for entry in entries), len(together.split()), words
        )
        return merged

    def _resolve_source_text(self, session_id: str, payload: dict[str, Any]) -> str:
        explicit_text = str(payload.get("text") or "").strip()
        if explicit_text:
            return explicit_text

        count = int(payload.get("count") or 4)
        recent = self.storage.recent_utterances(session_id, limit=max(1, min(count, 12)))
        return " ".join(row["text"] for row in reversed(recent)).strip()

    def _resolve_source_label(self, action_type: str, payload: dict[str, Any], source_text: str) -> str:
        if action_type == "improve_answer":
            return "improve"
        if payload.get("utterance_id"):
            return "selected utterance"
        if payload.get("count"):
            count = int(payload.get("count") or 0)
            return f"last {count}" if source_text else f"last {count} fallback"
        return "direct prompt" if source_text else "recent transcript fallback"

    @staticmethod
    def _resolve_response_mode(payload: dict[str, Any]) -> str:
        mode = str(payload.get("response_mode") or "").strip().lower()
        return "quick" if mode == "quick" else "normal"

    async def _emit_wait_notice(self, action_id: str, first_delta_seen: Callable[[], bool]) -> None:
        await asyncio.sleep(settings.llm_first_wait_notice_seconds)
        if not first_delta_seen():
            await self.emit(
                {
                    "type": "action.status",
                    "action_id": action_id,
                    "message": "Still waiting for the model. You can cancel, or use Quick for the next answer.",
                }
            )

    async def _stream_with_fallback(
        self,
        action_id: str,
        messages: list[dict[str, str]],
        on_delta: Callable[[str], Awaitable[None]],
        action_type: str,
        primary_model: str,
        response_mode: str,
        on_retry: Callable[[], None] | None = None,
        bank: dict[str, dict[str, Any]] | None = None,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        max_tokens = QUICK_RESPONSE_MAX_TOKENS if response_mode == "quick" else DEFAULT_RESPONSE_MAX_TOKENS
        if temperature is None:
            temperature = 0.45 if response_mode == "quick" else 0.6
        failures: list[dict[str, str]] = []
        chain = self._planned_model_chain(primary_model)

        async def emit_status(message: str) -> None:
            await self.emit({"type": "action.status", "action_id": action_id, "message": message})

        for index, attempt in enumerate(chain):
            streamed_chars = 0

            async def attempt_delta(delta: str) -> None:
                nonlocal streamed_chars
                streamed_chars += len(delta)
                await on_delta(delta)

            try:
                text = await self._run_model_attempt(attempt, messages, attempt_delta, temperature, max_tokens)
                if not text.strip():
                    raise LLMRequestError(f"{attempt['label']} returned an empty response.")
                if self._looks_truncated(text):
                    raise LLMRequestError(f"{attempt['label']} returned a likely truncated response.")
                bank_ids: list[str] = []
                if bank:
                    text, bank_ids = expand_markers(text, bank)
                    if not text:
                        raise LLMRequestError(f"{attempt['label']} pointed at a prepared answer that does not exist.")
                return {
                    "text": text,
                    "bank_ids": bank_ids,
                    "provider": attempt["provider"],
                    "provider_label": attempt["provider_label"],
                    "model": attempt["model"],
                    "fallbacks": failures,
                    "planned_chain": chain,
                }
            except LLMRequestError as exc:
                failures.append(
                    {
                        "provider": attempt["provider"],
                        "model": attempt["model"],
                        "reason": str(exc),
                    }
                )
                next_attempt = chain[index + 1] if index + 1 < len(chain) else None
                if next_attempt and on_retry:
                    on_retry()
                if next_attempt:
                    if streamed_chars:
                        await self.emit({"type": "action.reset", "action_id": action_id})
                    await emit_status(
                        f"{attempt['label']} failed. Trying {next_attempt['label']}."
                    )

        raise RuntimeError(self._format_llm_failures(failures))

    async def _run_model_attempt(
        self,
        attempt: dict[str, str],
        messages: list[dict[str, str]],
        on_delta: Callable[[str], Awaitable[None]],
        temperature: float,
        max_tokens: int,
    ) -> str:
        provider = attempt["provider"]
        model = attempt["model"]
        if provider == "groq":
            return await self.llm.stream_chat(
                messages,
                on_delta,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        if provider == "groq_secondary":
            return await self.llm.stream_secondary_chat(
                messages,
                on_delta,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        if provider == "openai":
            return await self.llm.complete_openai_chat(
                messages,
                on_delta,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        raise LLMRequestError(f"Unknown provider: {provider}")

    def _planned_model_chain(self, primary_model: str) -> list[dict[str, str]]:
        attempts = []
        if self.llm.openai_enabled:
            attempts.append(self._model_attempt("openai", primary_model))
        if self.llm.enabled:
            attempts.append(self._model_attempt("groq", settings.groq_text_model))
        if self.llm.secondary_enabled:
            attempts.append(self._model_attempt("groq_secondary", settings.groq_text_model))
        return self._dedupe_model_chain(attempts)

    @staticmethod
    def _looks_truncated(text: str) -> bool:
        cleaned = re.sub(r"\s+", " ", text or "").strip()
        if len(cleaned) < 80:
            return False
        if re.search(r"[.!?][\])}\"']*$", cleaned):
            return False
        tail = cleaned.lower().rsplit(" ", 1)[-1].strip(" ,;:")
        incomplete_tail_words = {
            "a",
            "an",
            "and",
            "as",
            "at",
            "because",
            "but",
            "by",
            "for",
            "from",
            "in",
            "into",
            "making",
            "of",
            "on",
            "or",
            "so",
            "that",
            "the",
            "to",
            "with",
        }
        return cleaned.endswith((",", ";", ":")) or tail in incomplete_tail_words

    @staticmethod
    def _model_attempt(provider: str, model: str) -> dict[str, str]:
        provider_label = {
            "groq": "Groq key 1",
            "groq_secondary": "Groq key 2",
            "openai": "OpenAI",
        }.get(provider, provider)
        return {
            "provider": provider,
            "model": model,
            "label": f"{provider_label} {model}",
            "provider_label": provider_label,
        }

    @staticmethod
    def _dedupe_model_chain(attempts: list[dict[str, str]]) -> list[dict[str, str]]:
        chain: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for attempt in attempts:
            provider = attempt.get("provider", "")
            model = attempt.get("model", "")
            if not provider or not model:
                continue
            key = (provider, model)
            if key in seen:
                continue
            seen.add(key)
            chain.append(attempt)
        return chain

    @staticmethod
    def _format_llm_failures(failures: list[dict[str, str]]) -> str:
        if not failures:
            return "The model request failed."
        details = " ".join(
            f"{failure.get('provider', 'provider')} {failure.get('model', 'model')}: {failure.get('reason', '')}"
            for failure in failures
        )
        return "Model request failed after fallback attempts. " + details

    def _without_answered_start(self, session_id: str, source_text: str) -> str:
        """Drop the start of the selection when the last answer was already given for it.

        Happens when the interviewer goes on to a new question in the same stretch of speech:
        the selection then holds the answered question followed by the new one.
        """
        answered = [
            action for action in self.storage.session_completed_actions(session_id)
            if action["action_type"] not in QUESTION_ACTIONS | NOT_SPOKEN_ACTIONS
        ]
        if not answered:
            return source_text
        previous = self._letters(answered[-1]["source_text"])
        if len(previous) < ANSWERED_START_MIN_CHARS or not self._letters(source_text).startswith(previous):
            return source_text
        seen = 0
        for index, char in enumerate(source_text):
            if seen == len(previous):
                rest = source_text[index:].lstrip(" .,;:!?-")
                return rest if len(self._letters(rest)) >= ANSWERED_START_MIN_CHARS else source_text
            seen += char.isalnum()
        return source_text

    @staticmethod
    def _letters(text: str) -> str:
        return "".join(char.lower() for char in text if char.isalnum())

    def _build_messages(
        self,
        session_id: str,
        action_type: str,
        source_text: str,
        source_label: str,
        payload: dict[str, Any],
        response_mode: str,
        repeated_ids: list[str] | None = None,
    ) -> tuple[list[dict[str, str]], dict[str, str], dict[str, Any]]:
        profile = self.storage.get_active_interview_profile() or self.storage.ensure_default_interview_profile()
        quick = response_mode == "quick"
        interview_log, later_answers, log_info = self._interview_context(session_id, action_type, source_text, payload)
        if action_type != "improve_answer":
            source_text = self._without_answered_start(session_id, source_text)
        previous_draft = str(payload.get("previous_response") or "").strip()
        my_notes = self.storage.interview_notes_text(profile["id"], limit=200) if profile.get("id") else ""
        style = profile.get("response_style") or "Natural"

        bank_entries = self.storage.answer_bank(profile["id"]) if profile.get("id") else []
        bank_candidates: list[dict[str, Any]] = []
        if bank_entries and action_type != "improve_answer":
            index = self.bank_index()
            bank_candidates = [index.by_id[entry_id] for entry_id in index.nearest(source_text, BANK_CANDIDATES)]
        bank_used = self.storage.session_bank_ids(session_id) if bank_entries else []
        # Locked: given for an earlier question. An entry given for this same stretch of speech
        # stays open: asking again for the same question may show the same text again.
        same_question = {entry_id for item in later_answers for entry_id in item.get("bank_ids", [])}
        # Also open: an entry I opened while the interviewer was still saying this same speech
        # (the request for the whole speech then comes a few seconds later, with that entry on screen).
        for action in self.storage.session_completed_actions(session_id):
            if action["created_at"] >= log_info["speech_started_at"]:
                same_question.update(str(action.get("bank_ids") or "").split())
        bank_locked = [entry_id for entry_id in bank_used if entry_id not in same_question]

        system_text = build_system(profile, bank_entries)
        user_text = build_user(
            action_type,
            source_text,
            interview_log,
            later_answers,
            previous_draft,
            style,
            response_mode,
            my_notes,
            str(profile.get("interview_type") or ""),
            f"{profile.get('target_role') or ''} {profile.get('company_name') or ''} {profile.get('name') or ''}",
            bool(prepared_answers_text(profile)),
            bank_candidates,
            bank_used,
            bool(bank_entries),
            continuation=bool(payload.get("continuation")),
            allow_comment=not payload.get("auto"),
            bank_locked=set(bank_locked),
            repeated_ids=repeated_ids,
        )
        messages = [
            {"role": "system", "content": system_text},
            {"role": "user", "content": user_text},
        ]

        primary_model = settings.openai_improve_model if action_type == "improve_answer" else settings.openai_text_model
        total_chars = len(system_text) + len(user_text)
        log_text = "\n".join(interview_log)
        answers_text = "\n".join(item["answer"] for item in later_answers)
        context_inspector = {
            "source_label": source_label,
            "profile_name": profile.get("name") or "Untitled Interview",
            "profile_id": profile.get("id") or "",
            "target_role": profile.get("target_role") or "",
            "company_name": profile.get("company_name") or "",
            "question_detection": {
                "target": source_text,
                "confidence": "model",
                "method": "model_inferred",
                "reason": "The model finds the pending question using the interview so far.",
            },
            "recent_transcript_count": log_info["interviewer_lines"],
            "blocks": {
                "selected_text": self._inspect_text_block(source_text),
                "interview_so_far": self._inspect_text_block(log_text, log_info["omitted_chars"]),
                "already_suggested": self._inspect_text_block(answers_text),
                "my_notes": self._inspect_text_block(my_notes),
                "previous_draft": self._inspect_text_block(previous_draft),
                "system_rules_and_profile": self._inspect_text_block(system_text),
            },
            "prompt_chars": {
                "system": len(system_text),
                "user": len(user_text),
                "total": total_chars,
                "estimated_tokens": self._estimate_tokens(total_chars),
                "max_output_tokens": QUICK_RESPONSE_MAX_TOKENS if quick else DEFAULT_RESPONSE_MAX_TOKENS,
                "assessment": self._assess_prompt_size(total_chars),
            },
            "response_mode": response_mode,
            "answer_bank": {
                "entries": len(bank_entries),
                "candidates": [entry["id"] for entry in bank_candidates],
                "used": bank_used,
                "locked": bank_locked,
            },
            "models": {
                "primary": primary_model,
                "planned_chain": self._planned_model_chain(primary_model),
                "groq_primary": settings.groq_text_model if self.llm.enabled else "",
                "groq_secondary": settings.groq_text_model if self.llm.secondary_enabled else "",
            },
            "context_priority": [
                "System: rules, resume, job description, prepared answers, answer bank index, guardrails (stable, cached)",
                "Interview so far: everything the interviewer said and every answer suggested, oldest first",
                "Answers already suggested for this same selection (to avoid repetition)",
                "Interview notes",
                "Selected text and task",
            ],
            "memory": {
                "completed_actions_used": log_info["answers_used"],
                "limit": log_info["answers_total"],
            },
        }
        return messages, {"system": system_text, "user": user_text}, context_inspector

    def _interview_context(
        self,
        session_id: str,
        action_type: str,
        source_text: str,
        payload: dict[str, Any],
    ) -> tuple[list[str], list[dict[str, str]], dict[str, int]]:
        """The whole interview before the selected text, oldest first.

        Returns (log lines, answers already suggested for the selection itself, counters).
        The log only grows between requests, so the provider can also cache it as a prefix.
        """
        clean = lambda value: re.sub(r"\s+", " ", str(value or "")).strip()  # noqa: E731
        rows = [row for row in self.storage.session_utterances(session_id) if clean(row["text"])]

        # Where the selection starts. It can span several rows, so look for its first sentence.
        search_end = len(rows)
        display_id = str(payload.get("utterance_id") or "")
        anchor = self.storage.get_utterance(re.sub(r"-\d+$", "", display_id), session_id) if display_id else None
        if anchor:
            search_end = sum(1 for row in rows if row["created_at"] <= anchor["created_at"])
        normalized = clean(source_text)
        head = re.split(r"(?<=[.!?])\s+", normalized)[0][:60] if normalized else ""
        cut_index = max(0, search_end - 1) if anchor else len(rows)
        prefix = ""
        if head:
            for index in range(search_end - 1, -1, -1):
                position = clean(rows[index]["text"]).find(head)
                if position >= 0:
                    cut_index = index
                    prefix = clean(rows[index]["text"])[:position].strip()
                    break
        cut_time = rows[cut_index]["created_at"] if cut_index < len(rows) else float("inf")

        entries: list[tuple[float, str]] = [
            (row["created_at"], f"Interviewer: {clean(row['text'])}") for row in rows[:cut_index]
        ]
        if prefix:
            entries.append((cut_time, f"Interviewer: {prefix}"))

        later_answers: list[dict[str, str]] = []
        answers_used = 0
        answers = [
            action
            for action in self.storage.session_completed_actions(session_id)
            if action["action_type"] not in NOT_SPOKEN_ACTIONS
        ]
        for action in answers:
            response = clean(action["response"])
            if action["created_at"] < cut_time:
                label = QUESTION_ACTIONS_LABEL if action["action_type"] in QUESTION_ACTIONS else ANSWER_LABEL
                entries.append((action["created_at"], f"{label}: {response}"))
                answers_used += 1
            elif action_type != "improve_answer":
                # Requested after the selected speech: an earlier answer to this same selection.
                later_answers.append(
                    {
                        "question": clean(action["source_text"]),
                        "answer": response,
                        "bank_ids": str(action.get("bank_ids") or "").split(),
                    }
                )
        later_answers = later_answers[-LATER_ANSWERS_LIMIT:]
        answers_used += len(later_answers)

        entries.sort(key=lambda entry: entry[0])
        lines, omitted_chars = self._trim_log([text for _, text in entries])
        # When the selected speech started: a stored speech has the time it ended, and a speech
        # that is still being said ends now.
        spoken = clean(rows[cut_index]["text"]) if cut_index < len(rows) else clean(source_text)
        ended_at = cut_time if cut_index < len(rows) else self.now()
        info = {
            "speech_started_at": ended_at - len(spoken.split()) / SPEECH_WORDS_PER_SECOND - SPEECH_START_MARGIN_SECONDS,
            "interviewer_lines": sum(1 for line in lines if line.startswith("Interviewer: ")),
            "answers_used": answers_used,
            "answers_total": len(answers),
            "omitted_chars": omitted_chars,
        }
        return lines, later_answers, info

    @staticmethod
    def _trim_log(lines: list[str]) -> tuple[list[str], int]:
        """Safety cap for very long sessions. Drops the oldest lines in big steps, so the start of
        the log (and the provider's cached prefix) only changes once in a while."""
        total = sum(len(line) + 1 for line in lines)
        if total <= INTERVIEW_LOG_MAX_CHARS:
            return lines, 0
        steps = -(-(total - INTERVIEW_LOG_MAX_CHARS) // INTERVIEW_LOG_DROP_STEP_CHARS)
        target = steps * INTERVIEW_LOG_DROP_STEP_CHARS
        dropped = 0
        index = 0
        while index < len(lines) - 1 and dropped < target:
            dropped += len(lines[index]) + 1
            index += 1
        return [OMITTED_LINE, *lines[index:]], dropped

    @staticmethod
    def _inspect_text_block(text: str, omitted_chars: int = 0) -> dict[str, Any]:
        return {
            "present": bool(text.strip()),
            "chars": len(text),
            "original_chars": len(text) + omitted_chars,
            "truncated": omitted_chars > 0,
            "max_chars": 0,
        }

    @staticmethod
    def _assess_prompt_size(total_chars: int) -> dict[str, str]:
        if total_chars <= 60000:
            return {
                "level": "healthy",
                "message": "Prompt size is comfortably within the target range for live answers.",
            }
        if total_chars <= 110000:
            return {
                "level": "elevated",
                "message": "Long session: the prompt is large but most of it is cached. Answers may start a little slower.",
            }
        return {
            "level": "large",
            "message": "Very large prompt: trim the job description or notes in the interview setup.",
        }

    @staticmethod
    def _estimate_tokens(total_chars: int) -> int:
        return max(1, round(total_chars / 4))

    async def analyze_profile(self, profile: dict[str, Any]) -> dict[str, Any]:
        """One-time review of resume vs. job. Returns guardrails, gaps and a cleaned job description."""
        resume = str(profile.get("resume_text") or "").strip()
        if not resume:
            raise RuntimeError("Add the resume text first.")

        sections = [
            ("Resume", "resume_text"),
            ("Extra facts written by the candidate (true, same weight as the resume)", "extra_facts"),
            ("Answers the candidate prepared for this interview (their facts are true)", "prepared_answers"),
            ("Answers the candidate prepared for every interview (their facts are true)", "general_prepared_answers"),
            ("Job description", "job_description_text"),
            ("Cover letter", "cover_letter_text"),
            ("LinkedIn/profile", "linkedin_text"),
            ("Personal notes", "personal_notes"),
            ("Company information", "company_info"),
        ]
        data_blocks = []
        for label, key in sections:
            value = str(profile.get(key) or "").strip()
            if value:
                data_blocks.append(f"<{key}>\n{value}\n</{key}>")
        has_job = bool(str(profile.get("job_description_text") or "").strip())
        today = datetime.date.today().isoformat()

        messages = [
            {
                "role": "system",
                "content": (
                    "You prepare the guardrails for a live job-interview copilot. The copilot writes answers "
                    "that the candidate speaks out loud as themselves, so a wrong claim can cost the candidate the job. "
                    "Be factual and conservative. Use only the text you are given. Never invent facts about the candidate."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Today is {today}.\n\n"
                    + "\n\n".join(data_blocks)
                    + "\n\nReturn ONLY a JSON object with exactly these keys:\n"
                    '"guardrails": a string of 4 to 10 lines, each starting with "- ", written in first person '
                    "(\"I ...\"), plain English, one or two short sentences each. Cover only what the text supports:\n"
                    "  1. Concrete tools, technologies, certifications, domains or experience that the job asks for and "
                    "the resume does not show. Write: \"I have no direct experience with X, Y. Never claim it. If asked, "
                    "say so plainly in one sentence and connect it to my closest real experience.\" Skip soft skills.\n"
                    "  2. Scope limits that the resume wording shows (for example supported versus led, coordinated "
                    "versus built). Only when the verbs in the resume clearly say it.\n"
                    "  3. Whether the most recent job is current or already ended, using today's date.\n"
                    "  4. The metrics the resume actually states. Never invent other numbers and never explain how a "
                    "number was measured.\n"
                    "  5. One positioning line: how I should come across, based on my real experience.\n"
                    "  If the text does not clearly support a line, leave that line out.\n"
                    '"gaps": an array of up to 8 short strings. Each string names one job requirement and says what the '
                    "resume shows or lacks for it. Empty array if there is no job description.\n"
                    '"clean_job_description": the job description reduced to the role summary, responsibilities, '
                    "requirements, nice-to-haves and facts about the team or culture. Keep the original wording. Remove "
                    "benefits, perks, salary, how to apply, legal text and repeated slogans. Plain text with short "
                    "headings. If there is no job description, return an empty string."
                ),
            },
        ]
        raw = await self.llm.complete_chat(
            messages,
            model=settings.openai_analysis_model,
            temperature=0.2,
            max_tokens=3000,
            prefer_openai=True,
        )
        result = self._parse_analysis(raw)
        if not has_job:
            result["gaps"] = []
            result["clean_job_description"] = ""
        return result

    async def summarize_session(self, session_id: str, started_at: float, profile: dict[str, Any]) -> str:
        """Short record of one finished interview, to paste into the profile's previous rounds."""
        rows = [(row["created_at"], f"Interviewer: {row['text']}") for row in self.storage.session_utterances(session_id)]
        answers = self.storage.session_completed_actions(session_id)
        if not answers:
            raise RuntimeError("That session has no answers to summarize.")
        for action in answers:
            if action["action_type"] in NOT_SPOKEN_ACTIONS:
                continue
            label = QUESTION_ACTIONS_LABEL if action["action_type"] in QUESTION_ACTIONS else ANSWER_LABEL
            rows.append((action["created_at"], f"{label}: {action['response']}"))
        log, _ = self._trim_log([line for _, line in sorted(rows, key=lambda row: row[0])])
        day = datetime.date.fromtimestamp(started_at).isoformat()
        round_name = SUMMARY_ROUND_NAMES.get(str(profile.get("interview_type") or ""), "interview")
        messages = [
            {
                "role": "system",
                "content": (
                    "You write a short record of a job interview for the candidate. It will be given to an AI copilot "
                    "in the next interview round with the same company, so the candidate stays consistent. "
                    "Use only what is in the transcript. Never add facts. The interviewer lines come from automatic "
                    "speech recognition and can have wrong words."
                ),
            },
            {
                "role": "user",
                "content": (
                    "<transcript>\n" + "\n".join(log) + "\n</transcript>\n\n"
                    "The lines that start with Me (suggested ...) are the answers the candidate was given to say. "
                    "Assume the candidate said something close to them.\n\n"
                    f"Write the record in plain text, at most 260 words. Start with this line: Round on {day} "
                    f"({round_name}). Add the interviewer's name to that line only if the transcript gives it.\n"
                    "Then these short sections, each with a label and brief lines that start with a dash. "
                    "Leave a section out when the transcript has nothing for it:\n"
                    "Topics they asked about: one line with the topics, in order.\n"
                    "What I told them: every fact I committed to, with the exact numbers, dates, names and reasons "
                    "(salary, start date, work authorization, location, why I left, which projects and results I used "
                    "as examples).\n"
                    "What they told me: facts about the role, the company, the salary range and the next steps.\n"
                    "Questions I asked them.\n"
                    "Write in first person as the candidate. No advice and no opinion on how it went."
                ),
            },
        ]
        text = await self.llm.complete_chat(
            messages,
            model=settings.openai_analysis_model,
            temperature=0.2,
            max_tokens=1500,
            prefer_openai=True,
        )
        text = (text or "").strip()
        if not text:
            raise RuntimeError("The summary came back empty. Try again.")
        return text

    @staticmethod
    def _parse_analysis(raw: str) -> dict[str, Any]:
        text = (raw or "").strip()
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise RuntimeError("The analysis did not return JSON. Try again.")
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise RuntimeError("The analysis returned invalid JSON. Try again.") from exc
        guardrails = str(data.get("guardrails") or "").strip()
        gaps = [str(item).strip() for item in (data.get("gaps") or []) if str(item).strip()]
        return {
            "guardrails": guardrails,
            "gaps": gaps[:8],
            "clean_job_description": str(data.get("clean_job_description") or "").strip(),
        }

    async def _run_screenshot_action(self, session_id: str, action_id: str) -> None:
        prompt = (
            "Analyze this screenshot for code, meeting content, or technical context. "
            "If code is present, explain the issue and suggest a clear fix. "
            "If no code is present, summarize the useful context and suggest what I should say next."
        )
        self.storage.create_action(action_id, session_id, "screenshot_code_help", "Screenshot analysis")
        await self.emit(
            {
                "type": "action.requested",
                "action_id": action_id,
                "action_type": "screenshot_code_help",
                "source_text": "Screenshot analysis",
                "source_label": "screenshot",
                "context_debug": {"system": "(vision action)", "user": "Screenshot analysis"},
                "context_inspector": {
                    "source_label": "screenshot",
                    "profile_name": "",
                    "question_detection": {
                        "target": "Screenshot analysis",
                        "confidence": "high",
                        "method": "vision_action",
                        "reason": "Screenshot action uses image context.",
                    },
                    "blocks": {},
                    "prompt_chars": {"system": 0, "user": len(prompt), "total": len(prompt)},
                    "context_priority": ["Screenshot image", "Vision prompt"],
                },
                "label": ACTION_LABELS["screenshot_code_help"],
            }
        )

        try:
            from PIL import ImageGrab
        except ImportError as exc:
            raise RuntimeError("Pillow is required for screenshot actions.") from exc

        settings.screenshot_dir.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(
            suffix=".jpg",
            dir=settings.screenshot_dir,
            delete=False,
        ) as handle:
            screenshot_path = Path(handle.name)

        screenshot = ImageGrab.grab()
        screenshot.convert("RGB").save(screenshot_path, quality=45)
        image_base64 = base64.b64encode(screenshot_path.read_bytes()).decode("utf-8")

        async def on_delta(delta: str) -> None:
            self._ensure_live(action_id)
            await self.emit({"type": "action.delta", "action_id": action_id, "delta": delta})

        response = await self.llm.analyze_image(image_base64, prompt, on_delta)
        self.storage.complete_action(action_id, response)
        await self.emit({"type": "action.completed", "action_id": action_id, "response": response})
