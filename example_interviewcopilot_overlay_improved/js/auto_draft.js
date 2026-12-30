// Auto draft: when to ask the model for an answer by itself, and when to drop a draft in flight.
// Only the timing lives here, with no page and no socket, so it can be checked by
// tests/test_auto_draft.mjs. overlay.js gives it the page through `host` and shows the results.
//
// Auto: button asks as soon as the recognizer closes a speech (the final transcript), without
// waiting for a quiet moment: the draft is written while I would only be waiting. If the
// interviewer goes on, the draft in flight is cancelled and the next final asks again, for all
// that was said. Nothing reaches the screen by itself, so a draft thrown away costs one request.
// Auto: show writes on the screen by itself, so it still waits `settleMs` without any transcript
// event before asking.
//
// host:
//   mode()                "off", "button" or "show"
//   busy()                an answer asked for by hand is being written
//   pendingUpTo()         time of the newest speech with content that has no answer yet (0: none)
//   request(draft)        ask for the answer; returns the action id, or null when nothing was sent
//   cancelRequest(id)     drop that request
//   isFiller(text)        "yep", "okay": speech that is not the interviewer going on
//   changed()             the draft in flight started or ended (optional)
//   setTimer, clearTimer  setTimeout and clearTimeout (optional, for tests)

export const AUTO_SETTLE_MS = 1400;

export function createAutoDraft(host, settleMs = AUTO_SETTLE_MS) {
    const setTimer = host.setTimer || ((callback, ms) => setTimeout(callback, ms));
    const clearTimer = host.clearTimer || ((timer) => clearTimeout(timer));
    const changed = () => host.changed?.();
    const on = () => host.mode() !== "off";

    const auto = {
        timer: null,
        actionId: null, // the draft in flight
        upTo: 0, // how far the transcript goes that the draft in flight was asked for
        draftedUpTo: 0, // how far the model has already looked
        again: false, // speech came in while something else was being written: ask when it ends
        buffer: "",
        label: "",
        question: "",

        // Ask after a quiet moment: every transcript event pushes it back.
        schedule() {
            if (!on()) {
                return;
            }
            clearTimer(auto.timer);
            auto.timer = setTimer(auto.run, settleMs);
        },

        run() {
            auto.timer = null;
            if (!on()) {
                return;
            }
            if (auto.actionId || host.busy()) {
                auto.again = true;
                return;
            }
            // A short "yep" or "okay" after the speech the model already looked at is nothing new to ask about.
            const upTo = host.pendingUpTo();
            if (upTo <= auto.draftedUpTo) {
                return; // nothing new since the model last looked
            }
            const actionId = host.request(host.mode() === "button");
            if (!actionId) {
                return;
            }
            auto.actionId = actionId;
            auto.upTo = upTo;
            auto.buffer = "";
            auto.label = "";
            auto.question = "";
            changed();
        },

        // The draft in flight ended. `looked`: the model read the speech (it did not fail).
        finish(looked = false) {
            if (looked) {
                auto.draftedUpTo = Math.max(auto.draftedUpTo, auto.upTo);
            }
            auto.actionId = null;
            changed();
            auto.resume();
        },

        // Something else finished being written: ask now for the speech that came in meanwhile.
        resume() {
            if (auto.again && !auto.actionId) {
                auto.again = false;
                auto.schedule();
            }
        },

        // The recognizer closed a speech.
        onFinal() {
            if (host.mode() === "button") {
                clearTimer(auto.timer);
                auto.run();
            } else {
                auto.schedule();
            }
        },

        // Live speech is coming in. A draft in flight was asked for what came before it: the
        // interviewer went on, so it is dropped ("yep" or "okay" is not going on). The speech stays
        // unanswered and the next final asks for all of it.
        onLive(live) {
            const text = (live || "").trim();
            if (host.mode() === "button" && auto.actionId && text && !host.isFiller(text)) {
                auto.cancel();
            }
            auto.schedule();
        },

        // Any manual request wins: drop the draft that was in flight and forget the timer.
        cancel() {
            clearTimer(auto.timer);
            auto.timer = null;
            auto.again = false;
            if (auto.actionId) {
                const actionId = auto.actionId;
                auto.actionId = null;
                host.cancelRequest(actionId);
                changed();
            }
        },

        // The mode was changed: start again from what is unanswered now.
        restart() {
            auto.cancel();
            auto.draftedUpTo = 0;
            auto.schedule();
        },
    };
    return auto;
}
