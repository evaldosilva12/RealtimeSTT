import { sendJson } from "./socket.js";
import { markAnswered, newestUtterances, releaseAnswerMark, utterancesSinceLastAnswer } from "./state.js";

// Shared by the control window and the overlay.

export function sendAction(actionType, options = {}) {
    const actionId = crypto.randomUUID();
    sendJson({
        type: "action.request",
        action_id: actionId,
        action_type: actionType,
        ...options,
    });
    return actionId;
}

// "Answer" covers everything the interviewer said since the last answer was requested,
// so older, already answered speech does not leak into the new request.
// If nothing new arrived, the latest speech is answered again.
export function requestAnswer({ quick = false, onlyNew = false, auto = false } = {}) {
    let items = utterancesSinceLastAnswer(quick ? 3 : 6);
    if (!items.length && onlyNew) {
        return null;
    }
    if (!items.length) {
        items = newestUtterances(quick ? 1 : 4);
    }
    if (!items.length) {
        return null;
    }
    const options = { count: items.length, text: items.map((item) => item.text).join(" ") };
    if (quick) {
        options.response_mode = "quick";
    }
    if (auto) {
        options.auto = true;
    }
    const actionId = sendAction("answer_last_n", options);
    markAnswered(actionId, items);
    return actionId;
}

// Click on one specific transcript card.
export function requestAnswerFor(item) {
    const actionId = sendAction("answer_as_me", { text: item.text, utterance_id: item.utterance_id });
    markAnswered(actionId, [item]);
    return actionId;
}

export function isNoQuestion(text) {
    return /^\(No q/.test(String(text || "").trim());
}

// Call when an action ends. A "no question" reply or a failure gives the speech back to the next Answer.
export function answerFinished(actionId, text, failed = false) {
    if (failed || /^\(No question yet/.test(String(text || "").trim())) {
        releaseAnswerMark(actionId);
    }
}
