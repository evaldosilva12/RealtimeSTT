import {
    answerFinished,
    isNoQuestion,
    requestAnswer,
    requestAnswerFor,
    sendAction,
    syncAnswerMark,
} from "./answer.js";
import { connectSocket, sendJson } from "./socket.js";
import {
    buildMergeRequest,
    heardAfter,
    markAnswered,
    markAnsweredUpTo,
    newestUtterances,
    releaseAnswerMark,
    state,
} from "./state.js";

const socketStatus = document.getElementById("socketStatus");
const sttStatus = document.getElementById("sttStatus");
const llmStatus = document.getElementById("llmStatus");
const modeStatus = document.getElementById("modeStatus");
const timeline = document.getElementById("timeline");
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
const prefs = { font: 18, lines: false, auto: false };
try {
    Object.assign(prefs, JSON.parse(localStorage.getItem("overlayReadingPrefs") || "{}"));
} catch {
    // keep defaults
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
};

function pickQuestion(text) {
    const clean = String(text || "").replace(/\s+/g, " ").trim();
    if (!clean) {
        return "";
    }
    const sentences = clean.split(/(?<=[.!?])\s+/);
    const asked = [...sentences].reverse().find((sentence) => sentence.includes("?"));
    const pick = asked || sentences[sentences.length - 1];
    return pick.length > 160 ? `${pick.slice(0, 157)}...` : pick;
}

function questionLabel(event) {
    if (event.action_type === "bank_answer") {
        return `Prepared: ${event.bank_title || ""}`;
    }
    const question = pickQuestion(event.source_text);
    return question ? `${ACTION_PREFIX[event.action_type] || "Q"}: ${question}` : "";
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
    activeResponse.className = "active-response";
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

// ---- Auto draft: answer by itself once the interviewer has stopped talking.
// Partial and final transcript events keep pushing the timer back, so it only fires after a quiet moment.
// A draft is shown only when it is ready, and a "no question yet" reply changes nothing on screen.
const AUTO_SETTLE_MS = 1400;
const auto = { timer: null, actionId: null, buffer: "", label: "", again: false };

function renderAutoToggle() {
    autoToggle.textContent = prefs.auto ? "Auto: on" : "Auto: off";
    autoToggle.classList.toggle("is-on", prefs.auto);
    autoToggle.classList.toggle("is-busy", Boolean(auto.actionId));
}

function scheduleAuto() {
    if (!prefs.auto) {
        return;
    }
    clearTimeout(auto.timer);
    auto.timer = setTimeout(runAuto, AUTO_SETTLE_MS);
}

function runAuto() {
    auto.timer = null;
    if (!prefs.auto) {
        return;
    }
    if (auto.actionId || activeResponse.classList.contains("running")) {
        auto.again = true;
        return;
    }
    const actionId = requestAnswer({ onlyNew: true, auto: true });
    if (!actionId) {
        return;
    }
    auto.actionId = actionId;
    auto.buffer = "";
    auto.label = "";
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

function handleAutoEvent(event) {
    if (event.type === "action.requested") {
        auto.label = questionLabel(event);
    } else if (event.type === "action.reset") {
        auto.buffer = "";
    } else if (event.type === "action.delta") {
        auto.buffer += event.delta;
    } else if (event.type === "action.completed") {
        const text = (event.response || auto.buffer || "").trim();
        answerFinished(event.action_id, text);
        if (text && !isNoQuestion(text)) {
            // As for a manual answer: say when the text is my own, from the answer bank.
            const label = event.bank_ids?.length && auto.label ? `Prepared text - ${auto.label}` : auto.label;
            remember(label ? `Auto - ${label}` : "Auto", text);
            showHistoryEntry(0);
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
    // The card shows only the end of a long speech: the request gets all of it.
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
    prefs.auto = !prefs.auto;
    savePrefs();
    if (!prefs.auto) {
        cancelAuto();
    } else {
        scheduleAuto();
    }
    renderAutoToggle();
}

// ---- Answer bank: prepared answers that fit what the interviewer is saying.
// They are offered as buttons and never replace the answer on screen by themselves.
// A button keeps its place while the speech it belongs to is still the current one.
const BANK_MAX_OPTIONS = 4;
const bank = {
    utterances: new Map(), // utterance id -> { created_at, options: Map(entry id -> option) }
    staleIds: new Set(), // speech that already got an answer: dropped when newer speech brings options
    openId: "",
};

function handleBankSuggestions(event) {
    const incoming = new Map((event.options || []).map((option) => [option.id, option]));
    const known = bank.utterances.get(event.utterance_id);
    if (incoming.size && !bank.staleIds.has(event.utterance_id) && bank.staleIds.size) {
        for (const id of bank.staleIds) {
            bank.utterances.delete(id);
        }
        bank.staleIds.clear();
    }
    const options = new Map();
    if (!event.final) {
        // While the speech is still being recognized, an option that was offered keeps its place.
        // The final transcript then sets the order once: the best option of each part first.
        for (const [id, option] of known?.options || []) {
            options.set(id, incoming.get(id) || option);
        }
    }
    for (const [id, option] of incoming) {
        if (!options.has(id)) {
            options.set(id, option);
        }
    }
    if (options.size) {
        bank.utterances.set(event.utterance_id, { created_at: event.created_at || known?.created_at || 0, options });
    } else {
        bank.utterances.delete(event.utterance_id);
    }
    while (bank.utterances.size > 6) {
        bank.utterances.delete(bank.utterances.keys().next().value);
    }
    renderBankOptions();
}

// Oldest speech first, each entry once, at most BANK_MAX_OPTIONS (the newest ones).
function visibleBankOptions() {
    const seen = new Map();
    const ordered = [...bank.utterances.entries()].sort((a, b) => a[1].created_at - b[1].created_at);
    for (const [utteranceId, item] of ordered) {
        for (const option of item.options.values()) {
            if (!seen.has(option.id)) {
                seen.set(option.id, { ...option, utteranceId });
            }
        }
    }
    return [...seen.values()].slice(-BANK_MAX_OPTIONS);
}

function renderBankOptions() {
    const options = visibleBankOptions();
    bankOptions.hidden = !options.length;
    bankOptions.replaceChildren(...options.map((option, index) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "bank-option";
        button.classList.toggle("is-used", Boolean(option.used));
        button.classList.toggle("is-open", option.id === bank.openId);
        button.title = `Alt+Shift+${index + 1} - heard: "${option.part}"`;
        const key = document.createElement("kbd");
        key.textContent = String(index + 1);
        const title = document.createElement("span");
        title.textContent = option.title;
        button.append(key, title);
        button.addEventListener("click", () => showBankOption(option));
        return button;
    }));
    fitResponse();
}

function showBankOption(option) {
    if (!option) {
        return;
    }
    cancelAuto();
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
    for (const id of bank.utterances.keys()) {
        bank.staleIds.add(id);
    }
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
    for (const item of bank.utterances.values()) {
        for (const option of item.options.values()) {
            if (ids.includes(option.id)) {
                option.used = true;
            }
        }
    }
    renderBankOptions();
}

function requestMergeLatestWithPrevious() {
    const [latest, previous] = sortedFinalUtterances();
    if (!latest || !previous) {
        return;
    }
    sendJson(buildMergeRequest(latest, previous));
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
        scheduleAuto();
        return;
    }

    if (event.type === "transcript.final") {
        renderFinal(event);
        checkLiveAnswer(event);
        scheduleAuto();
        return;
    }

    if (event.type === "bank.suggestions") {
        handleBankSuggestions(event);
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
        if (event.type === "action.requested" && event.action_id !== more.actionId) {
            markBankAnswered(event);
        } else if (event.type === "action.completed") {
            markBankUsed(event.bank_ids);
        }
        handleActionEvent(event);
    }
}

function renderPartial(event) {
    const text = event.text.replace(/\s+/g, " ").trim();
    livePreview = text ? {
        utterance_id: `${event.utterance_id}-live`,
        source: "other",
        status: "live",
        text: compactLiveText(text),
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

function renderTimeline() {
    const finals = sortedFinalUtterances().slice(0, 2);
    const items = livePreview ? [livePreview, ...finals] : finals;
    mergeRecentButton.disabled = sortedFinalUtterances().length < 2;
    timeline.innerHTML = "";

    for (const item of items) {
        const card = document.createElement("article");
        card.className = item.isLive ? "utterance live" : "utterance";

        const text = document.createElement("div");
        text.className = "utterance-text";
        text.textContent = item.text;
        card.appendChild(text);
        card.addEventListener("click", () => manual(answerCard)(item));
        timeline.appendChild(card);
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

function compactLiveText(text) {
    const normalized = text.replace(/\s+/g, " ").trim();
    return normalized.length <= 360 ? normalized : `...${normalized.slice(-360)}`;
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
        manual(requestAnswer)();
    } else if (command === "quick") {
        manual(requestAnswer)({ quick: true });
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

document.getElementById("answerRecent").addEventListener("click", () => manual(requestAnswer)());
document.getElementById("quickAnswerRecent").addEventListener("click", () => manual(requestAnswer)({ quick: true }));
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

connectSocket(handleEvent);
