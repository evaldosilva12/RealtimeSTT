from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from typing import Any

import websockets

from actions import ActionService
from config import settings
from llm_service import LLMService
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

    if message_type == "profile.select":
        profile = storage.set_active_interview_profile(str(message.get("profile_id") or ""))
        if not profile:
            await emit({"type": "profile.error", "message": "Interview profile not found."})
            return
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

    if message_type == "session.summarize":
        # The running session when it has answers; otherwise the last one that does (after a restart).
        target_id = session_id
        if not storage.session_completed_actions(session_id):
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


def warm_cache() -> None:
    if action_service is not None:
        action_service.warm_in_background()


async def keep_cache_warm() -> None:
    """While a client is connected, refresh the prompt cache before it expires."""
    while True:
        await asyncio.sleep(60)
        if clients and action_service is not None:
            await action_service.warm_cache()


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
    try:
        async for message in websocket:
            try:
                if isinstance(message, bytes):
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
    stt_service = STTService(session_id, storage, emit)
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

    async with websockets.serve(websocket_handler, settings.host, settings.ws_port):
        warm_cache()
        await keep_cache_warm()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        if stt_service:
            stt_service.shutdown()
