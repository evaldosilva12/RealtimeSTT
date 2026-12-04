"""Measure the local answer bank search on sets of test questions.

Usage (from this folder, with the app's venv):
    python evaluate_bank.py bank.json tests/bank_cases_new.json [more case files]
    python evaluate_bank.py bank.json cases.json --llm      also ask the answer model (real API calls)
    python evaluate_bank.py bank.json cases.json --write-variants tmp/variants.json
                                                            ask the model for other wordings of each question
                                                            (what "Write other wordings" does in the app) and save them
    python evaluate_bank.py bank.json cases.json --variants tmp/variants.json      search with those wordings

A case is {"text": what the interviewer says, "expected": [entry ids], "all": true|false}.
With "all", every expected id must be found; otherwise one is enough. An empty "expected" means
nothing should be offered.

Printed per file:
    found      cases where the expected entries are among everything the search returned
    options    cases where they are among the 4 options the overlay shows
    first      cases where the first option is an expected entry
    clear      cases with no expected entry where nothing was offered
With --llm, the same cases go through the Answer path of the app: "llm" counts the cases where the
model pointed at the expected entries (or, for the empty cases, at none).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
import uuid
from pathlib import Path

from answer_bank import AnswerIndex, pick_options, validate_entries


def load(path: str):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def covered(case: dict, ids: list[str]) -> bool:
    expected = case["expected"]
    return all(item in ids for item in expected) if case.get("all") else any(item in ids for item in expected)


def run_search(index: AnswerIndex, name: str, cases: list[dict], verbose: bool) -> None:
    positives = [case for case in cases if case["expected"]]
    negatives = [case for case in cases if not case["expected"]]
    found = shown = first = clear = 0
    times, option_counts = [], []
    for case in cases:
        started = time.perf_counter()
        groups = index.search(case["text"])
        times.append((time.perf_counter() - started) * 1000)
        everything = [match["id"] for group in groups for match in group["matches"]]
        options = [option["id"] for option in pick_options(groups)]
        if case["expected"]:
            option_counts.append(len(options))
            found += covered(case, everything)
            ok = covered(case, options)
            shown += ok
            first += bool(options) and options[0] in case["expected"]
            if not ok or verbose:
                print(f"  {'ok  ' if ok else 'MISS'} {case['text']!r}\n       want {case['expected']} got {options}")
        else:
            clear += not options
            if options or verbose:
                print(f"  {'ok   ' if not options else 'FALSE'} {case['text']!r} got {options}")
    print(
        f"{name}: found {found}/{len(positives)}, options {shown}/{len(positives)}, first {first}/{len(positives)}, "
        f"clear {clear}/{len(negatives)}, options per case {statistics.mean(option_counts or [0]):.2f}, "
        f"search median {statistics.median(times):.0f} ms, max {max(times):.0f} ms"
    )


async def run_llm(entries: list[dict], name: str, cases: list[dict], profile_name: str) -> None:
    import shutil

    from actions import ActionService
    from config import settings
    from llm_service import LLMService
    from storage import Storage

    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "eval.sqlite3"
        shutil.copy(settings.db_path, copy)
        storage = Storage(copy)
        profile = None
        if profile_name:
            profile = next(
                (item for item in storage.list_interview_profiles() if profile_name.lower() in item["name"].lower()), None
            )
            if not profile:
                raise SystemExit(f"No interview profile has '{profile_name}' in its name.")
        else:
            # A bare interview, so a resume of another interview does not argue with the bank.
            profile = storage.save_interview_profile({"name": "Answer bank evaluation"})
        storage.set_active_interview_profile(profile["id"])
        storage.replace_answer_bank(profile["id"], entries)
        print(f"  profile: {profile['name']}")

        events: list[dict] = []

        async def emit(event: dict) -> None:
            events.append({**event, "at": time.perf_counter()})

        service = ActionService(storage, LLMService(), emit)
        await asyncio.to_thread(service.bank_index)
        positives = [case for case in cases if case["expected"]]
        negatives = [case for case in cases if not case["expected"]]
        good = clear = verbatim = 0
        first_times, total_times = [], []
        for case in cases:
            session_id = str(uuid.uuid4())  # each case is its own interview: no "already said" effect
            storage.create_session(session_id)
            action_id = str(uuid.uuid4())
            started = time.perf_counter()
            await service.request(session_id, {"action_type": "answer_last_n", "action_id": action_id, "text": case["text"], "count": 1})
            while action_id in service.running:
                await asyncio.sleep(0.02)
            mine = [event for event in events if event.get("action_id") == action_id]
            done = next((event for event in mine if event["type"] == "action.completed"), None)
            if not done:
                error = next((event.get("message") for event in mine if event["type"] == "action.error"), "no result")
                print(f"  ERROR {case['text']!r}: {error}")
                continue
            ids = done.get("bank_ids") or []
            delta = next((event for event in mine if event["type"] == "action.delta"), None)
            first_times.append(((delta or done)["at"] - started) * 1000)
            total_times.append((done["at"] - started) * 1000)
            if case["expected"]:
                ok = covered(case, ids)
                good += ok
                by_id = {entry["id"]: entry for entry in entries}
                verbatim += ok and all(by_id[item]["answer"] in done["response"] for item in ids)
                if not ok:
                    print(f"  MISS {case['text']!r}\n       want {case['expected']} got {ids}: {done['response'][:90]!r}")
            else:
                ok = not ids
                clear += ok
                if not ok:
                    print(f"  FALSE {case['text']!r} got {ids}")
        if first_times:
            print(
                f"{name} llm: {good}/{len(positives)} expected entries used ({verbatim} word for word), "
                f"clear {clear}/{len(negatives)}, first text median {statistics.median(first_times):.0f} ms, "
                f"whole answer median {statistics.median(total_times):.0f} ms, max {max(total_times):.0f} ms"
            )
        storage.connection.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("bank")
    parser.add_argument("cases", nargs="+")
    parser.add_argument("--llm", action="store_true")
    parser.add_argument("--profile", default="", help="interview profile to use with --llm (part of its name). Default: an empty interview")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--variants", default="", help="JSON file {entry id: [other wordings]} to search with")
    parser.add_argument("--write-variants", default="", help="write that file with the model, then use it")
    args = parser.parse_args()

    entries = validate_entries(load(args.bank))
    if args.write_variants:
        from actions import ActionService
        from llm_service import LLMService

        started = time.perf_counter()
        variants = asyncio.run(ActionService(None, LLMService(), None).generate_bank_variants(entries))
        Path(args.write_variants).parent.mkdir(parents=True, exist_ok=True)
        Path(args.write_variants).write_text(json.dumps(variants, indent=1), encoding="utf-8")
        print(f"wordings written for {len(variants)}/{len(entries)} entries in {time.perf_counter() - started:.0f} s")
        args.variants = args.write_variants
    if args.variants:
        variants = load(args.variants)
        for entry in entries:
            entry["auto_variants"] = variants.get(entry["id"], [])
    started = time.perf_counter()
    index = AnswerIndex(entries)
    print(f"{len(entries)} entries indexed in {time.perf_counter() - started:.1f} s, semantic search: {'on' if index.semantic else 'OFF (word overlap only)'}")
    for path in args.cases:
        cases = load(path)
        run_search(index, Path(path).stem, cases, args.verbose)
        if args.llm:
            asyncio.run(run_llm(entries, Path(path).stem, cases, args.profile))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
