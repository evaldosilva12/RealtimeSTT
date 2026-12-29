"""Answer bank: prepared answers kept as separate entries and found by what the interviewer says.

Two uses:
- AnswerIndex.search() runs locally on every transcript update and returns the entries that fit,
  so the overlay can offer them at once. Opening one shows the stored text, with no model call.
- MarkerStream lets the answer model point at an entry with [[entry-id]] in place of writing the
  answer again. The marker is replaced by the stored text, word for word.

The search is a cheap first guess (a small local embedding model plus word overlap). It can miss a
reworded question or offer a wrong entry. The Answer button, which asks the model, is the safe path.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from pathlib import Path
from typing import Any

import numpy as np


MODEL_DIR = Path(os.getenv("ANSWER_BANK_MODEL_DIR") or Path(__file__).resolve().parent / "models" / "all-MiniLM-L6-v2")
SEMANTIC_MIN_SCORE = 0.58  # cosine similarity; not a probability
SEMANTIC_MIN_WORDS = 3
SEMANTIC_PER_PART = 3
LEXICAL_MIN_SCORE = 0.6
MAX_PARTS = 8
MAX_QUERY_CHARS = 1200
# Long speech often comes without punctuation, as one piece of 100 words or more. Such a piece is
# searched as overlapping windows: in 100 words, the words of almost any prepared question turn up
# somewhere, and the embedding model reads only the start of a long text.
WINDOW_WORDS = 24
WINDOW_STEP = 12
WHOLE_MAX_WORDS = 40  # longer speech is not searched as a whole, for the same reason

log = logging.getLogger("interview_copilot.bank")


# ---- Import

def validate_entries(data: Any) -> list[dict[str, Any]]:
    """Check an imported list and return clean entries. Raises ValueError with a readable message."""
    if not isinstance(data, list) or not data:
        raise ValueError("The file must hold a non-empty JSON list of questions.")
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for number, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Entry {number}: must be an object with question and answer.")
        question = item.get("question")
        answer = item.get("answer")
        if not isinstance(question, str) or not question.strip() or not isinstance(answer, str) or not answer.strip():
            raise ValueError(f"Entry {number}: question and answer are required.")
        variants = item.get("variants") or []
        if not isinstance(variants, list) or not all(isinstance(value, str) for value in variants):
            raise ValueError(f"Entry {number}: variants must be a list of texts.")
        entry_id = item.get("id") if item.get("id") is not None else f"item-{number}"
        if not isinstance(entry_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", entry_id.strip()):
            raise ValueError(f"Entry {number}: id must use only letters, digits, '-', '_' and '.'.")
        entry_id = entry_id.strip()
        if entry_id in seen:
            raise ValueError(f"Entry {number}: id '{entry_id}' is repeated.")
        seen.add(entry_id)
        title = item.get("title")
        category = item.get("category")
        entries.append(
            {
                "id": entry_id,
                "title": title.strip() if isinstance(title, str) and title.strip() else question.strip(),
                "category": category.strip() if isinstance(category, str) else "",
                "question": question.strip(),
                "variants": [value.strip() for value in variants if value.strip()],
                "auto_variants": [],
                "answer": answer.strip(),
            }
        )
    return entries


# ---- Text helpers

_DIGIT_WORDS = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}
_DIGIT_RUN = re.compile(
    r"\b(?:%s)(?:[\s-]+(?:%s))+\b" % ("|".join(_DIGIT_WORDS), "|".join(_DIGIT_WORDS)), re.IGNORECASE
)
_PART_SPLIT = re.compile(
    r"(?:[.?!;]+|\b(?:and then|also)\b|\band\s+(?=(?:why|how|what|when|where|can|could|do|did|would)\b))",
    re.IGNORECASE,
)


def normalize_speech(text: str) -> str:
    """Speech recognition writes a number said digit by digit as words ("nine oh eight"): make it 908."""
    def digits(match: re.Match[str]) -> str:
        return "".join(_DIGIT_WORDS[word.lower()] for word in re.split(r"[\s-]+", match.group(0)))

    return _DIGIT_RUN.sub(digits, re.sub(r"\s+", " ", str(text or "")).strip())


def split_parts(text: str) -> list[str]:
    """Pieces of a stretch of speech, in spoken order. A guess from punctuation and connectives:
    a piece is not always one question."""
    return [part.strip() for part in _PART_SPLIT.split(text) if part and part.strip()]


def split_windows(part: str) -> list[str]:
    """A long piece as overlapping windows of WINDOW_WORDS words. They are counted from the start,
    so the windows of a speech that is still going on stay the same and only the last one grows."""
    words = part.split()
    if len(words) <= WINDOW_WORDS + WINDOW_STEP // 2:
        return [part]
    starts = range(0, max(1, len(words) - WINDOW_STEP), WINDOW_STEP)
    return [" ".join(words[start : start + WINDOW_WORDS]) for start in starts]


def recent_speech(text: str) -> str:
    """The end of a long speech, at most MAX_QUERY_CHARS. Words are dropped from the start
    WINDOW_STEP at a time, so the pieces do not shift with every new word."""
    if len(text) <= MAX_QUERY_CHARS:
        return text
    words = text.split()
    drop = 0
    while drop < len(words) and len(" ".join(words[drop:])) > MAX_QUERY_CHARS:
        drop += WINDOW_STEP
    return " ".join(words[drop:])


# ---- Word overlap (needs evidence from the prepared question or its variants)

_STOP = set(
    "a an and are as at be been but by can could did do does for from had has have how i in is it me my of on or our "
    "please tell that the their them there these they this to us was we were what when where which who why will with "
    "would you your about more little bit".split()
)
# Words that fill spoken English ("like, you know, I mean"). A prepared question such as "What would
# you like to know?" must not be found in every speech that has "like" and "know" somewhere in it.
_STOP |= set(
    "like know just really kind mean thing things yeah right going got get lot well so okay actually stuff think "
    "want need not much any into through let say see re ve also very some one way go good look".split()
)


def _tokens(text: str) -> list[str]:
    words = []
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if word == "left":
            word = "leav"
        elif word in ("attract", "attracted", "interested", "interest"):
            word = "interest"
        elif len(word) > 4:
            word = re.sub(r"(?:ing|ed|es|s|e)$", "", word)
        words.append(word)
    return words


_STOP_TOKENS = {token for word in _STOP for token in _tokens(word)}


def _phrases(entry: dict[str, Any]) -> list[str]:
    """Every wording of the question: mine, then the ones the model wrote after the import."""
    return list(dict.fromkeys([entry["question"], *entry["variants"], *entry.get("auto_variants", [])]))


def _is_content(token: str) -> bool:
    return len(token) > 1 and token not in _STOP_TOKENS


class _LexicalIndex:
    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.phrases: list[tuple[str, list[str], list[str]]] = []
        for entry in entries:
            for phrase in _phrases(entry):
                target = _tokens(phrase)
                content = list(dict.fromkeys(token for token in target if _is_content(token)))
                if content:
                    self.phrases.append((entry["id"], target, content))

    def search(self, text: str) -> list[tuple[str, float]]:
        candidate = _tokens(text)
        if not candidate:
            return []
        words = set(candidate)
        pairs = set(zip(candidate, candidate[1:]))
        best: dict[str, float] = {}
        for entry_id, target, content in self.phrases:
            matched = [token for token in content if token in words]
            if not matched:
                continue
            phrase_evidence = any(
                (_is_content(first) or _is_content(second)) and (first, second) in pairs
                for first, second in zip(target, target[1:])
            )
            coverage = len(matched) / len(content)
            # One shared word is not enough, unless it comes inside a shared phrase ("about yourself")
            # that covers nearly all of the prepared question.
            if len(matched) < 2 and not (phrase_evidence and coverage >= 0.8):
                continue
            score = coverage + (0.2 if phrase_evidence else 0.0)
            if score >= LEXICAL_MIN_SCORE and score > best.get(entry_id, 0.0):
                best[entry_id] = score
        return sorted(best.items(), key=lambda item: -item[1])


# ---- Local embeddings (all-MiniLM-L6-v2, quantized ONNX, CPU)

class Embedder:
    """Sentence embeddings with onnxruntime. Loaded on first use; `available` is False when the
    model files or the libraries are missing, and the search then uses word overlap only."""

    def __init__(self, model_dir: Path = MODEL_DIR) -> None:
        self.model_dir = Path(model_dir)
        self._lock = threading.Lock()
        self._session = None
        self._tokenizer = None
        self._input_names: list[str] = []
        self.error = ""

    @property
    def available(self) -> bool:
        return self._load()

    def _load(self) -> bool:
        if self._session is not None:
            return True
        if self.error:
            return False
        with self._lock:
            if self._session is not None:
                return True
            try:
                import onnxruntime
                from tokenizers import Tokenizer

                tokenizer = Tokenizer.from_file(str(self.model_dir / "tokenizer.json"))
                tokenizer.enable_truncation(max_length=96)
                tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
                options = onnxruntime.SessionOptions()
                options.intra_op_num_threads = 2  # leave the CPU to speech recognition
                options.inter_op_num_threads = 1
                session = onnxruntime.InferenceSession(
                    str(self.model_dir / "model_quantized.onnx"), options, providers=["CPUExecutionProvider"]
                )
                self._input_names = [item.name for item in session.get_inputs()]
                self._tokenizer = tokenizer
                self._session = session
            except Exception as exc:  # missing files, missing library, blocked DLL
                self.error = str(exc)
                log.warning("Answer bank: local embedding model not available (%s). Using word overlap only.", exc)
                return False
        return True

    def embed(self, texts: list[str]) -> np.ndarray:
        """One L2-normalized row per text."""
        if not texts:
            return np.zeros((0, 384), dtype=np.float32)
        if not self._load():
            raise RuntimeError(self.error)
        rows = []
        for start in range(0, len(texts), 16):
            encoded = self._tokenizer.encode_batch(texts[start : start + 16])
            mask = np.array([item.attention_mask for item in encoded], dtype=np.int64)
            feeds = {
                "input_ids": np.array([item.ids for item in encoded], dtype=np.int64),
                "attention_mask": mask,
                "token_type_ids": np.array([item.type_ids for item in encoded], dtype=np.int64),
            }
            with self._lock:
                hidden = self._session.run(None, {name: feeds[name] for name in self._input_names})[0]
            weights = mask[..., None].astype(np.float32)
            pooled = (hidden * weights).sum(axis=1) / np.maximum(weights.sum(axis=1), 1e-9)
            rows.append(pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-9))
        return np.vstack(rows).astype(np.float32)


_shared_embedder: Embedder | None = None


def shared_embedder() -> Embedder:
    global _shared_embedder
    if _shared_embedder is None:
        _shared_embedder = Embedder()
    return _shared_embedder


# ---- Search

class AnswerIndex:
    """Search over one set of entries. Build it off the event loop: it embeds every question."""

    def __init__(self, entries: list[dict[str, Any]], embedder: Embedder | None = None) -> None:
        self.entries = entries
        self.by_id = {entry["id"]: entry for entry in entries}
        self._order = {entry["id"]: position for position, entry in enumerate(entries)}
        self._lexical = _LexicalIndex(entries)
        self._embedder = embedder if embedder is not None else shared_embedder()
        self._vectors: np.ndarray | None = None
        self._vector_ids: list[str] = []
        if entries and self._embedder.available:
            phrases = [(entry["id"], phrase) for entry in entries for phrase in _phrases(entry)]
            self._vector_ids = [entry_id for entry_id, _ in phrases]
            self._vectors = self._embedder.embed([phrase for _, phrase in phrases])

    @property
    def semantic(self) -> bool:
        return self._vectors is not None

    def __len__(self) -> int:
        return len(self.entries)

    def nearest(self, text: str, limit: int) -> list[str]:
        """The `limit` closest entry ids, whatever their score: context for the answer model."""
        groups = self.search(text)
        ids = [option["id"] for option in pick_options(groups, limit)]
        clean = recent_speech(normalize_speech(text))
        if len(ids) < limit and clean and self._vectors is not None:
            scores = (self._embedder.embed([clean]) @ self._vectors.T)[0]
            for position in np.argsort(-scores):
                entry_id = self._vector_ids[position]
                if entry_id not in ids:
                    ids.append(entry_id)
                if len(ids) >= limit:
                    break
        return ids[:limit]

    def search(self, text: str) -> list[dict[str, Any]]:
        """Entries that fit a stretch of speech, grouped by the piece they fit, in spoken order.

        Each group is {"text": piece, "matches": [{"id", "score", "via"}, ...]}, best match first.
        Entries that only fit the speech taken as a whole come in a last group.
        """
        clean = recent_speech(normalize_speech(text))
        if not clean or not self.entries:
            return []
        parts = [window for part in split_parts(clean) for window in split_windows(part)][-MAX_PARTS:]
        queries = list(parts)
        if (len(parts) != 1 or parts[0] != clean) and len(clean.split()) <= WHOLE_MAX_WORDS:
            queries.append(clean)

        semantic: list[list[tuple[str, float]]] = [[] for _ in queries]
        if self._vectors is not None:
            wanted = [index for index, query in enumerate(queries) if len(query.split()) >= SEMANTIC_MIN_WORDS]
            if wanted:
                scores = self._embedder.embed([queries[index] for index in wanted]) @ self._vectors.T
                for row, index in zip(scores, wanted):
                    best: dict[str, float] = {}
                    for entry_id, score in zip(self._vector_ids, row):
                        if score >= SEMANTIC_MIN_SCORE and score > best.get(entry_id, -1.0):
                            best[entry_id] = float(score)
                    semantic[index] = sorted(best.items(), key=lambda item: -item[1])[:SEMANTIC_PER_PART]

        groups: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, query in enumerate(queries):
            whole = index >= len(parts)
            matches: dict[str, dict[str, Any]] = {}
            for entry_id, score in semantic[index]:
                matches[entry_id] = {"id": entry_id, "score": round(score, 3), "via": "semantic"}
            for entry_id, score in self._lexical.search(query):
                if entry_id in matches:
                    matches[entry_id]["via"] = "both"
                else:
                    matches[entry_id] = {"id": entry_id, "score": round(min(score, 1.0) * 0.75, 3), "via": "words"}
            ranked = sorted(
                matches.values(),
                key=lambda match: (match["via"] != "both", -match["score"], self._order[match["id"]]),
            )
            if whole:
                ranked = [match for match in ranked if match["id"] not in seen]
            seen.update(match["id"] for match in ranked)
            if ranked or not whole:
                groups.append({"text": query, "matches": ranked})
        return groups


def pick_options(groups: list[dict[str, Any]], limit: int = 4) -> list[dict[str, Any]]:
    """Options to offer, at most `limit`: the best match of each piece first (in spoken order),
    then the second best of each piece, and so on. Each option carries the piece it was found for."""
    options: list[dict[str, Any]] = []
    seen: set[str] = set()
    depth = max((len(group["matches"]) for group in groups), default=0)
    for rank in range(depth):
        for group in groups:
            if rank < len(group["matches"]):
                match = group["matches"][rank]
                if match["id"] not in seen:
                    seen.add(match["id"])
                    options.append({**match, "part": group["text"]})
    return options[:limit]


class OptionFilter:
    """Holds back options that only flash by while the interviewer is still talking.

    The search runs again on every transcript update, and the live transcript keeps changing, so a
    weak match often shows up for one or two updates and is gone. A strong match is passed on at
    once. A weak one is passed on when the search kept finding it for CONFIRM_SECONDS, or when the
    speech ended.
    """

    CONFIRM_SECONDS = 2.5
    STRONG_SCORE = 0.75  # or found by meaning and by words together

    def __init__(self) -> None:
        self.utterance_id = ""
        self.first_seen: dict[str, float] = {}
        self.confirmed: set[str] = set()

    def is_strong(self, option: dict[str, Any]) -> bool:
        return option.get("via") == "both" or option.get("score", 0.0) >= self.STRONG_SCORE

    def filter(self, utterance_id: str, options: list[dict[str, Any]], final: bool, now: float) -> list[dict[str, Any]]:
        if utterance_id != self.utterance_id:
            self.utterance_id = utterance_id
            self.first_seen = {}
            self.confirmed = set()
        self.first_seen = {option["id"]: self.first_seen.get(option["id"], now) for option in options}
        for option in options:
            # The overlay shows only the strong ones while the model picks the answers (Auto).
            option["strong"] = strong = self.is_strong(option)
            if final or strong or now - self.first_seen[option["id"]] >= self.CONFIRM_SECONDS:
                self.confirmed.add(option["id"])
        # Once shown, an option is not taken back for a short gap in the search results.
        return [option for option in options if option["id"] in self.confirmed]


def shared_words(text: str, answer: str) -> float:
    """How much of `text` is made of the words of `answer`: 0.0 to 1.0. High when `text` retells it."""
    def words(value: str) -> set[str]:
        found = re.findall(r"[a-z0-9]{4,}", value.lower())
        return {word[:-1] if word.endswith("s") and len(word) > 4 else word for word in found}

    mine = words(text)
    return len(mine & words(answer)) / len(mine) if mine else 0.0


# Negative contractions that turn the sentence around when they are read aloud a little wrong:
# "wouldn't" comes out as "want", "can't" as "can", "won't" as "want", "weren't" as "were".
# "don't", "isn't", "didn't" and the like are easy to say and stay as written.
_RISKY_NEGATIVES = {
    "wouldn't": "would not", "couldn't": "could not", "shouldn't": "should not",
    "can't": "cannot", "won't": "will not", "weren't": "were not", "mustn't": "must not",
}
_RISKY_NEGATIVE = re.compile(r"\b(" + "|".join(word[:-3] for word in _RISKY_NEGATIVES) + r")n['’]t\b", re.IGNORECASE)


def plain_negatives(text: str) -> str:
    """Write the risky negative contractions in full ("I wouldn't" -> "I would not")."""
    def full(match: re.Match[str]) -> str:
        words = _RISKY_NEGATIVES[match.group(0).lower().replace("’", "'")]
        return words.capitalize() if match.group(0)[0].isupper() else words

    return _RISKY_NEGATIVE.sub(full, text)


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+|\n+", text) if part.strip()]


def repeated_sentences(answers: list[str]) -> list[str]:
    """Sentences of a later answer that say what an earlier answer of the list already says.
    Used when two or three entries are given together: the same fact should be said once."""
    repeated: list[str] = []
    for index, answer in enumerate(answers[1:], start=1):
        earlier = "\n".join(answers[:index])
        for sentence in _sentences(answer):
            if len(re.findall(r"[a-z0-9]{4,}", sentence.lower())) < REPEATED_MIN_WORDS:
                continue
            if shared_words(sentence, earlier) >= REPEATED_MIN_SHARED:
                repeated.append(sentence)
    return repeated


REPEATED_MIN_WORDS = 3  # words of four letters or more; shorter sentences say too little to compare
REPEATED_MIN_SHARED = 0.8


def without_repeated(answers: list[str]) -> str:
    """The answers one after the other, as written, without the sentences of a later answer
    that repeat an earlier one."""
    repeated = set(repeated_sentences(answers))
    parts = [answers[0].strip()] if answers else []
    for answer in answers[1:]:
        paragraphs = []
        for paragraph in re.split(r"\n\s*\n", answer.strip()):
            kept = [sentence for sentence in _sentences(paragraph) if sentence not in repeated]
            if kept:
                paragraphs.append(" ".join(kept))
        if paragraphs:
            parts.append("\n\n".join(paragraphs))
    return "\n\n".join(parts)


def needs_merge(answers: list[str], max_words: int) -> bool:
    """Whether entries given together should be merged into one answer: together they are
    longer than this interview allows, or one repeats what another says."""
    if len(answers) < 2:
        return False
    return sum(len(answer.split()) for answer in answers) > max_words or bool(repeated_sentences(answers))


def only_markers(text: str) -> bool:
    """True while streamed model text is nothing but markers (the last one may still be open)."""
    rest = MARKER.sub("", text).strip()
    return not rest or bool(re.fullmatch(r"\[(\[[A-Za-z0-9_.\s-]*\]?)?", rest))


# ---- [[entry-id]] markers in model output

MARKER = re.compile(r"\[\[\s*([A-Za-z0-9][A-Za-z0-9_.-]*)\s*\]\]")


def expand_markers(text: str, by_id: dict[str, dict[str, Any]]) -> tuple[str, list[str]]:
    """Replace every [[entry-id]] with the stored answer. Returns (text, ids used, in order).
    A marker with an unknown id is removed."""
    used: list[str] = []

    def replace(match: re.Match[str]) -> str:
        entry = by_id.get(match.group(1))
        if not entry:
            return ""
        if entry["id"] not in used:
            used.append(entry["id"])
        return "\n\n" + entry["answer"] + "\n\n"

    expanded = MARKER.sub(replace, text)
    expanded = re.sub(r"[ \t]+\n", "\n", expanded)
    expanded = re.sub(r"\n{3,}", "\n\n", expanded).strip()
    return expanded, used


class MarkerStream:
    """Turns streamed model text into streamed display text with the markers already replaced.

    Text is held back while a marker may still be open ("[" or "[[some-id" at the end), so a
    marker never reaches the screen half written.
    """

    def __init__(self, by_id: dict[str, dict[str, Any]]) -> None:
        self.by_id = by_id
        self.raw = ""
        self.shown = ""

    def feed(self, delta: str) -> str:
        """Add model text; returns the new display text to send (may be empty)."""
        self.raw += delta
        safe = self.raw
        open_at = safe.rfind("[[")
        if open_at >= 0 and "]]" not in safe[open_at:]:
            safe = safe[:open_at]
        elif safe.endswith("["):
            safe = safe[:-1]
        elif safe.endswith("]") and not safe.endswith("]]") and "[[" in safe:
            last_open = safe.rfind("[[")
            if "]]" not in safe[last_open:]:
                safe = safe[:last_open]
        display, _ = expand_markers(safe, self.by_id)
        if not display.startswith(self.shown):
            # Trailing blank lines were trimmed differently: resend from the common start.
            return ""
        delta_out = display[len(self.shown):]
        self.shown = display
        return delta_out

    def finish(self) -> tuple[str, list[str]]:
        """Final display text and the ids used."""
        return expand_markers(self.raw, self.by_id)
