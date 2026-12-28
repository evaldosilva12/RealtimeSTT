"""Replay a recorded interview with the current prompts and compare the answers.

Every answer of a stored session is requested again, in the same order and with the
same transcript the app had at that moment. The work happens on a temporary copy of the
database, so the real sessions are never changed. Each answer is one real API call.

Usage (from this folder, with the app's venv):
    python replay_session.py                 latest session that has answers
    python replay_session.py b43bef37        session whose id starts with b43bef37
    python replay_session.py --profile "Peter Bloom"     use that interview profile
    python replay_session.py --count "training|workshop" --count "Procore"
    python replay_session.py --summary       also print the "previous rounds" summary
    python replay_session.py --prepared tmp/company.txt --prepared-general tmp/general.txt
                                             try prepared answers from text files (not saved)

Output: a table of the words and names repeated most (recorded answers versus new
answers), the counts for each --count pattern, and replay_results/<session>.md with
every question and both answers side by side.

Sessions do not record which interview profile was active. The replay uses the profile
that is active now unless --profile names another one, so pass --profile when the
session was recorded with a different interview.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import shutil
import sys
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path

from actions import ActionService
from config import settings
from llm_service import LLMService
from prompt_builder import COMMON_WORDS, _stem
from storage import Storage

OUT_DIR = Path(__file__).parent / "replay_results"
NO_QUESTION = "(No question"
TOP_WORDS = 15


def repeated_terms(answers: list[str]) -> Counter[str]:
    """In how many answers each word or name appears (common words left out)."""
    counts: Counter[str] = Counter()
    for answer in answers:
        words = {_stem(word) for word in re.findall(r"(?<![A-Za-z'’-])[a-z]{4,}(?![A-Za-z'’])", answer)}
        names = set(re.findall(r"(?<=[a-z0-9,] )[A-Z][A-Za-z0-9-]{2,}", answer))
        counts.update({word for word in words if word not in COMMON_WORDS} | names)
    return counts


async def replay(storage: Storage, source_session: str) -> tuple[list[dict[str, str]], ActionService, str]:
    connection = storage.connection
    utterances = [
        dict(row)
        for row in connection.execute(
            "SELECT * FROM utterances WHERE session_id = ? AND status = 'final' ORDER BY created_at",
            (source_session,),
        )
    ]
    actions = [
        dict(row)
        for row in connection.execute("SELECT * FROM actions WHERE session_id = ? ORDER BY created_at", (source_session,))
    ]
    session_id = str(uuid.uuid4())
    storage.create_session(session_id)
    events: list[dict] = []

    async def emit(event: dict) -> None:
        events.append({**event, "at": time.perf_counter()})

    service = ActionService(storage, LLMService(), emit)
    results: list[dict[str, str]] = []
    next_utterance = 0
    for number, action in enumerate(actions, start=1):
        # The transcript the app had when this answer was requested.
        while next_utterance < len(utterances) and utterances[next_utterance]["created_at"] < action["created_at"]:
            row = utterances[next_utterance]
            utterance_id = str(uuid.uuid4())
            storage.save_utterance(utterance_id, session_id, row["source"], "final", row["text"])
            connection.execute("UPDATE utterances SET created_at = ? WHERE id = ?", (row["created_at"], utterance_id))
            next_utterance += 1
        action_id = str(uuid.uuid4())
        events.clear()
        started = time.perf_counter()
        service.now = lambda at=action["created_at"]: at  # the clock of the recording
        recorded_ids = str(action.get("bank_ids") or "").split()
        if action["action_type"] == "bank_answer" and recorded_ids:
            # An entry I opened myself from the answer bank: shown as written, no model call.
            await service.show_bank_answer(
                session_id, {"action_id": action_id, "entry_id": recorded_ids[0], "text": action["source_text"]}
            )
        else:
            # A draft that I never opened is asked again as a draft: it is not part of the interview.
            draft = action["status"] == "draft"
            await service.request(
                session_id,
                {"action_id": action_id, "action_type": action["action_type"], "text": action["source_text"],
                 "draft": draft, "auto": draft},
            )
            await service.running[action_id]
        # Keep the times of the recording, so "said before" and "said during" mean what they meant then.
        connection.execute("UPDATE actions SET created_at = ? WHERE id = ?", (action["created_at"], action_id))
        connection.commit()
        done = next((event for event in events if event["type"] in ("action.completed", "action.error")), {})
        new_answer = done.get("response") or f"ERROR: {done.get('message')}"
        first = next((event["at"] for event in events if event["type"] == "action.delta"), time.perf_counter())
        results.append(
            {
                "question": action["source_text"],
                "recorded": action["response"],
                "new": new_answer,
                "kind": action["action_type"] + (" (draft)" if action["status"] == "draft" else ""),
                "recorded_ids": " ".join(recorded_ids),
                "new_ids": " ".join(done.get("bank_ids") or []),
                "first_token": first - started,
                "total": time.perf_counter() - started,
            }
        )
        print(
            f"  {number}/{len(actions)}  {len(action['response'].split())} -> {len(new_answer.split())} words"
            f"  [{' '.join(recorded_ids) or '-'}] -> [{' '.join(done.get('bank_ids') or []) or '-'}]"
            f"  first token {first - started:.2f}s  total {time.perf_counter() - started:.2f}s",
            flush=True,
        )
    return results, service, session_id


def report(results: list[dict[str, str]], patterns: list[str]) -> str:
    recorded = [item["recorded"] for item in results if not item["recorded"].startswith(NO_QUESTION)]
    new = [item["new"] for item in results if not item["new"].startswith(NO_QUESTION)]
    lines = [f"Answers: {len(recorded)} recorded, {len(new)} new", ""]
    lines.append(f"{'answers that contain':28s}{'recorded':>10s}{'new':>8s}")
    for pattern in patterns:
        row = [sum(bool(re.search(pattern, answer, re.I)) for answer in group) for group in (recorded, new)]
        lines.append(f"{pattern[:27]:28s}{row[0]:10d}{row[1]:8d}")
    before, after = repeated_terms(recorded), repeated_terms(new)
    top = [term for term, _ in before.most_common(TOP_WORDS)]
    top += [term for term, _ in after.most_common(TOP_WORDS) if term not in top]
    for term in top:
        lines.append(f"{term[:27]:28s}{before[term]:10d}{after[term]:8d}")
    words = [round(sum(len(answer.split()) for answer in group) / max(1, len(group))) for group in (recorded, new)]
    lines.append(f"{'average words per answer':28s}{words[0]:10d}{words[1]:8d}")
    if results:
        first = sorted(item["first_token"] for item in results)
        lines.append(f"{'first token, median seconds':28s}{'':10s}{first[len(first) // 2]:8.2f}")
        lines.append(f"{'first token, slowest':28s}{'':10s}{first[-1]:8.2f}")
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Replay a recorded interview with the current prompts.")
    parser.add_argument("session", nargs="?", default="", help="start of the session id (default: latest with answers)")
    parser.add_argument("--profile", default="", help="name (or part of it) of the interview profile to use")
    parser.add_argument("--count", action="append", default=[], help="regular expression to count in the answers")
    parser.add_argument("--prepared", default="", help="text file with prepared answers for this interview")
    parser.add_argument("--prepared-general", default="", help="text file with prepared answers for every interview")
    parser.add_argument("--summary", action="store_true", help="also write the previous-rounds summary of the replay")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    copy_path = Path(tempfile.mkdtemp()) / "replay.sqlite3"
    shutil.copy(settings.db_path, copy_path)
    storage = Storage(copy_path)
    if args.session:
        row = storage.connection.execute("SELECT id FROM sessions WHERE id LIKE ?", (args.session + "%",)).fetchone()
        source_session = row["id"] if row else ""
    else:
        latest = storage.latest_answered_session()
        source_session = latest["id"] if latest else ""
    if not source_session:
        raise SystemExit("No session with answers was found.")

    if args.profile:
        matches = [item for item in storage.list_interview_profiles() if args.profile.lower() in item["name"].lower()]
        if len(matches) != 1:
            names = ", ".join(item["name"] for item in storage.list_interview_profiles())
            raise SystemExit(f"--profile must match exactly one interview. Available: {names}")
        storage.set_active_interview_profile(matches[0]["id"])
    profile = storage.get_active_interview_profile() or {}
    if args.prepared or args.prepared_general:
        # Saved only in the temporary copy of the database.
        for key, path in (("prepared_answers", args.prepared), ("general_prepared_answers", args.prepared_general)):
            if path:
                profile[key] = Path(path).read_text(encoding="utf-8")
        profile = storage.save_interview_profile(profile)
    print(f"Session {source_session[:8]}, interview profile: {profile.get('name')}")
    results, service, new_session = await replay(storage, source_session)
    table = report(results, args.count)
    print("\n" + table)

    parts = [f"# Replay of session {source_session[:8]}", "", "```", table, "```", ""]
    if args.summary:
        started_at = storage.session_started_at(source_session) or 0.0
        summary = await service.summarize_session(new_session, started_at, profile)
        print("\nPrevious-rounds summary:\n" + summary)
        parts += ["## Previous-rounds summary", "", summary, ""]
    for number, item in enumerate(results, start=1):
        parts += [
            f"## {number}. {item['question']}",
            "",
            f"_{item['kind']}_",
            "",
            f"**Recorded** ({len(item['recorded'].split())} words; bank: {item['recorded_ids'] or 'none'})",
            "",
            item["recorded"],
            "",
            f"**New** ({len(item['new'].split())} words; bank: {item['new_ids'] or 'none'})",
            "",
            item["new"],
            "",
        ]
    OUT_DIR.mkdir(exist_ok=True)
    out_file = OUT_DIR / f"{source_session[:8]}.md"
    out_file.write_text("\n".join(parts), encoding="utf-8")
    print(f"\nWritten: {out_file}")


if __name__ == "__main__":
    asyncio.run(main())
