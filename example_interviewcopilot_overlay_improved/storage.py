from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any


# Keys of the interview types the profile form offers. prompt_builder.py has the text for each.
INTERVIEW_TYPES = {"hr_screening", "hiring_manager", "technical", "executive"}
GENERAL_PREPARED_ANSWERS_KEY = "general_prepared_answers"


class Storage:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.connection = sqlite3.connect(db_path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=MEMORY")
        self.connection.execute("PRAGMA temp_store=MEMORY")
        self._init_schema()

    def _init_schema(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                started_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS utterances (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                source TEXT NOT NULL,
                status TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS interview_notes (
                id TEXT PRIMARY KEY,
                profile_id TEXT NOT NULL,
                text TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'manual',
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS actions (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                action_type TEXT NOT NULL,
                source_text TEXT NOT NULL,
                response TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                completed_at REAL
            );

            CREATE TABLE IF NOT EXISTS interview_profiles (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                target_role TEXT NOT NULL DEFAULT '',
                company_name TEXT NOT NULL DEFAULT '',
                resume_text TEXT NOT NULL DEFAULT '',
                job_description_text TEXT NOT NULL DEFAULT '',
                cover_letter_text TEXT NOT NULL DEFAULT '',
                linkedin_text TEXT NOT NULL DEFAULT '',
                company_info TEXT NOT NULL DEFAULT '',
                recruiter_notes TEXT NOT NULL DEFAULT '',
                personal_notes TEXT NOT NULL DEFAULT '',
                previous_interview_context TEXT NOT NULL DEFAULT '',
                additional_instructions TEXT NOT NULL DEFAULT '',
                response_style TEXT NOT NULL DEFAULT 'Natural',
                interview_type TEXT NOT NULL DEFAULT '',
                extra_facts TEXT NOT NULL DEFAULT '',
                prepared_answers TEXT NOT NULL DEFAULT '',
                archived INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS app_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            -- Prepared answers as separate entries. profile_id '' = shared by every interview.
            CREATE TABLE IF NOT EXISTS answer_bank (
                profile_id TEXT NOT NULL,
                entry_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                title TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT '',
                question TEXT NOT NULL,
                variants TEXT NOT NULL DEFAULT '[]',
                auto_variants TEXT NOT NULL DEFAULT '[]',
                answer TEXT NOT NULL,
                PRIMARY KEY (profile_id, entry_id)
            );
            """
        )
        # Columns added after the first release: databases created before them get the column here.
        existing = {row["name"] for row in self.connection.execute("PRAGMA table_info(interview_profiles)")}
        for column in ("interview_type", "extra_facts", "prepared_answers"):
            if column not in existing:
                self.connection.execute(
                    f"ALTER TABLE interview_profiles ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
        if "bank_ids" not in {row["name"] for row in self.connection.execute("PRAGMA table_info(actions)")}:
            # Ids of the answer bank entries an answer was built from, separated by spaces.
            self.connection.execute("ALTER TABLE actions ADD COLUMN bank_ids TEXT NOT NULL DEFAULT ''")
        self.connection.commit()

    def create_session(self, session_id: str) -> None:
        self.connection.execute(
            "INSERT OR IGNORE INTO sessions (id, started_at) VALUES (?, ?)",
            (session_id, time.time()),
        )
        self.connection.commit()

    def save_utterance(
        self,
        utterance_id: str,
        session_id: str,
        source: str,
        status: str,
        text: str,
    ) -> None:
        self.connection.execute(
            """
            INSERT OR REPLACE INTO utterances
            (id, session_id, source, status, text, created_at)
            VALUES (?, ?, ?, ?, ?, COALESCE((SELECT created_at FROM utterances WHERE id = ?), ?))
            """,
            (utterance_id, session_id, source, status, text, utterance_id, time.time()),
        )
        self.connection.commit()

    def recent_utterances(
        self,
        session_id: str,
        limit: int = 8,
        source: str = "other",
    ) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """
            SELECT * FROM utterances
            WHERE session_id = ? AND source = ? AND status = 'final'
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (session_id, source, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def session_utterances(self, session_id: str, source: str = "other") -> list[dict[str, Any]]:
        """Every final utterance of the session, oldest first."""
        rows = self.connection.execute(
            """
            SELECT * FROM utterances
            WHERE session_id = ? AND source = ? AND status = 'final'
            ORDER BY created_at ASC
            """,
            (session_id, source),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_utterance(self, utterance_id: str, session_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            """
            SELECT * FROM utterances
            WHERE id = ? AND session_id = ?
            """,
            (utterance_id, session_id),
        ).fetchone()
        return dict(row) if row else None

    def update_utterance_text(self, utterance_id: str, session_id: str, text: str) -> bool:
        cursor = self.connection.execute(
            """
            UPDATE utterances
            SET text = ?
            WHERE id = ? AND session_id = ?
            """,
            (text, utterance_id, session_id),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def delete_utterance(self, utterance_id: str, session_id: str) -> bool:
        cursor = self.connection.execute(
            """
            DELETE FROM utterances
            WHERE id = ? AND session_id = ?
            """,
            (utterance_id, session_id),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def add_interview_note(self, profile_id: str, text: str, source: str = "manual") -> dict[str, Any]:
        import uuid

        note = {
            "id": str(uuid.uuid4()),
            "profile_id": profile_id,
            "text": text.strip(),
            "source": source,
            "created_at": time.time(),
        }
        self.connection.execute(
            "INSERT INTO interview_notes (id, profile_id, text, source, created_at) VALUES (?, ?, ?, ?, ?)",
            (note["id"], profile_id, note["text"], source, note["created_at"]),
        )
        self.connection.commit()
        return note

    def list_interview_notes(self, profile_id: str, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """
            SELECT * FROM interview_notes
            WHERE profile_id = ?
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            (profile_id, limit),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def delete_interview_note(self, note_id: str, profile_id: str) -> bool:
        cursor = self.connection.execute(
            "DELETE FROM interview_notes WHERE id = ? AND profile_id = ?",
            (note_id, profile_id),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def interview_notes_text(self, profile_id: str, limit: int = 20) -> str:
        notes = self.list_interview_notes(profile_id, limit=limit)
        return "\n".join(f"- {note['text']}" for note in notes)

    def create_action(
        self,
        action_id: str,
        session_id: str,
        action_type: str,
        source_text: str,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO actions (id, session_id, action_type, source_text, status, created_at)
            VALUES (?, ?, ?, ?, 'running', ?)
            """,
            (action_id, session_id, action_type, source_text, time.time()),
        )
        self.connection.commit()

    def complete_action(
        self, action_id: str, response: str, status: str = "completed", bank_ids: list[str] | None = None
    ) -> None:
        self.connection.execute(
            """
            UPDATE actions
            SET response = ?, status = ?, completed_at = ?, bank_ids = ?
            WHERE id = ?
            """,
            (response, status, time.time(), " ".join(bank_ids or []), action_id),
        )
        self.connection.commit()

    def accept_action(self, action_id: str, session_id: str) -> dict[str, Any] | None:
        """A draft that I opened: from now on it counts as an answer of the interview."""
        cursor = self.connection.execute(
            "UPDATE actions SET status = 'completed' WHERE id = ? AND session_id = ? AND status = 'draft'",
            (action_id, session_id),
        )
        self.connection.commit()
        if not cursor.rowcount:
            return None
        row = self.connection.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone()
        return dict(row) if row else None

    def session_bank_ids(self, session_id: str) -> list[str]:
        """Answer bank entries already given in the session, in the order they were first given."""
        rows = self.connection.execute(
            """
            SELECT bank_ids FROM actions
            WHERE session_id = ? AND status = 'completed' AND bank_ids != ''
            ORDER BY created_at ASC
            """,
            (session_id,),
        ).fetchall()
        return list(dict.fromkeys(entry_id for row in rows for entry_id in row["bank_ids"].split()))

    def delete_action(self, action_id: str, session_id: str) -> bool:
        cursor = self.connection.execute(
            """
            DELETE FROM actions
            WHERE id = ? AND session_id = ?
            """,
            (action_id, session_id),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def session_completed_actions(self, session_id: str) -> list[dict[str, Any]]:
        """Every answer given in the session (no "no question yet" replies), oldest first."""
        rows = self.connection.execute(
            """
            SELECT * FROM actions
            WHERE session_id = ? AND status = 'completed' AND response != ''
              AND response NOT LIKE '(No question yet%'
            ORDER BY created_at ASC
            """,
            (session_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def session_started_at(self, session_id: str) -> float | None:
        row = self.connection.execute("SELECT started_at FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return float(row["started_at"]) if row else None

    def latest_answered_session(self) -> dict[str, Any] | None:
        """The most recent session in which at least one answer was given."""
        row = self.connection.execute(
            """
            SELECT s.id, s.started_at FROM sessions s
            WHERE EXISTS (
                SELECT 1 FROM actions a
                WHERE a.session_id = s.id AND a.status = 'completed' AND a.response != ''
                  AND a.response NOT LIKE '(No question yet%'
            )
            ORDER BY s.started_at DESC
            LIMIT 1
            """
        ).fetchone()
        return dict(row) if row else None

    def answered_sessions(self, limit: int = 20) -> list[dict[str, Any]]:
        """The most recent sessions in which at least one answer was given, newest first.
        Each one has what is needed to recognize it in a list: when it started, how long the
        interviewer spoke, how many answers were given and the first longer thing that was said."""
        rows = self.connection.execute(
            """
            SELECT s.id, s.started_at, COUNT(a.id) AS answers FROM sessions s
            JOIN actions a ON a.session_id = s.id AND a.status = 'completed' AND a.response != ''
                AND a.response NOT LIKE '(No question yet%'
            GROUP BY s.id
            ORDER BY s.started_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        sessions = []
        for row in rows:
            spoken = self.session_utterances(row["id"])
            texts = [" ".join(item["text"].split()) for item in spoken]
            preview = next((text for text in texts if len(text) >= 60), max(texts, key=len, default=""))
            minutes = round((spoken[-1]["created_at"] - spoken[0]["created_at"]) / 60) if spoken else 0
            sessions.append({**dict(row), "minutes": minutes, "preview": preview[:90]})
        return sessions

    def export_session_history(self, session_id: str) -> str:
        utterances = self.connection.execute(
            """
            SELECT text, created_at FROM utterances
            WHERE session_id = ? AND source = 'other' AND status = 'final' AND text != ''
            ORDER BY created_at ASC
            """,
            (session_id,),
        ).fetchall()
        actions = self.connection.execute(
            """
            SELECT source_text, response, completed_at, created_at FROM actions
            WHERE session_id = ? AND status = 'completed' AND response != ''
              AND response NOT LIKE '(No question yet%'
            ORDER BY COALESCE(completed_at, created_at) ASC
            """,
            (session_id,),
        ).fetchall()

        sections = []
        transcript_lines = [f"Q: {self._normalize_export_text(row['text'])}" for row in utterances]
        transcript_lines = [line for line in transcript_lines if line != "Q: "]
        if transcript_lines:
            sections.append("\n".join(["INTERVIEWER TRANSCRIPT", *transcript_lines]))

        answer_lines = []
        for row in actions:
            source_text = self._normalize_export_text(row["source_text"] or "(no source captured)")
            response = self._normalize_export_text(row["response"])
            if response:
                answer_lines.extend([f"Q: {source_text}", f"A: {response}"])
        if answer_lines:
            sections.append("\n".join(["GENERATED ANSWERS", *answer_lines]))

        return "\n\n".join(sections)

    @staticmethod
    def _normalize_export_text(text: str) -> str:
        return " ".join(str(text or "").split())

    def ensure_default_interview_profile(self) -> dict[str, Any]:
        profiles = self.list_interview_profiles(include_archived=True)
        if profiles:
            active = self.get_active_interview_profile()
            if active:
                return active
            self.set_active_interview_profile(profiles[0]["id"])
            return profiles[0]

        profile = self.save_interview_profile(
            {
                "name": "Default Job Interview",
                "target_role": "",
                "company_name": "",
                "resume_text": "",
                "job_description_text": "",
                "cover_letter_text": "",
                "linkedin_text": "",
                "company_info": "",
                "recruiter_notes": "",
                "personal_notes": "",
                "previous_interview_context": "",
                "additional_instructions": "",
                "response_style": "Natural",
                "interview_type": "",
                "extra_facts": "",
                "prepared_answers": "",
                "archived": 0,
            }
        )
        self.set_active_interview_profile(profile["id"])
        return profile

    def list_interview_profiles(self, include_archived: bool = False) -> list[dict[str, Any]]:
        if include_archived:
            rows = self.connection.execute(
                """
                SELECT * FROM interview_profiles
                ORDER BY archived ASC, updated_at DESC
                """
            ).fetchall()
        else:
            rows = self.connection.execute(
                """
                SELECT * FROM interview_profiles
                WHERE archived = 0
                ORDER BY updated_at DESC
                """
            ).fetchall()
        return [self._profile_from_row(row) for row in rows]

    def get_interview_profile(self, profile_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM interview_profiles WHERE id = ?",
            (profile_id,),
        ).fetchone()
        return self._profile_from_row(row) if row else None

    def get_active_interview_profile(self) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT value FROM app_state WHERE key = 'active_interview_profile_id'"
        ).fetchone()
        if row:
            profile = self.get_interview_profile(row["value"])
            if profile and not profile["archived"]:
                return profile
        profiles = self.list_interview_profiles()
        if not profiles:
            return None
        self.set_active_interview_profile(profiles[0]["id"])
        return profiles[0]

    def set_active_interview_profile(self, profile_id: str) -> dict[str, Any] | None:
        profile = self.get_interview_profile(profile_id)
        if not profile or profile["archived"]:
            return None
        self.connection.execute(
            """
            INSERT INTO app_state (key, value)
            VALUES ('active_interview_profile_id', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (profile_id,),
        )
        self.connection.commit()
        return profile

    def save_interview_profile(self, data: dict[str, Any]) -> dict[str, Any]:
        profile_id = str(data.get("id") or "")
        if not profile_id:
            import uuid

            profile_id = str(uuid.uuid4())

        now = time.time()
        existing = self.get_interview_profile(profile_id)
        cleaned = self._clean_profile(data)
        created_at = existing["created_at"] if existing else now
        self.connection.execute(
            """
            INSERT INTO interview_profiles (
                id, name, target_role, company_name, resume_text, job_description_text,
                cover_letter_text, linkedin_text, company_info, recruiter_notes,
                personal_notes, previous_interview_context, additional_instructions,
                response_style, interview_type, extra_facts, prepared_answers, archived, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                target_role = excluded.target_role,
                company_name = excluded.company_name,
                resume_text = excluded.resume_text,
                job_description_text = excluded.job_description_text,
                cover_letter_text = excluded.cover_letter_text,
                linkedin_text = excluded.linkedin_text,
                company_info = excluded.company_info,
                recruiter_notes = excluded.recruiter_notes,
                personal_notes = excluded.personal_notes,
                previous_interview_context = excluded.previous_interview_context,
                additional_instructions = excluded.additional_instructions,
                response_style = excluded.response_style,
                interview_type = excluded.interview_type,
                extra_facts = excluded.extra_facts,
                prepared_answers = excluded.prepared_answers,
                archived = excluded.archived,
                updated_at = excluded.updated_at
            """,
            (
                profile_id,
                cleaned["name"],
                cleaned["target_role"],
                cleaned["company_name"],
                cleaned["resume_text"],
                cleaned["job_description_text"],
                cleaned["cover_letter_text"],
                cleaned["linkedin_text"],
                cleaned["company_info"],
                cleaned["recruiter_notes"],
                cleaned["personal_notes"],
                cleaned["previous_interview_context"],
                cleaned["additional_instructions"],
                cleaned["response_style"],
                cleaned["interview_type"],
                cleaned["extra_facts"],
                cleaned["prepared_answers"],
                int(cleaned["archived"]),
                created_at,
                now,
            ),
        )
        if "general_prepared_answers" in data:
            # Shared by every interview, so it lives outside the profile row.
            self.connection.execute(
                """
                INSERT INTO app_state (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (GENERAL_PREPARED_ANSWERS_KEY, str(data.get("general_prepared_answers") or "").strip()),
            )
        self.connection.commit()
        return self.get_interview_profile(profile_id) or {}

    def duplicate_interview_profile(self, profile_id: str) -> dict[str, Any] | None:
        profile = self.get_interview_profile(profile_id)
        if not profile:
            return None
        copy = dict(profile)
        copy.pop("id", None)
        copy["name"] = f"{profile['name']} copy"
        copy["archived"] = 0
        saved = self.save_interview_profile(copy)
        self.replace_answer_bank(saved["id"], self.answer_bank_entries(profile_id))
        return saved

    def archive_interview_profile(self, profile_id: str) -> dict[str, Any] | None:
        profile = self.get_interview_profile(profile_id)
        if not profile:
            return None
        profile["archived"] = 1
        saved = self.save_interview_profile(profile)
        active = self.get_active_interview_profile()
        if not active or active["id"] == profile_id:
            profiles = self.list_interview_profiles()
            if profiles:
                self.set_active_interview_profile(profiles[0]["id"])
        return saved

    def _clean_profile(self, data: dict[str, Any]) -> dict[str, Any]:
        allowed_styles = {"Natural", "Professional", "Concise", "Expanded"}
        style = str(data.get("response_style") or "Natural").strip()
        if style not in allowed_styles:
            style = "Natural"
        interview_type = str(data.get("interview_type") or "").strip()
        if interview_type not in INTERVIEW_TYPES:
            interview_type = ""
        name = str(data.get("name") or "").strip()
        target_role = str(data.get("target_role") or "").strip()
        company_name = str(data.get("company_name") or "").strip()
        if not name:
            parts = [part for part in [target_role, company_name] if part]
            name = " - ".join(parts) or "Untitled Interview"
        return {
            "name": name,
            "target_role": target_role,
            "company_name": company_name,
            "resume_text": str(data.get("resume_text") or "").strip(),
            "job_description_text": str(data.get("job_description_text") or "").strip(),
            "cover_letter_text": str(data.get("cover_letter_text") or "").strip(),
            "linkedin_text": str(data.get("linkedin_text") or "").strip(),
            "company_info": str(data.get("company_info") or "").strip(),
            "recruiter_notes": str(data.get("recruiter_notes") or "").strip(),
            "personal_notes": str(data.get("personal_notes") or "").strip(),
            "previous_interview_context": str(data.get("previous_interview_context") or "").strip(),
            "additional_instructions": str(data.get("additional_instructions") or "").strip(),
            "response_style": style,
            "interview_type": interview_type,
            "extra_facts": str(data.get("extra_facts") or "").strip(),
            "prepared_answers": str(data.get("prepared_answers") or "").strip(),
            "archived": bool(data.get("archived", False)),
        }

    def _profile_from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["archived"] = bool(data["archived"])
        data["general_prepared_answers"] = self.general_prepared_answers()
        return data

    def general_prepared_answers(self) -> str:
        """Prepared answers that apply to every interview. Each profile also has its own."""
        row = self.connection.execute(
            "SELECT value FROM app_state WHERE key = ?", (GENERAL_PREPARED_ANSWERS_KEY,)
        ).fetchone()
        return row["value"] if row else ""

    # ---- Answer bank: prepared answers as separate entries, shown as they were written.

    def replace_answer_bank(self, profile_id: str, entries: list[dict[str, Any]]) -> None:
        """Replace every entry of one interview (profile_id) or of the shared bank (profile_id '')."""
        self.connection.execute("DELETE FROM answer_bank WHERE profile_id = ?", (profile_id,))
        self.connection.executemany(
            """
            INSERT INTO answer_bank
            (profile_id, entry_id, position, title, category, question, variants, auto_variants, answer)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    profile_id,
                    entry["id"],
                    position,
                    entry["title"],
                    entry.get("category") or "",
                    entry["question"],
                    json.dumps(entry.get("variants") or []),
                    json.dumps(entry.get("auto_variants") or []),
                    entry["answer"],
                )
                for position, entry in enumerate(entries)
            ],
        )
        self.connection.commit()

    def answer_bank_entries(self, profile_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM answer_bank WHERE profile_id = ? ORDER BY position ASC", (profile_id,)
        ).fetchall()
        return [
            {
                "id": row["entry_id"],
                "title": row["title"],
                "category": row["category"],
                "question": row["question"],
                "variants": json.loads(row["variants"] or "[]"),
                # Other wordings of the question, written by the model after the import. Search only.
                "auto_variants": json.loads(row["auto_variants"] or "[]"),
                "answer": row["answer"],
            }
            for row in rows
        ]

    def set_answer_bank_auto_variants(self, profile_id: str, variants: dict[str, list[str]]) -> None:
        self.connection.executemany(
            "UPDATE answer_bank SET auto_variants = ? WHERE profile_id = ? AND entry_id = ?",
            [(json.dumps(values), profile_id, entry_id) for entry_id, values in variants.items()],
        )
        self.connection.commit()

    def answer_bank(self, profile_id: str) -> list[dict[str, Any]]:
        """The entries of this interview, then the shared ones. On the same id, the interview wins."""
        own = self.answer_bank_entries(profile_id) if profile_id else []
        own_ids = {entry["id"] for entry in own}
        return own + [entry for entry in self.answer_bank_entries("") if entry["id"] not in own_ids]

    def answer_bank_counts(self, profile_id: str) -> dict[str, int]:
        count = lambda key: self.connection.execute(  # noqa: E731
            "SELECT COUNT(*) FROM answer_bank WHERE profile_id = ?", (key,)
        ).fetchone()[0]
        return {"profile": count(profile_id) if profile_id else 0, "general": count("")}
