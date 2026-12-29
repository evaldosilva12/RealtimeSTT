import {
    answerFinished,
    isNoQuestion,
    requestAnswer,
    requestAnswerFor,
    sendAction,
    syncAnswerMark,
} from "./answer.js";
import { createBankSlots } from "./bank_slots.js";
import { createMyQuestions } from "./my_questions.js";
import { connectSocket, sendJson } from "./socket.js";
import {
    buildMergeRequest,
    heardAfter,
    markAnswered,
    markAnsweredUpTo,
    newestUtterances,
    releaseAnswerMark,
    state,
    utterancesSinceLastAnswer,
} from "./state.js";

const socketStatus = document.getElementById("socketStatus");
const sttStatus = document.getElementById("sttStatus");
const llmStatus = document.getElementById("llmStatus");
const modeStatus = document.getElementById("modeStatus");
const timeline = document.getElementById("timeline");
const liveSection = timeline.parentElement;
const partial = document.getElementById("partialTranscript");
const activeResponse = document.getElementById("activeResponse");
const responseStatus = document.getElementById("responseStatus");
const responseBody = document.getElementById("responseBody");
const responseQuestion = document.getElementById("responseQuestion");
const autoToggle = document.getElementById("autoToggle");
const bankOptions = document.getElementById("bankOptions");
const mergeRecentButton = document.getElementById("mergeRecent");
mergeRecentButton.disabled = true;

const statusDot = document.getElementById("statusDot");

// Connection health shown as a small dot, since the status pills are hidden in the overlay.
const health = { ws: "connecting", stt: "starting", llm: "unknown", backend: "ok", failedShortcuts: [] };

function renderHealth() {
    const reasons = [];
    let level = "ok";
    const raise = (next) => {
        const order = { ok: 0, warn: 1, error: 2 };
        if (order[next] > order[level]) {
            level = next;
        }
    };
    if (health.ws !== "connected") {
        raise(health.ws === "connecting" ? "warn" : "error");
        reasons.push(`Connection ${health.ws}`);
    }
    if (health.backend !== "ok") {
        raise("error");
        reasons.push(`Backend ${health.backend}`);
    }
    if (health.stt !== "ready") {
        raise("warn");
        reasons.push(`Speech-to-text ${health.stt}`);
    }
    if (health.llm !== "configured") {
        raise(health.llm === "missing_api_key" ? "error" : "warn");
        reasons.push(`LLM ${health.llm}`);
    }
    if (health.failedShortcuts.length) {
        raise("warn");
        reasons.push(`Shortcuts not available: ${health.failedShortcuts.join(", ")}`);
    }
    statusDot.className = `status-dot status-dot-${level}`;
    statusDot.title = reasons.length ? reasons.join(". ") : "All systems ready";
}

// Reading preferences, kept between runs. The font shrinks (down to FONT_MIN) until the answer fits.
const FONT_MIN = 14;
const FONT_LIMIT = 24;
const prefs = { font: 18, lines: false, auto: false, autoMode: "" };
try {
    Object.assign(prefs, JSON.parse(localStorage.getItem("overlayReadingPrefs") || "{}"));
} catch {
    // keep defaults
}
// Auto: "button" offers the answer the model wrote as a button, "show" puts it on screen, "off".
const AUTO_MODES = ["button", "show", "off"];
if (!AUTO_MODES.includes(prefs.autoMode)) {
    prefs.autoMode = prefs.auto ? "show" : "button"; // `auto` is the on/off setting of earlier versions
}
prefs.font = Math.min(FONT_LIMIT, Math.max(FONT_MIN, Number(prefs.font) || 18));
let currentFont = prefs.font;
let renderedText = "";

function savePrefs() {
    try {
        localStorage.setItem("overlayReadingPrefs", JSON.stringify(prefs));
    } catch {
        // storage unavailable
    }
}

function resetFont() {
    currentFont = prefs.font;
    responseBody.style.fontSize = `${currentFont}px`;
}

function fitResponse() {
    while (currentFont > FONT_MIN && activeResponse.scrollHeight > activeResponse.clientHeight + 1) {
        currentFont -= 1;
        responseBody.style.fontSize = `${currentFont}px`;
    }
}

function refreshResponse() {
    setResponseText(renderedText);
    resetFont();
    fitResponse();
}

// Paragraphs are separate blocks with a small gap (a blank line would waste a full line of height).
// With "lines" on, every sentence also starts on its own line, which is easier to follow when reading aloud.
function paragraphNodes(text) {
    const paragraphs = String(text).split(/\n{2,}/).map((part) => part.trim()).filter(Boolean);
    return paragraphs.map((part) => {
        const paragraph = document.createElement("p");
        if (prefs.lines) {
            for (const sentence of part.split(/(?<=[.!?])\s+/)) {
                const line = document.createElement("span");
                line.className = "sentence";
                line.textContent = sentence;
                paragraph.appendChild(line);
            }
        } else {
            paragraph.textContent = part;
        }
        return paragraph;
    });
}

// Shown under the answer when the interviewer went on after the answer was requested:
// { label: what they added, text: what to add to the answer ("" while it is being written) }.
let extra = null;

function setResponseText(text) {
    renderedText = String(text);
    const nodes = paragraphNodes(renderedText);
    if (extra) {
        const label = document.createElement("div");
        label.className = "response-more";
        label.textContent = extra.label;
        nodes.push(label, ...paragraphNodes(extra.text));
    }
    responseBody.replaceChildren(...nodes);
}

// A short line above the answer: which question it is for.
const ACTION_PREFIX = {
    ask_question: "Asking back",
    clarify: "Clarifying",
    improve_answer: "Improved",
    give_example: "Example",
    push_back: "Concern",
    my_question: "Ask",
};

function pickQuestion(text) {
    const clean = String(text || "").replace(/\s+/g, " ").trim();
    if (!clean) {
        return "";
    }
    const sentences = clean.split(/(?<=[.!?])\s+/);
    const asked = [...sentences].reverse().find((sentence) => sentence.includes("?"));
    const pick = asked || sentences[sentences.length - 1];
    // Long speech without punctuation: what matters is how it ends.
    return pick.length > 160 ? `...${pick.slice(-157)}` : pick;
}

function questionLabel(event) {
    if (event.action_type === "bank_answer") {
        return `Prepared: ${event.bank_title || ""}`;
    }
    const question = pickQuestion(event.source_text);
    return question ? `${ACTION_PREFIX[event.action_type] || "Q"}: ${question}` : "";
}

// Nothing was asked: the text on screen is a comment I can make on what they said.
const COMMENT_LABEL = "Comment on";

function markComment() {
    activeResponse.classList.add("comment");
    if (currentLabel.startsWith("Q: ")) {
        currentLabel = `${COMMENT_LABEL}: ${currentLabel.slice(3)}`;
        responseQuestion.textContent = currentLabel;
    }
}

let currentLabel = "";

function showQuestion(event) {
    currentLabel = questionLabel(event);
    responseQuestion.hidden = !currentLabel;
    responseQuestion.textContent = currentLabel;
}

// The last answers, newest first, so an answer that was replaced can be brought back.
const HISTORY_MAX = 5;
const history = [];
let historyIndex = 0;

function remember(label, text) {
    history.unshift({ label, text });
    history.length = Math.min(history.length, HISTORY_MAX);
    historyIndex = 0;
}

function showHistoryEntry(index) {
    const entry = history[index];
    if (!entry) {
        return;
    }
    historyIndex = index;
    extra = null;
    currentLabel = entry.label;
    activeResponse.className = entry.label.startsWith(COMMENT_LABEL) ? "active-response comment" : "active-response";
    responseQuestion.hidden = !entry.label;
    responseQuestion.textContent = index ? `Earlier ${index}/${history.length - 1} - ${entry.label}` : entry.label;
    setResponseText(entry.text);
    activeResponse.scrollTop = 0;
    resetFont();
    fitResponse();
}

function showAnswerState(text) {
    const noQuestion = isNoQuestion(text);
    activeResponse.classList.toggle("no-question", noQuestion);
    return noQuestion;
}

let livePreview = null;
let activeActionId = null;
let activeResponseText = "";

function setPill(element, text, mode = "") {
    element.textContent = text;
    element.className = `status-pill ${mode}`.trim();
}

function requestAction(actionType, options = {}) {
    return sendAction(actionType, options);
}

function requestLastN(count, actionType = "answer_last_n", options = {}) {
    const text = newestUtterances(count).map((item) => item.text).join(" ");
    return requestAction(actionType, { count, text, ...options });
}

// ---- Auto draft: once the interviewer has stopped talking, the model is asked whether a question
// is waiting and writes the answer. Partial and final transcript events keep pushing the timer back,
// so it only fires after a quiet moment. A "no question yet" reply changes nothing on screen.
// The answer is offered as a button (Auto: button) or put on screen when it is ready (Auto: show).
const AUTO_SETTLE_MS = 1400;
const auto = { timer: null, actionId: null, buffer: "", label: "", question: "", again: false, upTo: 0, draftedUpTo: 0 };

function autoOn() {
    return prefs.autoMode !== "off";
}

function renderAutoToggle() {
    autoToggle.textContent = `Auto: ${prefs.autoMode}`;
    autoToggle.classList.toggle("is-on", autoOn());
    autoToggle.classList.toggle("is-busy", Boolean(auto.actionId));
}

function scheduleAuto() {
    if (!autoOn()) {
        return;
    }
    clearTimeout(auto.timer);
    auto.timer = setTimeout(runAuto, AUTO_SETTLE_MS);
}

function runAuto() {
    auto.timer = null;
    if (!autoOn()) {
        return;
    }
    if (auto.actionId || activeResponse.classList.contains("running")) {
        auto.again = true;
        return;
    }
    // A short "yep" or "okay" after the speech the model already looked at is nothing new to ask about.
    const pending = utterancesSinceLastAnswer(6).filter((item) => !isFiller(item.text));
    const upTo = pending.length ? pending[pending.length - 1].created_at : 0;
    if (upTo <= auto.draftedUpTo) {
        return; // nothing new since the model last looked
    }
    const actionId = requestAnswer({ onlyNew: true, auto: true, draft: prefs.autoMode === "button" });
    if (!actionId) {
        return;
    }
    auto.actionId = actionId;
    auto.upTo = upTo;
    auto.buffer = "";
    auto.label = "";
    auto.question = "";
    renderAutoToggle();
}

function finishAuto() {
    auto.actionId = null;
    renderAutoToggle();
    if (auto.again) {
        auto.again = false;
        scheduleAuto();
    }
}

// Any manual request wins: give the speech back to it and drop the draft that was in flight.
function cancelAuto() {
    clearTimeout(auto.timer);
    auto.timer = null;
    auto.again = false;
    if (auto.actionId) {
        releaseAnswerMark(auto.actionId);
        sendJson({ type: "action.cancel", action_id: auto.actionId });
        auto.actionId = null;
        renderAutoToggle();
    }
}

// ---- Ready answer (Auto: button). The model decided that a question was asked and wrote the
// answer ahead. It waits as a button at the right of the prepared answers and never replaces what
// is on screen by itself. Answer (the button or Ctrl+Shift+1) or a click on it shows it at once.
const readyButton = document.getElementById("readyAnswer");
const givenBank = new Set(); // prepared answers already put on screen
let ready = null; // { actionId, label, title, text, upTo, bankIds }

function renderReady() {
    readyButton.hidden = !ready;
    if (!ready) {
        return;
    }
    readyButton.lastChild.textContent = ready.title;
    readyButton.title = `Answer ready - ${ready.label}. Click, Answer or Ctrl+Shift+1 shows it.`;
    readyButton.style.animation = "none";
    void readyButton.offsetWidth; // restarts the highlight
    readyButton.style.animation = "";
}

function clearReady() {
    if (ready) {
        ready = null;
        renderReady();
    }
}

// False when the interviewer said more after the draft was written: Answer then asks again.
function saidAfterReady() {
    return utterancesSinceLastAnswer(12).filter((item) => item.created_at > ready.upTo);
}

function readyIsCurrent() {
    return Boolean(ready) && !ready.away && !readyIsStale();
}

function readyIsStale() {
    return saidAfterReady().some((item) => !isFiller(item.text));
}

// The interviewer went on: the answer that was waiting is for something already left behind.
// While more speech is coming in (`live`) the button is put away; a "yep" or "okay" does not count.
// At the end of that speech it is dropped, or comes back if the speech was only noise that the
// server threw away.
function dropStaleReady(live = "") {
    if (!ready) {
        return;
    }
    if (live.trim()) {
        if (!isFiller(live.trim()) && !ready.away) {
            ready.away = true;
            readyButton.hidden = true;
        }
    } else if (readyIsStale()) {
        clearReady();
    } else if (ready.away) {
        ready.away = false;
        renderReady();
    }
}

function openReady() {
    const draft = ready;
    if (!draft) {
        return;
    }
    // A "yep" that came after the draft is answered with it.
    const later = saidAfterReady();
    if (later.length && later.every((item) => isFiller(item.text))) {
        draft.upTo = later[later.length - 1].created_at;
    }
    cancelAuto();
    dropMore();
    ready = null;
    renderReady();
    // From now on it is an answer of the interview, here and in the other window.
    markAnsweredUpTo(draft.actionId, draft.upTo);
    sendJson({ type: "action.accept", action_id: draft.actionId, answered_up_to: draft.upTo });
    activeActionId = draft.actionId;
    activeResponseText = draft.text;
    responseStatus.hidden = true;
    remember(draft.label, draft.text);
    showHistoryEntry(0);
    bank.slots.markAnswered();
    bank.openId = "";
    draft.bankIds.forEach((id) => givenBank.add(id));
    markBankUsed(draft.bankIds);
    renderBankOptions();
    renderTimeline();
    scheduleAuto();
}

function answerNow(options = {}) {
    if (readyIsCurrent()) {
        return openReady();
    }
    return manual(requestAnswer)(options);
}

function handleAutoEvent(event) {
    if (event.type === "action.requested") {
        auto.label = questionLabel(event);
        auto.question = pickQuestion(event.source_text);
    } else if (event.type === "action.reset") {
        auto.buffer = "";
    } else if (event.type === "action.delta") {
        auto.buffer += event.delta;
    } else if (event.type === "action.completed") {
        const text = (event.response || auto.buffer || "").trim();
        answerFinished(event.action_id, text);
        auto.draftedUpTo = Math.max(auto.draftedUpTo, auto.upTo);
        if (text && !isNoQuestion(text) && event.kind !== "comment") {
            // As for a manual answer: say when the text is my own, from the answer bank.
            const title = event.bank_titles?.[0];
            const label = title ? `Prepared: ${title}` : auto.label;
            // The model may point again at a prepared answer I have just given: nothing new to offer.
            const repeated = event.bank_ids?.length && event.bank_ids.every((id) => givenBank.has(id));
            if (repeated) {
                // keep what is on screen
            } else if (event.draft) {
                ready = {
                    actionId: event.action_id,
                    label: label || "Auto",
                    title: event.bank_titles?.[0] || auto.question || "Answer ready",
                    text,
                    upTo: auto.upTo,
                    bankIds: event.bank_ids || [],
                };
                renderReady();
            } else {
                remember(label ? `Auto - ${label}` : "Auto", text);
                showHistoryEntry(0);
            }
        }
        finishAuto();
    } else if (event.type === "action.cancelled" || event.type === "action.error") {
        answerFinished(event.action_id, "", true);
        finishAuto();
    }
}

function manual(callback) {
    return (...args) => {
        cancelAuto();
        clearReady();
        dropMore();
        return callback(...args);
    };
}

// ---- The interviewer went on after an answer was requested.
// A click on the speech that is still coming in, or a prepared answer opened at that moment, answers
// only what was heard until then. When the final transcript brings more, a line under the answer
// says what was added, and what to say about it is written below. The answer itself is not touched.
const answeredLive = new Map(); // utterance id -> { actionId, text }: answered before the speech ended
const more = { actionId: null, queued: null };

function rememberLiveAnswer(utteranceId, actionId, text) {
    if (utteranceId && actionId) {
        answeredLive.set(utteranceId, { actionId, text });
    }
}

function forgetLiveAnswer(actionId) {
    for (const [utteranceId, item] of answeredLive) {
        if (item.actionId === actionId) {
            answeredLive.delete(utteranceId);
        }
    }
}

function answerCard(item) {
    if (!item.isLive) {
        return requestAnswerFor(item);
    }
    const actionId = requestAnswerFor({ ...item, text: item.fullText });
    rememberLiveAnswer(item.utterance_id.replace(/-live$/, ""), actionId, item.fullText);
    return actionId;
}

function checkLiveAnswer(event) {
    const early = answeredLive.get(event.utterance_id);
    if (!early) {
        return;
    }
    answeredLive.delete(event.utterance_id);
    // The whole speech now counts as answered, so Answer and Auto do not take it again.
    markAnsweredUpTo(`${early.actionId}-final`, event.created_at + 1);
    const rest = early.actionId === activeActionId && historyIndex === 0 ? heardAfter(early.text, event.text) : "";
    if (!rest) {
        return;
    }
    more.queued = { text: rest, utteranceId: event.utterance_id };
    extra = { label: `+ Then asked: ${pickQuestion(rest)}`, text: "" };
    setResponseText(renderedText);
    fitResponse();
    startMore();
}

// Waits for the answer on screen to finish: the request for the rest builds on it.
function startMore() {
    if (!more.queued || more.actionId || activeResponse.classList.contains("running")) {
        return;
    }
    const { text, utteranceId } = more.queued;
    more.queued = null;
    more.actionId = sendAction("answer_as_me", {
        text,
        utterance_id: `${utteranceId}-0`,
        continuation: true,
        response_mode: "quick",
    });
}

function dropMore() {
    if (more.actionId) {
        sendJson({ type: "action.cancel", action_id: more.actionId });
    }
    more.actionId = null;
    more.queued = null;
    if (extra) {
        extra = null;
        setResponseText(renderedText);
    }
}

function handleMoreEvent(event) {
    if (event.type === "action.completed") {
        const text = (event.response || "").trim();
        more.actionId = null;
        if (!extra || !text || isNoQuestion(text)) {
            extra = null;
        } else {
            extra.text = text;
            if (history[0] && history[0].text === renderedText) {
                history[0].text = `${renderedText}\n\n${text}`;
            }
        }
        setResponseText(renderedText);
        fitResponse();
    } else if (event.type === "action.cancelled" || event.type === "action.error") {
        more.actionId = null;
        extra = null;
        setResponseText(renderedText);
    }
}

function toggleAuto() {
    prefs.autoMode = AUTO_MODES[(AUTO_MODES.indexOf(prefs.autoMode) + 1) % AUTO_MODES.length];
    savePrefs();
    cancelAuto();
    clearReady();
    auto.draftedUpTo = 0;
    scheduleAuto();
    renderAutoToggle();
}

// ---- Answer bank: prepared answers that fit what the interviewer is saying.
// They are offered as buttons and never replace the answer on screen by themselves.
// A button keeps its place and its number while the same stretch of speech goes on (bank_slots.js).
const bank = { slots: createBankSlots(4), openId: "", buttons: [], retryTimer: null };

function handleBankSuggestions(received) {
    // While the model picks the answers (Auto), the quick local search offers only what it is sure of.
    const event = autoOn()
        ? { ...received, options: (received.options || []).filter((option) => option.strong) }
        : received;
    if (bank.slots.update(event, bank.openId)) {
        renderBankOptions();
    }
    retryBankLater();
}

// An entry that found every button too new to be replaced gets its place a little later.
function retryBankLater() {
    clearTimeout(bank.retryTimer);
    if (!bank.slots.waiting()) {
        return;
    }
    bank.retryTimer = setTimeout(() => {
        if (bank.slots.retry(bank.openId)) {
            renderBankOptions();
        }
        retryBankLater();
    }, 2000);
}

function visibleBankOptions() {
    return bank.slots.options();
}

// The buttons are updated in place: one that did not change is not touched, so a click on it is
// never lost to a redraw, and only a button that is new on screen lights up.
function renderBankOptions() {
    const options = visibleBankOptions();
    while (bank.buttons.length > options.length) {
        bank.buttons.pop().remove();
    }
    options.forEach((option, index) => {
        let button = bank.buttons[index];
        if (!button) {
            button = document.createElement("button");
            button.type = "button";
            button.className = "bank-option";
            button.append(document.createElement("kbd"), document.createElement("span"));
            button.firstChild.textContent = String(index + 1);
            button.addEventListener("click", () => showBankOption(visibleBankOptions()[index]));
            bankOptions.appendChild(button);
            bank.buttons.push(button);
        }
        if (button.dataset.entry !== option.id) {
            button.dataset.entry = option.id;
            button.lastChild.textContent = option.title;
            button.classList.remove("is-new");
            void button.offsetWidth; // restarts the highlight
            button.classList.add("is-new");
        }
        button.classList.toggle("is-used", Boolean(option.used));
        button.classList.toggle("is-open", option.id === bank.openId);
        button.title = `Alt+Shift+${index + 1} - heard: "${option.part}"`;
    });
    fitResponse();
}

function showBankOption(option) {
    if (!option) {
        return;
    }
    cancelAuto();
    clearReady();
    dropMore();
    const actionId = crypto.randomUUID();
    const latest = newestUtterances(1);
    const message = { type: "bank.show", action_id: actionId, entry_id: option.id, text: option.part };
    if (latest.length) {
        message.answered_up_to = markAnswered(actionId, latest);
    }
    if (livePreview && option.utteranceId === livePreview.utterance_id.replace(/-live$/, "")) {
        rememberLiveAnswer(option.utteranceId, actionId, option.part);
    }
    sendJson(message);
}

// Speech that got an answer keeps its options until newer speech brings its own.
function markBankAnswered(event) {
    bank.slots.markAnswered();
    if (event.action_type !== "bank_answer") {
        bank.openId = "";
        renderBankOptions();
    }
}

function markBankUsed(ids) {
    if (!ids?.length) {
        return;
    }
    bank.openId = ids[ids.length - 1];
    bank.slots.markUsed(ids);
    renderBankOptions();
}

// ---- My questions for the interviewer, one at a time (js/my_questions.js).
// A change made by hand can put another question on screen, like an answer asked for by hand.
const myQuestions = createMyQuestions(document.getElementById("myQuestions"), (type, id, extra = {}) => {
    cancelAuto();
    clearReady();
    dropMore();
    sendJson({ type, id, action_id: crypto.randomUUID(), ...extra });
});

function requestMergeLatestWithPrevious() {
    // The two newest speeches: the last piece of the earlier one joins the first piece of the latest.
    const speeches = finalSpeeches();
    if (speeches.length < 2) {
        return;
    }
    const earlier = speeches[speeches.length - 2].pieces;
    sendJson(buildMergeRequest(speeches[speeches.length - 1].pieces[0], earlier[earlier.length - 1]));
}

function handleEvent(event) {
    if (event.session_id) {
        state.sessionId = event.session_id;
    }

    if (event.type === "client.socket") {
        health.ws = event.status;
        renderHealth();
        setPill(
            socketStatus,
            event.status === "connected" ? "WS connected" : "WS disconnected",
            event.status === "connected" ? "status-ok" : "status-warn",
        );
        return;
    }

    if (event.type === "connection.status") {
        if (event.stt) {
            health.stt = event.stt;
        }
        if (event.llm) {
            health.llm = event.llm;
        }
        renderHealth();
        if (event.stt) {
            setPill(sttStatus, `STT ${event.stt}`, event.stt === "ready" ? "status-ok" : "status-warn");
        }
        if (event.llm) {
            setPill(
                llmStatus,
                `LLM ${event.llm}`,
                event.llm === "configured" ? "status-ok" : "status-error",
            );
        }
        return;
    }

    if (event.type === "transcript.partial") {
        renderPartial(event);
        dropStaleReady(event.text);
        scheduleAuto();
        return;
    }

    if (event.type === "transcript.final") {
        renderFinal(event);
        checkLiveAnswer(event);
        dropStaleReady();
        scheduleAuto();
        return;
    }

    if (event.type === "bank.suggestions") {
        handleBankSuggestions(event);
        return;
    }

    if (event.type === "myq.state") {
        myQuestions.update(event);
        resetFont();
        fitResponse(); // the list takes room from the answer
        return;
    }

    if (event.type === "transcript.merged_previous") {
        applyTranscriptMerge(event);
        return;
    }

    if (event.type === "transcript.deleted") {
        applyTranscriptDelete(event);
        return;
    }

    if (event.type.startsWith("action.")) {
        syncAnswerMark(event);
        if (event.type === "action.requested" && event.action_id !== more.actionId && !event.draft) {
            markBankAnswered(event);
            if (!event.auto) {
                clearReady(); // an answer asked for by hand, here or in the other window
            }
        } else if ((event.type === "action.completed" && !event.draft) || event.type === "action.accepted") {
            (event.bank_ids || []).forEach((id) => givenBank.add(id));
            markBankUsed(event.bank_ids);
        }
        handleActionEvent(event);
        if (event.type !== "action.delta") {
            renderTimeline(); // what is answered by now is dimmed
        }
    }
}

function renderPartial(event) {
    const text = event.text.replace(/\s+/g, " ").trim();
    livePreview = text ? {
        utterance_id: `${event.utterance_id}-live`,
        source: "other",
        status: "live",
        text,
        fullText: text,
        created_at: event.created_at,
        isLive: true,
    } : null;
    partial.hidden = true;
    renderTimeline();
}

function renderFinal(event) {
    livePreview = null;
    partial.hidden = true;
    if (!event.text || !event.text.trim()) {
        renderTimeline(); // an empty final (noise that was dropped) only clears the live text
        return;
    }

    splitFinalText(event.text).forEach((text, index) => {
        state.utterances.set(`${event.utterance_id}-${index}`, {
            ...event,
            utterance_id: `${event.utterance_id}-${index}`,
            status: "final",
            text,
            created_at: event.created_at + index * 0.001,
        });
    });
    renderTimeline();
}

function applyTranscriptMerge(event) {
    const current = state.utterances.get(event.utterance_id);
    const previous = state.utterances.get(event.previous_utterance_id);
    if (!current || !previous) {
        return;
    }
    state.utterances.set(event.utterance_id, {
        ...current,
        text: event.text,
    });
    state.utterances.delete(event.previous_utterance_id);
    renderTimeline();
}

function applyTranscriptDelete(event) {
    if (!state.utterances.has(event.utterance_id)) {
        return;
    }
    state.utterances.delete(event.utterance_id);
    renderTimeline();
}

// ---- Transcript: what the interviewer said, oldest first, the speech going on now at the bottom.
// Every speech is shown in full. Speech that already got an answer is dimmed. The window grows
// downward while the speech that still waits for an answer needs more room (see syncWindowHeight).
const TIMELINE_MAX_SPEECHES = 10;
const FILLER_MAX_WORDS = 2; // "Okay.", "Thank you.": kept out of the overlay unless it asks something
const timelineCards = new Map(); // key -> element

// One stored utterance is kept as several pieces ("<id>-0", "<id>-1", ...): here it is one speech again.
function finalSpeeches() {
    const speeches = new Map();
    for (const item of sortedFinalUtterances().reverse()) {
        const key = item.utterance_id.replace(/-\d+$/, "");
        const speech = speeches.get(key) || { key, pieces: [] };
        speech.pieces.push(item);
        speeches.set(key, speech);
    }
    return [...speeches.values()].map((speech) => {
        const last = speech.pieces[speech.pieces.length - 1];
        return {
            ...speech,
            utterance_id: last.utterance_id,
            source: "other",
            status: "final",
            text: speech.pieces.map((piece) => piece.text).join(" "),
            created_at: last.created_at,
        };
    });
}

function isFiller(text) {
    return !text.includes("?") && text.split(/\s+/).length <= FILLER_MAX_WORDS;
}

function renderTimeline() {
    const speeches = finalSpeeches();
    mergeRecentButton.disabled = speeches.length < 2;
    const items = speeches.filter((speech) => !isFiller(speech.text)).slice(-TIMELINE_MAX_SPEECHES);
    if (livePreview) {
        items.push({ ...livePreview, key: "live" });
    }
    const pinned = liveSection.scrollHeight - liveSection.scrollTop - liveSection.clientHeight < 24;

    // Cards are updated in place: the text being read is not redrawn with every new word.
    const wanted = new Set(items.map((item) => item.key));
    for (const [key, card] of timelineCards) {
        if (!wanted.has(key)) {
            card.remove();
            timelineCards.delete(key);
        }
    }
    items.forEach((item, index) => {
        let card = timelineCards.get(item.key);
        if (!card) {
            card = document.createElement("article");
            card.append(document.createElement("div"));
            card.firstChild.className = "utterance-text";
            card.addEventListener("click", () => manual(answerCard)(card.item));
            timelineCards.set(item.key, card);
        }
        card.item = item;
        const answered = !item.isLive && item.created_at <= state.answeredUpTo;
        card.className = `utterance${item.isLive ? " live" : ""}${answered ? " answered" : ""}`;
        card.title = "Click for an answer, or a comment when nothing was asked";
        if (card.firstChild.textContent !== item.text) {
            card.firstChild.textContent = item.text;
        }
        if (timeline.children[index] !== card) {
            timeline.insertBefore(card, timeline.children[index] || null);
        }
    });
    syncWindowHeight();
    if (pinned) {
        liveSection.scrollTop = liveSection.scrollHeight;
    }
}

// The transcript normally has LIVE_SHARE of the window. When the speech that still waits for an
// answer is taller than that, the window is asked to grow downward by the difference, so the answer
// keeps its size and place. It shrinks back when that speech got its answer. Without the desktop
// window (a browser tab), the transcript just scrolls.
const LIVE_SHARE = 0.26;
const windowHeight = { requested: -1, granted: 0, base: 0, busy: false, again: false };

const SPEECH_WORDS_PER_SECOND = 2.5;
const SAME_SPEECH_GAP_SECONDS = 8; // a shorter pause: the recognizer cut one speech in two
const PENDING_SPEECH_SECONDS = 45; // after this long with no answer and no new speech, the window shrinks back
const PENDING_MAX_CARDS = 4;
const MAX_EXTRA_SHARE = 0.7; // of the height the window has by itself
let pendingTimer = null;

// Height of the speech that is going on now: the newest card, plus the ones right before it when
// the pauses between them were short. Speech that got an answer, or that ended a while ago, is left out.
function pendingSpeechHeight() {
    clearTimeout(pendingTimer);
    const cards = [...timeline.children];
    const now = Date.now() / 1000;
    let first = null;
    let last = null;
    let laterStart = Infinity;
    for (let index = cards.length - 1; index >= 0 && cards.length - index <= PENDING_MAX_CARDS; index -= 1) {
        const { item } = cards[index];
        const ended = item.created_at;
        const age = now - ended;
        if (cards[index].classList.contains("answered") || (last && laterStart - ended > SAME_SPEECH_GAP_SECONDS)) {
            break;
        }
        if (!last) {
            if (!item.isLive && age > PENDING_SPEECH_SECONDS) {
                break;
            }
            last = cards[index];
            if (!item.isLive) {
                pendingTimer = setTimeout(syncWindowHeight, (PENDING_SPEECH_SECONDS - age + 0.5) * 1000);
            }
        }
        first = cards[index];
        laterStart = ended - item.text.split(/\s+/).length / SPEECH_WORDS_PER_SECOND;
    }
    return last ? last.offsetTop + last.offsetHeight - first.offsetTop : 0;
}

function applyLiveHeight() {
    const base = windowHeight.base || window.innerHeight - windowHeight.granted;
    liveSection.style.height = `${Math.round(base * LIVE_SHARE + windowHeight.granted)}px`;
}

async function syncWindowHeight() {
    const setExtra = window.interviewCopilot?.setOverlayExtraHeight;
    if (!setExtra) {
        return;
    }
    if (!liveSection.style.height) {
        applyLiveHeight();
    }
    if (windowHeight.busy) {
        windowHeight.again = true;
        return;
    }
    const base = windowHeight.base || window.innerHeight - windowHeight.granted;
    const want = Math.round(Math.min(base * MAX_EXTRA_SHARE, Math.max(0, pendingSpeechHeight() - base * LIVE_SHARE)));
    // Less than one line of difference is not worth a resize.
    if (windowHeight.requested >= 0 && Math.abs(want - windowHeight.requested) < 10 && (want > 0 || !windowHeight.requested)) {
        return;
    }
    windowHeight.busy = true;
    windowHeight.requested = want;
    try {
        const result = await setExtra(want);
        windowHeight.granted = result?.granted || 0;
        windowHeight.base = result?.baseHeight || 0;
    } catch {
        windowHeight.granted = 0;
    }
    windowHeight.busy = false;
    applyLiveHeight();
    liveSection.scrollTop = liveSection.scrollHeight;
    if (windowHeight.again) {
        windowHeight.again = false;
        syncWindowHeight();
    }
}

function sortedFinalUtterances() {
    return [...state.utterances.values()]
        .filter((item) => item.status === "final" && item.source === "other")
        .sort((a, b) => b.created_at - a.created_at);
}

function handleActionEvent(event) {
    if (event.action_id && event.action_id === auto.actionId) {
        handleAutoEvent(event);
        return;
    }
    if (event.action_id && event.action_id === more.actionId) {
        handleMoreEvent(event);
        return;
    }

    if (event.type === "action.requested") {
        dropMore();
        activeActionId = event.action_id;
        activeResponseText = "";
        responseStatus.hidden = true;
        responseStatus.textContent = "";
        setResponseText("Thinking...");
        showQuestion(event);
        activeResponse.className = "active-response running";
        activeResponse.scrollTop = 0;
        resetFont();
        return;
    }

    if (event.type === "action.kind" && event.action_id === activeActionId) {
        if (event.kind === "comment") {
            markComment();
        }
        return;
    }

    if (event.type === "action.status" && event.action_id === activeActionId) {
        responseStatus.hidden = false;
        responseStatus.textContent = event.message || "";
        return;
    }

    if (event.type === "action.reset" && event.action_id === activeActionId) {
        activeResponseText = "";
        setResponseText("Retrying with fallback...");
        return;
    }

    if (event.type === "action.delta" && event.action_id === activeActionId) {
        activeResponseText += event.delta;
        if (isNoQuestion(activeResponseText) || /^\(No$/.test(activeResponseText.trim())) {
            return;
        }
        setResponseText(activeResponseText);
        fitResponse();
        return;
    }

    if (event.type === "action.completed" && event.action_id === activeActionId) {
        activeResponseText = (event.response || activeResponseText || "").trim();
        activeResponse.className = "active-response";
        answerFinished(event.action_id, activeResponseText);
        if (showAnswerState(activeResponseText)) {
            forgetLiveAnswer(event.action_id);
            dropMore();
            responseQuestion.hidden = true;
            setResponseText("Listening... no question yet.");
            resumeAutoIfWaiting();
            return;
        }
        if (event.kind === "comment") {
            markComment();
        }
        if (event.bank_ids?.length && currentLabel && !currentLabel.startsWith("Prepared")) {
            // The model pointed at the answer bank: this is my own text, not a new draft.
            currentLabel = `Prepared text - ${currentLabel}`;
            responseQuestion.textContent = currentLabel;
        }
        setResponseText(activeResponseText || "Completed, but no answer text was returned.");
        fitResponse();
        if (activeResponseText) {
            remember(currentLabel, activeResponseText);
        }
        startMore();
        resumeAutoIfWaiting();
        return;
    }

    if (event.type === "action.cancelled" && event.action_id === activeActionId) {
        answerFinished(event.action_id, "", true);
        forgetLiveAnswer(event.action_id);
        dropMore();
        setResponseText(activeResponseText || event.message || "Cancelled.");
        activeResponse.className = "active-response";
        activeActionId = null;
        resumeAutoIfWaiting();
        return;
    }

    if (event.type === "action.error") {
        answerFinished(event.action_id, "", true);
        forgetLiveAnswer(event.action_id);
        dropMore();
        setResponseText(event.message || "Action failed.");
        activeResponse.className = "active-response error";
        resumeAutoIfWaiting();
    }
}

function resumeAutoIfWaiting() {
    if (auto.again && !auto.actionId) {
        auto.again = false;
        scheduleAuto();
    }
}

function splitFinalText(text) {
    const normalized = text.replace(/\s+/g, " ").trim();
    if (!normalized) {
        return [];
    }

    const sentenceParts = normalized
        .split(/(?<=[.!?])\s+/)
        .map((part) => part.trim())
        .filter(Boolean);

    const chunks = [];
    let current = "";
    for (const part of sentenceParts) {
        if (!current) {
            current = part;
        } else if ((current + " " + part).length <= 220) {
            current += " " + part;
        } else {
            chunks.push(current);
            current = part;
        }
    }
    if (current) {
        chunks.push(current);
    }

    if (chunks.length <= 1 && normalized.length > 260) {
        return normalized.match(/.{1,220}(\s|$)/g).map((part) => part.trim()).filter(Boolean);
    }
    return chunks;
}

function clearResponse() {
    if (activeResponse.classList.contains("running") && activeActionId) {
        sendJson({ type: "action.cancel", action_id: activeActionId });
    }
    activeActionId = null;
    activeResponseText = "";
    responseStatus.hidden = true;
    dropMore();
    setResponseText("Waiting for transcript or an action.");
    responseQuestion.hidden = true;
    activeResponse.className = "active-response";
    activeResponse.scrollTop = 0;
    resetFont();
}

function handleOverlayCommand(command) {
    if (command === "answer") {
        answerNow();
    } else if (command === "quick") {
        answerNow({ quick: true });
    } else if (command === "toggle-auto") {
        toggleAuto();
    } else if (command === "history") {
        if (history.length > 1) {
            showHistoryEntry((historyIndex + 1) % history.length);
        }
    } else if (command === "font-up" || command === "font-down") {
        prefs.font = Math.min(FONT_LIMIT, Math.max(FONT_MIN, prefs.font + (command === "font-up" ? 1 : -1)));
        savePrefs();
        refreshResponse();
    } else if (command === "toggle-lines") {
        prefs.lines = !prefs.lines;
        savePrefs();
        refreshResponse();
    } else if (command.startsWith("bank-")) {
        showBankOption(visibleBankOptions()[Number(command.slice(5)) - 1]);
    } else if (command === "ask") {
        manual(requestLastN)(1, "ask_question");
    } else if (command === "clear") {
        cancelAuto();
        clearResponse();
    } else if (command === "scroll-up" || command === "scroll-down") {
        const direction = command === "scroll-up" ? -1 : 1;
        activeResponse.scrollBy({ top: direction * activeResponse.clientHeight * 0.8 });
    }
}

function renderOverlayState(stateUpdate) {
    if (!stateUpdate) {
        return;
    }
    if (typeof stateUpdate.opacity === "number") {
        document.documentElement.style.setProperty("--bg-alpha", String(stateUpdate.opacity));
    }
    if (Array.isArray(stateUpdate.failedShortcuts)) {
        health.failedShortcuts = stateUpdate.failedShortcuts;
        renderHealth();
    }
    const mode = stateUpdate.passThrough ? "Pass-through" : "Interactive";
    const locked = stateUpdate.locked ? " locked" : "";
    setPill(modeStatus, `${mode}${locked}`, stateUpdate.passThrough ? "status-warn" : "status-ok");
}

document.getElementById("answerRecent").addEventListener("click", () => answerNow());
document.getElementById("quickAnswerRecent").addEventListener("click", () => answerNow({ quick: true }));
readyButton.addEventListener("click", openReady);
autoToggle.addEventListener("click", toggleAuto);
document.getElementById("clarifyRecent").addEventListener("click", () => (
    manual(requestLastN)(1, "clarify", { response_mode: "quick" })
));
document.getElementById("askRecent").addEventListener("click", () => manual(requestLastN)(1, "ask_question"));
document.getElementById("mergeRecent").addEventListener("click", requestMergeLatestWithPrevious);

document.getElementById("togglePassThrough").addEventListener("click", async () => {
    renderOverlayState(await window.interviewCopilot?.togglePassThrough());
});
document.getElementById("hideOverlay").addEventListener("click", () => window.interviewCopilot?.toggleOverlay());

window.addEventListener("resize", () => {
    resetFont();
    fitResponse();
    applyLiveHeight();
    syncWindowHeight();
});
window.interviewCopilot?.onOverlayState(renderOverlayState);
window.interviewCopilot?.onOverlayCommand?.(handleOverlayCommand);
window.interviewCopilot?.onBackendStatus((backend) => {
    health.backend = backend.status === "stopped" || backend.status === "error" ? backend.status : "ok";
    renderHealth();
    if (backend.status === "starting") {
        setPill(socketStatus, "Backend starting", "status-warn");
    }
    if (backend.status === "stopped") {
        setPill(socketStatus, "Backend stopped", "status-error");
    }
    if (backend.status === "error") {
        setPill(socketStatus, "Backend error", "status-error");
    }
});
window.interviewCopilot?.getOverlayState().then(renderOverlayState).catch(() => {});

renderAutoToggle();
connectSocket(handleEvent);
