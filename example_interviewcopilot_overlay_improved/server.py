from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from typing import Any

import websockets

from actions import ActionService
from answer_bank import OptionFilter, validate_entries
from config import settings
from llm_service import LLMService
from meeting_recorder import MeetingRecorder
from storage import Storage
from stt_service import STTService


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s interview_copilot_overlay %(message)s",
)

session_id = str(uuid.uuid4())
clients: set[Any] = set()
storage = Storage(settings.db_path)
storage.create_session(session_id)
storage.ensure_default_interview_profile()
llm_service = LLMService()
meeting_recorder = MeetingRecorder(settings.recordings_dir)
stt_service: STTService | None = None
action_service: ActionService | None = None


async def emit(event: dict[str, Any]) -> None:
    event.setdefault("session_id", session_id)
    if not clients:
        return
    payload = json.dumps(event, ensure_ascii=True)
    dead_clients = []
    for websocket in list(clients):
        try:
            await websocket.send(payload)
        except Exception:
            dead_clients.append(websocket)
    for websocket in dead_clients:
        clients.discard(websocket)


async def handle_json(message: dict[str, Any]) -> None:
    global action_service
    message_type = message.get("type")

    if message_type == "profiles.get":
        await emit_profiles()
        return

    if message_type == "session.export_history":
        await emit(
            {
                "type": "session.export_history",
                "request_id": message.get("request_id"),
                "text": storage.export_session_history(session_id),
            }
        )
        return

    if message_type == "profile.save":
        profile = storage.save_interview_profile(message.get("profile") or {})
        storage.set_active_interview_profile(profile["id"])
        await emit_profiles()
        warm_cache()
        return

    if message_type in ("bank.import", "bank.clear"):
        await change_answer_bank(message)
        return

    if message_type == "bank.variants":
        run_in_background(write_bank_variants(str(message.get("scope") or "profile")))
        return

    if message_type == "bank.show":
        if action_service is not None:
            await action_service.show_bank_answer(session_id, message)
        return

    if message_type.startswith("myq."):
        if action_service is not None:
            await action_service.question_command(session_id, message)
        return

    if message_type == "profile.select":
        profile = storage.set_active_interview_profile(str(message.get("profile_id") or ""))
        if not profile:
            await emit({"type": "profile.error", "message": "Interview profile not found."})
            return
        if action_service is not None:
            await asyncio.to_thread(action_service.bank_index)
        await emit_profiles()
        warm_cache()
        return

    if message_type == "profile.duplicate":
        profile = storage.duplicate_interview_profile(str(message.get("profile_id") or ""))
        if not profile:
            await emit({"type": "profile.error", "message": "Interview profile not found."})
            return
        storage.set_active_interview_profile(profile["id"])
        await emit_profiles()
        warm_cache()
        return

    if message_type == "profile.archive":
        storage.archive_interview_profile(str(message.get("profile_id") or ""))
        await emit_profiles()
        return

    if message_type == "profile.analyze":
        if action_service is None:
            await emit({"type": "profile.analysis.error", "message": "Action service is not ready."})
            return
        await emit({"type": "profile.analysis.started"})
        try:
            result = await action_service.analyze_profile(message.get("profile") or {})
        except Exception as exc:
            logging.exception("profile analysis failed")
            await emit({"type": "profile.analysis.error", "message": str(exc)})
            return
        await emit({"type": "profile.analysis.completed", **result})
        return

    if message_type == "session.list":
        await emit({"type": "session.summary.sessions", "sessions": storage.answered_sessions()})
        return

    if message_type == "session.summarize":
        # The session that was chosen in the list. Without one: the running session when it has
        # answers; otherwise the last one that does (after a restart).
        target_id = str(message.get("session_id") or "") or session_id
        if not storage.session_completed_actions(target_id):
            latest = storage.latest_answered_session()
            target_id = latest["id"] if latest else ""
        profile = storage.get_active_interview_profile()
        started_at = storage.session_started_at(target_id) if target_id else None
        if action_service is None or not profile or started_at is None:
            await emit({"type": "session.summary.error", "message": "There is no interview with answers to summarize yet."})
            return
        await emit({"type": "session.summary.started"})
        try:
            text = await action_service.summarize_session(target_id, started_at, profile)
        except Exception as exc:
            logging.exception("session summary failed")
            await emit({"type": "session.summary.error", "message": str(exc)})
            return
        await emit({"type": "session.summary.completed", "text": text, "started_at": started_at})
        return

    if message_type == "action.request":
        if action_service is None:
            await emit({"type": "action.error", "message": "Action service is not ready."})
            return
        await action_service.request(session_id, message)
        return

    if message_type == "action.accept":
        if action_service is not None:
            await action_service.accept_draft(session_id, message)
        return

    if message_type == "action.cancel":
        if action_service is not None:
            await action_service.cancel(str(message.get("action_id") or ""))
        return

    if message_type == "action.delete":
        action_id = str(message.get("action_id") or "")
        if action_service is not None:
            await action_service.cancel(action_id)
        if action_id:
            storage.delete_action(action_id, session_id)
            await emit({"type": "action.deleted", "action_id": action_id})
        return

    if message_type == "transcript.merge_previous":
        await merge_previous_transcript(message)
        return

    if message_type == "transcript.delete":
        await delete_transcript(message)
        return

    if message_type in ("recording.start", "recording.stop"):
        if message_type == "recording.start":
            meeting_recorder.start()
        else:
            meeting_recorder.stop()
        await emit(meeting_recorder.status())
        return

    if message_type == "context.my_note":
        text = str(message.get("text") or "").strip()
        profile = storage.get_active_interview_profile()
        if text and profile:
            storage.add_interview_note(profile["id"], text, str(message.get("source") or "manual"))
            await emit_notes()
        return

    if message_type == "context.notes.delete":
        profile = storage.get_active_interview_profile()
        if profile:
            storage.delete_interview_note(str(message.get("note_id") or ""), profile["id"])
            await emit_notes()
        return

    await emit({"type": "connection.status", "warning": f"Unknown event: {message_type}"})


async def merge_previous_transcript(message: dict[str, Any]) -> None:
    current_display_id = str(message.get("utterance_id") or "").strip()
    previous_display_id = str(message.get("previous_utterance_id") or "").strip()
    merged_text = re.sub(r"\s+", " ", str(message.get("merged_text") or "")).strip()
    if not current_display_id or not previous_display_id or not merged_text:
        await emit({"type": "transcript.merge_error", "message": "Missing transcript merge data."})
        return

    # A stored utterance is shown as several cards. The client sends the full text each stored
    # utterance must have after the merge, so the cards outside the merge are kept.
    current_row_text = re.sub(r"\s+", " ", str(message.get("current_row_text") or "")).strip() or merged_text
    previous_row_text = re.sub(r"\s+", " ", str(message.get("previous_row_text") or "")).strip()

    current_id = _storage_utterance_id(current_display_id)
    previous_id = _storage_utterance_id(previous_display_id)
    if current_id == previous_id:
        storage.update_utterance_text(current_id, session_id, current_row_text)
        await emit(
            {
                "type": "transcript.merged_previous",
                "utterance_id": current_display_id,
                "previous_utterance_id": previous_display_id,
                "text": merged_text,
            }
        )
        return

    current_row = storage.get_utterance(current_id, session_id)
    previous_row = storage.get_utterance(previous_id, session_id)
    if current_row:
        storage.update_utterance_text(current_id, session_id, current_row_text)
        if previous_row and previous_row_text:
            storage.update_utterance_text(previous_id, session_id, previous_row_text)
        elif previous_row:
            storage.delete_utterance(previous_id, session_id)
    elif previous_row:
        storage.update_utterance_text(previous_id, session_id, f"{previous_row_text} {current_row_text}".strip())

    await emit(
        {
            "type": "transcript.merged_previous",
            "utterance_id": current_display_id,
            "previous_utterance_id": previous_display_id,
            "text": merged_text,
        }
    )


def _storage_utterance_id(display_id: str) -> str:
    return re.sub(r"-\d+$", "", display_id)


async def delete_transcript(message: dict[str, Any]) -> None:
    display_id = str(message.get("utterance_id") or "").strip()
    if not display_id:
        await emit({"type": "transcript.delete_error", "message": "Missing transcript id."})
        return

    storage_id = _storage_utterance_id(display_id)
    replacement_text = re.sub(r"\s+", " ", str(message.get("replacement_text") or "")).strip()
    if replacement_text:
        storage.update_utterance_text(storage_id, session_id, replacement_text)
    else:
        storage.delete_utterance(storage_id, session_id)
    await emit(
        {
            "type": "transcript.deleted",
            "utterance_id": display_id,
        }
    )


def ready_connections() -> None:
    """Open connections to OpenAI ahead of time: the next answer skips the handshake."""
    if llm_service.openai_enabled:
        run_in_background(asyncio.to_thread(llm_service.openai_connections.prepare))


def warm_cache() -> None:
    ready_connections()
    if action_service is not None:
        action_service.warm_in_background()
        run_in_background(asyncio.to_thread(action_service.bank_index))


background_tasks: set[asyncio.Task[Any]] = set()


def run_in_background(awaitable) -> None:
    task = asyncio.ensure_future(awaitable)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


# ---- Answer bank

def _bank_scope_id(scope: str) -> str | None:
    """'' for the bank shared by every interview, else the id of the active interview."""
    if scope == "general":
        return ""
    profile = storage.get_active_interview_profile()
    return profile["id"] if profile else None


async def emit_bank(message: str = "", error: bool = False, busy: bool = False) -> None:
    profile = storage.get_active_interview_profile()
    counts = storage.answer_bank_counts(profile["id"] if profile else "")
    entries = storage.answer_bank(profile["id"]) if profile else storage.answer_bank_entries("")
    semantic = bool(action_service and action_service._bank_index and action_service._bank_index[1].semantic)
    await emit(
        {
            "type": "bank.current",
            "profile_id": profile["id"] if profile else "",
            "counts": counts,
            "with_variants": sum(1 for entry in entries if entry["auto_variants"]),
            "semantic": semantic,
            "message": message,
            "error": error,
            "busy": busy,
        }
    )


async def change_answer_bank(message: dict[str, Any]) -> None:
    scope = "general" if message.get("scope") == "general" else "profile"
    scope_id = _bank_scope_id(scope)
    if scope_id is None:
        await emit_bank("Save the interview first.", error=True)
        return
    entries: list[dict[str, Any]] = []
    if message.get("type") == "bank.import":
        try:
            entries = validate_entries(message.get("entries"))
        except ValueError as exc:
            await emit_bank(f"Not imported: {exc} The bank was not changed.", error=True)
            return
    storage.replace_answer_bank(scope_id, entries)
    if action_service is not None:
        await asyncio.to_thread(action_service.bank_index)
    where = "every interview" if scope == "general" else "this interview"
    await emit_bank(f"{len(entries)} answers imported for {where}." if entries else f"Answer bank of {where} cleared.")
    warm_cache()


async def write_bank_variants(scope: str) -> None:
    """Ask the model for other wordings of every question, so the local search finds more of them."""
    scope = "general" if scope == "general" else "profile"
    scope_id = _bank_scope_id(scope)
    entries = storage.answer_bank_entries(scope_id) if scope_id is not None else []
    if action_service is None or not entries:
        await emit_bank("Import an answer bank first.", error=True)
        return
    await emit_bank(f"Writing other wordings for {len(entries)} questions... this takes a minute or two.", busy=True)
    try:
        variants = await action_service.generate_bank_variants(entries)
    except Exception as exc:
        logging.exception("answer bank variants failed")
        await emit_bank(f"Could not write the wordings: {exc}", error=True)
        return
    storage.set_answer_bank_auto_variants(scope_id, variants)
    await asyncio.to_thread(action_service.bank_index)
    await emit_bank(f"Other wordings written for {len(variants)} of {len(entries)} questions.")


class BankSuggester:
    """Offers answer bank entries while the interviewer speaks. Only the newest text is searched:
    when updates arrive faster than the search, the ones in between are skipped."""

    JOIN_SECONDS = 4.0  # a pause shorter than this may be the same question going on

    def __init__(self) -> None:
        self.pending: dict[str, Any] | None = None
        self.running = False
        self.last_final: dict[str, Any] | None = None
        self.sent: dict[str, tuple[Any, ...]] = {}
        self.steady = OptionFilter()

    def on_transcript(self, event: dict[str, Any]) -> None:
        if event.get("type") not in ("transcript.partial", "transcript.final") or event.get("source") != "other":
            return
        self.pending = event
        if not self.running:
            self.running = True
            run_in_background(self._drain())

    async def _drain(self) -> None:
        try:
            while self.pending is not None:
                event, self.pending = self.pending, None
                try:
                    await self._suggest(event)
                except Exception:
                    logging.exception("answer bank suggestions failed")
        finally:
            self.running = False

    async def _suggest(self, event: dict[str, Any]) -> None:
        if action_service is None:
            return
        text = str(event.get("text") or "").strip()
        final = event["type"] == "transcript.final"
        utterance_id = str(event.get("utterance_id") or "")
        query = text
        previous = self.last_final
        if previous and previous["utterance_id"] != utterance_id and time.time() - previous["at"] < self.JOIN_SECONDS + len(text) / 12:
            # The recognizer cuts at short pauses: a question can be split over two utterances.
            query = f"{previous['text']} {text}"
        options = await asyncio.to_thread(action_service.bank_options, session_id, query) if text else []
        options = self.steady.filter(utterance_id, options, final, time.time())
        if final and text:
            self.last_final = {"utterance_id": utterance_id, "text": text, "at": time.time()}
        signature = (final, tuple((option["id"], option["used"]) for option in options))
        if self.sent.get(utterance_id) == signature or (not options and utterance_id not in self.sent):
            return
        if len(self.sent) > 200:
            self.sent.clear()
        self.sent[utterance_id] = signature
        await emit(
            {
                "type": "bank.suggestions",
                "utterance_id": utterance_id,
                "final": final,
                "created_at": event.get("created_at"),
                "options": options,
            }
        )


bank_suggester = BankSuggester()


async def emit_transcript(event: dict[str, Any]) -> None:
    """Emit used by speech recognition: sends the event, then looks for prepared answers."""
    await emit(event)
    bank_suggester.on_transcript(event)


async def keep_cache_warm() -> None:
    """While a client is connected, refresh the prompt cache before it expires."""
    while True:
        await asyncio.sleep(60)
        if clients and action_service is not None:
            await action_service.warm_cache()
            ready_connections()


async def report_recording() -> None:
    while True:
        await asyncio.sleep(1)
        if meeting_recorder.active:
            await emit(meeting_recorder.status())


async def emit_notes() -> None:
    profile = storage.get_active_interview_profile()
    await emit(
        {
            "type": "context.notes.current",
            "profile_id": profile["id"] if profile else "",
            "notes": storage.list_interview_notes(profile["id"]) if profile else [],
        }
    )


async def emit_profiles() -> None:
    active_profile = storage.get_active_interview_profile() or storage.ensure_default_interview_profile()
    await emit(
        {
            "type": "profiles.current",
            "profiles": storage.list_interview_profiles(),
            "active_profile": active_profile,
            "openai_setup": "configured" if llm_service.openai_enabled else "not_configured",
            "groq_secondary_setup": "configured" if llm_service.secondary_enabled else "not_configured",
        }
    )
    await emit_notes()
    await emit_bank()


async def websocket_handler(websocket, path=None) -> None:
    clients.add(websocket)
    await websocket.send(
        json.dumps(
            {
                "type": "connection.status",
                "session_id": session_id,
                "stt": "ready" if stt_service and stt_service.ready.is_set() else "starting",
                "llm": "configured" if (llm_service.enabled or llm_service.secondary_enabled or llm_service.openai_enabled) else "missing_api_key",
                "profiles": storage.list_interview_profiles(),
                "active_profile": storage.get_active_interview_profile(),
                "openai_setup": "configured" if llm_service.openai_enabled else "not_configured",
                "groq_secondary_setup": "configured" if llm_service.secondary_enabled else "not_configured",
            },
            ensure_ascii=True,
        )
    )
    plan = action_service.question_plans.get(session_id) if action_service else None
    if plan:
        await websocket.send(json.dumps(plan.snapshot(), ensure_ascii=True))  # a window opened late
    try:
        async for message in websocket:
            try:
                if isinstance(message, bytes):
                    meeting_recorder.feed(message)
                    if stt_service:
                        stt_service.feed_audio_message(message)
                    continue
                await handle_json(json.loads(message))
            except json.JSONDecodeError:
                await emit({"type": "connection.status", "warning": "Invalid JSON message ignored."})
            except Exception as exc:
                logging.exception("message handling failed")
                await emit({"type": "connection.status", "error": str(exc)})
    finally:
        clients.discard(websocket)


async def main() -> None:
    global stt_service, action_service
    loop = asyncio.get_running_loop()
    stt_service = STTService(session_id, storage, emit_transcript)
    stt_service.start(loop)
    action_service = ActionService(storage, llm_service, emit)

    logging.info("Interview Copilot session_id=%s", session_id)
    logging.info("WebSocket listening on ws://%s:%s", settings.host, settings.ws_port)
    if not llm_service.enabled and not llm_service.secondary_enabled and not llm_service.openai_enabled:
        logging.warning("No LLM API keys configured. LLM actions will report a setup error.")
    if llm_service.secondary_enabled:
        logging.info("Secondary Groq fallback is configured.")
    if llm_service.openai_enabled:
        logging.info("OpenAI is configured (live answers and profile analysis).")

    # max_size: an imported answer bank arrives as one message.
    async with websockets.serve(websocket_handler, settings.host, settings.ws_port, max_size=8 * 2**20):
        warm_cache()
        run_in_background(report_recording())
        await keep_cache_warm()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        if stt_service:
            stt_service.shutdown()
