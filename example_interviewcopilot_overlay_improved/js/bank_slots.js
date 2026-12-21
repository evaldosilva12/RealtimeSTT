// Prepared answers offered in the overlay, as buttons that keep their place.
//
// The server sends, for the speech that is being heard, the entries that fit it right now. That list
// changes while the interviewer talks. Here each entry gets a slot (button 1, 2, 3, 4) and stays in
// it: nothing is reordered and nothing is taken away while the same stretch of speech goes on.
// When the slots are full, a new entry takes the place of the one that stopped fitting first, and
// never of a button that came on screen a moment ago: there is time to read each one.
// The buttons are cleared only when speech that got an answer is followed by new speech with
// options of its own.

const HOLD_EVENTS = 2; // an entry of the current speech must be gone for this many updates before it is replaced
const MIN_SHOW_MS = 6000; // a button stays at least this long

export function createBankSlots(max = 4) {
    const slots = []; // { option, utteranceId, seenAt, addedAt, shownAt }
    const answered = new Set(); // utterance ids that already got an answer
    let tick = 0;
    let lastUtteranceId = "";
    let lastEvent = null;

    function update(event, openId = "", now = Date.now()) {
        tick += 1;
        lastEvent = event;
        const utteranceId = event.utterance_id;
        const incoming = event.options || [];
        const before = slots.map((slot) => `${slot.option.id}:${slot.option.used ? 1 : 0}`).join("|");
        lastUtteranceId = utteranceId;

        if (incoming.length && !answered.has(utteranceId) && answered.size) {
            for (let index = slots.length - 1; index >= 0; index -= 1) {
                if (answered.has(slots[index].utteranceId)) {
                    slots.splice(index, 1);
                }
            }
            answered.clear();
        }

        const incomingIds = new Set(incoming.map((option) => option.id));
        for (const option of incoming) {
            const known = slots.find((slot) => slot.option.id === option.id);
            if (known) {
                known.option = { ...option, used: Boolean(option.used || known.option.used) };
                known.utteranceId = utteranceId;
                known.seenAt = tick;
                continue;
            }
            const slot = { option: { ...option }, utteranceId, seenAt: tick, addedAt: tick, shownAt: now };
            if (slots.length < max) {
                slots.push(slot);
                continue;
            }
            const replaceable = slots
                .map((item, index) => ({ item, index }))
                .filter(({ item }) => (
                    !incomingIds.has(item.option.id)
                    && item.option.id !== openId
                    && now - item.shownAt >= MIN_SHOW_MS
                    && (item.utteranceId !== utteranceId || event.final || tick - item.seenAt >= HOLD_EVENTS)
                ))
                .sort((a, b) => a.item.seenAt - b.item.seenAt);
            if (replaceable.length) {
                slots[replaceable[0].index] = slot;
            }
        }
        return before !== slots.map((slot) => `${slot.option.id}:${slot.option.used ? 1 : 0}`).join("|");
    }

    // True when an entry of the latest update still waits for a slot (every button is too new to go).
    function waiting() {
        return Boolean(lastEvent?.options?.some((option) => !slots.some((slot) => slot.option.id === option.id)));
    }

    function retry(openId = "", now = Date.now()) {
        return lastEvent ? update(lastEvent, openId, now) : false;
    }

    // Speech that got an answer keeps its buttons until newer speech brings its own.
    function markAnswered() {
        for (const slot of slots) {
            answered.add(slot.utteranceId);
        }
        if (lastUtteranceId) {
            answered.add(lastUtteranceId);
        }
    }

    function markUsed(ids) {
        for (const slot of slots) {
            if (ids.includes(slot.option.id)) {
                slot.option.used = true;
            }
        }
    }

    // Left to right. `isNew` is true for a button placed by the latest update.
    function options() {
        return slots.map((slot) => ({ ...slot.option, utteranceId: slot.utteranceId, isNew: slot.addedAt === tick }));
    }

    return { update, waiting, retry, markAnswered, markUsed, options };
}
