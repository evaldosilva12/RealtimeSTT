// Checks for the prepared-answer buttons of the overlay (js/bank_slots.js). Run from the app folder:
//     node tests/test_bank_slots.mjs
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import path from "node:path";

const file = path.join(path.dirname(process.argv[1]), "..", "js", "bank_slots.js");
const { createBankSlots } = await import(pathToFileURL(file).href);

const option = (id) => ({ id, title: id, part: "heard", used: false });
const event = (utterance, ids, final = false) => ({ utterance_id: utterance, final, options: ids.map(option) });
const ids = (slots) => slots.options().map((item) => item.id);

// A button keeps its place while the speech goes on, whatever order the server sends.
let slots = createBankSlots(4);
slots.update(event("u1", ["a", "b"]), "", 0);
slots.update(event("u1", ["c", "b", "a"]), "", 1000);
assert.deepEqual(ids(slots), ["a", "b", "c"]);
slots.update(event("u1", ["c"]), "", 2000); // a and b no longer fit: they stay
slots.update(event("u1", [], true), "", 3000); // so does everything when the speech ends with no match
assert.deepEqual(ids(slots), ["a", "b", "c"]);

// Full row: a new entry replaces in place the one that stopped fitting first, never a fresh button.
slots = createBankSlots(4);
slots.update(event("u1", ["a", "b", "c", "d"]), "", 0);
slots.update(event("u1", ["b", "c", "d", "e"]), "", 1000);
assert.deepEqual(ids(slots), ["a", "b", "c", "d"]); // every button is too new
assert.equal(slots.waiting(), true);
slots.update(event("u1", ["c", "d", "e"]), "", 3000);
assert.equal(slots.retry("", 7000), true);
assert.deepEqual(ids(slots), ["e", "b", "c", "d"]); // a went first: it was gone the longest
assert.equal(slots.waiting(), false);

// The button whose answer is on screen is not replaced.
slots = createBankSlots(2);
slots.update(event("u1", ["a", "b"]), "", 0);
slots.update(event("u2", ["c"]), "a", 10000);
assert.deepEqual(ids(slots), ["a", "c"]);

// After an answer, the buttons stay until newer speech brings its own.
slots = createBankSlots(4);
slots.update(event("u1", ["a", "b"]), "", 0);
slots.markAnswered();
slots.markUsed(["a"]);
slots.update(event("u1", ["a", "b", "c"], true), "", 1000); // the same speech goes on
assert.deepEqual(ids(slots), ["a", "b", "c"]);
assert.equal(slots.options()[0].used, true);
slots.update(event("u2", []), "", 2000);
assert.deepEqual(ids(slots), ["a", "b", "c"]);
slots.update(event("u2", ["d"]), "", 3000);
assert.deepEqual(ids(slots), ["d"]);

console.log("all bank slot checks passed");
