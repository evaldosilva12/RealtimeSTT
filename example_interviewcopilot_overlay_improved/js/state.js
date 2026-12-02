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

export function markAnswered(actionId, items) {
    const newest = Math.max(state.answeredUpTo, ...items.map((item) => item.created_at));
    state.answerMarks.set(actionId, { previous: state.answeredUpTo, set: newest });
    state.answeredUpTo = newest;
}

export function releaseAnswerMark(actionId) {
    const mark = state.answerMarks.get(actionId);
    state.answerMarks.delete(actionId);
    if (mark && state.answeredUpTo === mark.set) {
        state.answeredUpTo = mark.previous;
    }
}
