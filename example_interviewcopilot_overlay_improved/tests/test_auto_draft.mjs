// Checks for the timing of the auto draft (js/auto_draft.js): when the overlay asks for an answer
// by itself and when it drops a draft in flight. No page, no server. Run from the app folder:
//     node tests/test_auto_draft.mjs
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import path from "node:path";

const file = path.join(path.dirname(process.argv[1]), "..", "js", "auto_draft.js");
const { createAutoDraft, AUTO_SETTLE_MS } = await import(pathToFileURL(file).href);

const T0 = 10000; // the clock of every page starts here

// A page made of plain values, with a clock moved by hand.
function page(mode = "button") {
    const world = {
        mode, now: T0, busy: false, pending: 0, timers: [], requests: [], cancelled: [], refuse: false,
        // Time passes: timers that are due fire, in order.
        wait(ms) {
            const end = world.now + ms;
            for (;;) {
                const due = world.timers.filter((timer) => timer.at <= end).sort((a, b) => a.at - b.at)[0];
                if (!due) {
                    break;
                }
                world.timers.splice(world.timers.indexOf(due), 1);
                world.now = due.at;
                due.callback();
            }
            world.now = end;
        },
        // The recognizer: live text while the interviewer talks, then the final transcript.
        live(text) {
            world.auto.onLive(text);
        },
        final(text, filler = false) {
            if (!filler) {
                world.pending = world.now; // speech with content that has no answer yet
            }
            world.auto.onFinal();
        },
        // The server answered the draft in flight.
        answer() {
            world.auto.finish(true);
        },
    };
    world.auto = createAutoDraft({
        mode: () => world.mode,
        busy: () => world.busy,
        pendingUpTo: () => world.pending,
        request: (draft) => {
            if (world.refuse) {
                return null;
            }
            world.requests.push({ at: world.now, draft, upTo: world.pending });
            return `a${world.requests.length}`;
        },
        cancelRequest: (id) => world.cancelled.push(id),
        isFiller: (text) => !text.includes("?") && text.split(/\s+/).length <= 2,
        setTimer: (callback, ms) => {
            const timer = { at: world.now + ms, callback };
            world.timers.push(timer);
            return timer;
        },
        clearTimer: (timer) => {
            const index = world.timers.indexOf(timer);
            if (index >= 0) {
                world.timers.splice(index, 1);
            }
        },
    });
    return world;
}

// ---- Auto: button

// The draft is asked for at the final transcript, with no wait, as a draft.
let w = page();
w.wait(1000);
w.live("When could you");
w.wait(500);
w.final("When could you start?");
assert.deepEqual(w.requests, [{ at: T0 + 1500, draft: true, upTo: T0 + 1500 }]);
assert.equal(w.auto.actionId, "a1");
w.wait(5000);
assert.equal(w.requests.length, 1); // the quiet-moment timer does not ask a second time
w.answer();
assert.equal(w.auto.actionId, null);
w.wait(5000);
assert.equal(w.requests.length, 1); // nothing new was said

// The interviewer goes on: the draft in flight is dropped, and the next final asks for everything.
w = page();
w.final("So the role is mostly people management.");
w.wait(300);
w.live("And"); // one or two words can be a "yep": not yet
assert.deepEqual(w.cancelled, []);
w.wait(200);
w.live("And before we finish");
assert.deepEqual(w.cancelled, ["a1"]);
assert.equal(w.auto.actionId, null);
w.wait(1000);
w.final("And before we finish, do you have any questions?");
assert.equal(w.requests.length, 2);
assert.equal(w.requests[1].at, T0 + 1500);
assert.equal(w.requests[1].upTo, T0 + 1500);
w.answer();
assert.equal(w.auto.draftedUpTo, T0 + 1500);

// A dropped draft never counts as "the model looked": the same speech is asked for again even
// when what followed was only noise that the recognizer threw away (an empty final).
w = page();
w.final("When could you start?");
w.live("some noise here");
assert.deepEqual(w.cancelled, ["a1"]);
w.final("", true);
assert.equal(w.requests.length, 2);

// "Okay." after the question does not drop the draft, and is nothing new to ask about.
w = page();
w.final("When could you start?");
w.wait(400);
w.live("Okay");
w.wait(100);
w.final("Okay.", true);
assert.deepEqual(w.cancelled, []);
assert.equal(w.requests.length, 1);
w.answer();
w.wait(5000);
assert.equal(w.requests.length, 1);

// A short question is not a filler: "Why?" drops the draft.
w = page();
w.final("I see that you left in October.");
w.live("Why?");
assert.deepEqual(w.cancelled, ["a1"]);

// While an answer asked for by hand is being written, nothing is asked; it is asked when that ends.
w = page();
w.busy = true;
w.final("And what about testing?");
assert.equal(w.requests.length, 0);
w.busy = false;
w.auto.resume();
assert.equal(w.requests.length, 0); // after a quiet moment, not at once
w.wait(AUTO_SETTLE_MS);
assert.equal(w.requests.length, 1);

// A second final while a draft is in flight (the recognizer cut one speech in two with no live
// text in between): the draft is kept, and the rest is asked for when it ends.
w = page();
w.final("Tell me about your team.");
w.wait(200);
w.final("And how big was it?");
assert.equal(w.requests.length, 1);
assert.deepEqual(w.cancelled, []);
w.answer();
w.wait(AUTO_SETTLE_MS);
assert.equal(w.requests.length, 2);
assert.equal(w.requests[1].upTo, T0 + 200);

// A manual request wins: the draft in flight is dropped and the timer forgotten.
w = page();
w.final("When could you start?");
w.auto.cancel();
assert.deepEqual(w.cancelled, ["a1"]);
w.wait(5000);
assert.equal(w.requests.length, 1);

// Nothing was sent (no speech to answer): no draft is in flight.
w = page();
w.refuse = true;
w.final("When could you start?");
assert.equal(w.auto.actionId, null);

// A failed draft did not look at the speech: the next quiet moment asks again.
w = page();
w.final("When could you start?");
w.auto.finish(false);
w.live("");
w.wait(AUTO_SETTLE_MS);
assert.equal(w.requests.length, 2);

// ---- Auto: show writes on the screen by itself, so it waits for a quiet moment.
w = page("show");
w.final("So the role is mostly people management.");
assert.equal(w.requests.length, 0);
w.wait(600);
w.live("And before we finish"); // went on: the timer starts again, nothing to drop
w.wait(1000);
assert.equal(w.requests.length, 0);
w.final("And before we finish, do you have any questions?");
w.wait(AUTO_SETTLE_MS - 1);
assert.equal(w.requests.length, 0);
w.wait(1);
assert.deepEqual(w.requests, [{ at: T0 + 1600 + AUTO_SETTLE_MS, draft: false, upTo: T0 + 1600 }]);
w.live("one more thing I wanted");
assert.deepEqual(w.cancelled, []); // in flight to the screen: only a manual request drops it

// ---- Auto: off asks for nothing; switching it on starts from what is unanswered.
w = page("off");
w.final("When could you start?");
w.live("and also");
w.wait(5000);
assert.equal(w.requests.length, 0);
w.mode = "button";
w.auto.restart();
w.wait(AUTO_SETTLE_MS);
assert.equal(w.requests.length, 1);

console.log("all auto draft checks passed");
