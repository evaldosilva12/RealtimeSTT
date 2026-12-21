import { sendJson } from "./socket.js";
import {
    markAnswered,
    markAnsweredUpTo,
    newestUtterances,
    releaseAnswerMark,
    utterancesSinceLastAnswer,
} from "./state.js";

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
// With `draft`, the answer is written ahead and offered as a button: the speech does not count as
// answered until the draft is opened.
export function requestAnswer({ quick = false, onlyNew = false, auto = false, draft = false } = {}) {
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
    if (draft) {
        return sendAction("answer_last_n", { ...options, draft: true });
    }
    return sendAnswer("answer_last_n", options, items);
}

// Click on one specific transcript card.
export function requestAnswerFor(item) {
    return sendAnswer("answer_as_me", { text: item.text, utterance_id: item.utterance_id }, [item]);
}

// The request carries how far the transcript is now answered. The server sends it back to every
// window in "action.requested", so the other window does not answer the same speech again.
function sendAnswer(actionType, options, items) {
    const actionId = crypto.randomUUID();
    const answeredUpTo = markAnswered(actionId, items);
    sendJson({
        type: "action.request",
        action_id: actionId,
        action_type: actionType,
        ...options,
        answered_up_to: answeredUpTo,
    });
    return actionId;
}

// Call for every action event: picks up answers that were requested in the other window.
export function syncAnswerMark(event) {
    if ((event.type === "action.requested" || event.type === "action.accepted") && event.answered_up_to) {
        markAnsweredUpTo(event.action_id, event.answered_up_to);
    }
}

export function isNoQuestion(text) {
    return /^\(No q/.test(String(text || "").trim());
}

// Call when an action ends. A "no question" reply or a failure gives the speech back to the next Answer.
export function answerFinished(actionId, text, failed = false) {
    if (failed || /^\(No question yet/.test(String(text || "").trim())) {
        // "<id>-final" is set by the overlay when the answer was requested before the speech ended.
        releaseAnswerMark(`${actionId}-final`);
        releaseAnswerMark(actionId);
    }
}
