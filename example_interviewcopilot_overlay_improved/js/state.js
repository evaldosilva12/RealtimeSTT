export const state = {
    socket: null,
    sessionId: null,
    connected: false,
    utterances: new Map(),
    responses: new Map(),
    profiles: [],
    activeProfile: null,
    openaiSetup: "not_configured",
    notes: [],
    answeredUpTo: 0,
    answerMarks: new Map(),
};

export function newestUtterances(count = 4) {
    return [...state.utterances.values()]
        .filter((item) => item.status === "final" && item.source === "other")
        .sort((a, b) => b.created_at - a.created_at)
        .slice(0, count)
        .reverse();
}

// Final interviewer speech that arrived after the last answer was requested, oldest first.
export function utterancesSinceLastAnswer(maxCount = 6) {
    return [...state.utterances.values()]
        .filter((item) => item.status === "final" && item.source === "other" && item.created_at > state.answeredUpTo)
        .sort((a, b) => a.created_at - b.created_at)
        .slice(-maxCount);
}

// One stored utterance is shown as several cards ("<id>-0", "<id>-1", ...).
// A merge request therefore also carries the full text each stored utterance must have afterwards,
// so the cards that are not part of the merge are not lost on the server.
export function buildMergeRequest(item, previousItem) {
    const clean = (text) => text.replace(/\s+/g, " ").trim();
    const baseId = (id) => id.replace(/-\d+$/, "");
    const mergedText = clean(`${previousItem.text} ${item.text}`);
    const rowText = (base) => clean(
        [...state.utterances.values()]
            .filter((entry) => baseId(entry.utterance_id) === base && entry.utterance_id !== previousItem.utterance_id)
            .sort((a, b) => a.created_at - b.created_at)
            .map((entry) => (entry.utterance_id === item.utterance_id ? mergedText : entry.text))
            .join(" "),
    );
    const currentBase = baseId(item.utterance_id);
    const previousBase = baseId(previousItem.utterance_id);
    return {
        type: "transcript.merge_previous",
        utterance_id: item.utterance_id,
        previous_utterance_id: previousItem.utterance_id,
        merged_text: mergedText,
        current_row_text: rowText(currentBase),
        previous_row_text: previousBase === currentBase ? "" : rowText(previousBase),
    };
}

// What the interviewer said after `asked`, the text an answer was requested for while they were
// still talking. `finalText` is the final transcript of that same speech. Returns "" when nothing
// worth an answer came after it, or when the two texts cannot be lined up.
// The live and the final transcript come from different models, so the last words of `asked` may
// differ: up to three of them are skipped, and the words that follow them in the final text are then
// not counted as new.
const HEARD_AFTER_MIN_WORDS = 4;

export function heardAfter(asked, finalText) {
    const key = (word) => word.toLowerCase().replace(/[^a-z0-9]/g, "");
    const askedKeys = String(asked || "").split(/\s+/).map(key).filter(Boolean);
    const finalWords = String(finalText || "").split(/\s+/).filter((word) => key(word));
    const finalKeys = finalWords.map(key);
    for (let skipped = 0; skipped <= 3; skipped += 1) {
        const end = askedKeys.length - skipped;
        for (let size = Math.min(6, end); size >= 3; size -= 1) {
            const needle = askedKeys.slice(end - size, end).join(" ");
            for (let start = finalKeys.length - size; start >= 0; start -= 1) {
                if (finalKeys.slice(start, start + size).join(" ") === needle) {
                    const rest = finalWords.slice(start + size);
                    return rest.length >= HEARD_AFTER_MIN_WORDS + skipped ? rest.join(" ") : "";
                }
            }
        }
    }
    return "";
}

export function markAnswered(actionId, items) {
    return markAnsweredUpTo(actionId, Math.max(...items.map((item) => item.created_at)));
}

// Also used for answers requested in the other window, so both windows agree on what is already answered.
export function markAnsweredUpTo(actionId, createdAt) {
    const upTo = Number(createdAt);
    if (!actionId || !Number.isFinite(upTo) || state.answerMarks.has(actionId)) {
        return state.answeredUpTo;
    }
    const newest = Math.max(state.answeredUpTo, upTo);
    state.answerMarks.set(actionId, { previous: state.answeredUpTo, set: newest });
    state.answeredUpTo = newest;
    return newest;
}

export function releaseAnswerMark(actionId) {
    const mark = state.answerMarks.get(actionId);
    state.answerMarks.delete(actionId);
    if (mark && state.answeredUpTo === mark.set) {
        state.answeredUpTo = mark.previous;
    }
}
