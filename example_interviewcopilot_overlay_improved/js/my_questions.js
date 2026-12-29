// My questions for the interviewer, as a small list under the answer (see my_questions.py).
//
// The server keeps the plan and sends it whole in every "myq.state" event. The question to ask now
// is the first row and is also what the answer area shows. Here I can change the plan by hand:
// click a question to ask it now, move it up or down, take it out ("do not ask"), mark it as
// already answered, or put one back.

const TOOLS = {
    open: [
        ["myq.move", "\u2191", "Ask earlier", { steps: -1 }],
        ["myq.move", "\u2193", "Ask later", { steps: 1 }],
        ["myq.done", "\u2713", "Already answered: do not ask"],
        ["myq.skip", "\u2715", "Do not ask this one"],
    ],
    answered: [["myq.restore", "\u21ba", "Ask it after all"]],
    skipped: [["myq.restore", "\u21ba", "Ask it after all"]],
};

// What to show: the question on screen first, then the others still to ask in my order, then the
// ones that are out (answered or taken out), dimmed.
export function orderForDisplay(state) {
    const items = state?.items || [];
    const current = items.find((item) => item.id === state.current && item.status === "open");
    const waiting = items.filter((item) => item.status === "open" && item !== current);
    const out = items.filter((item) => item.status !== "open");
    return [...(current ? [current] : []), ...waiting, ...out];
}

export function createMyQuestions(container, send) {
    const title = document.createElement("span");
    title.className = "myq-title";
    const close = document.createElement("button");
    close.type = "button";
    close.className = "myq-close";
    close.textContent = "Done";
    close.title = "Close my questions";
    close.addEventListener("click", () => send("myq.close", ""));
    const head = document.createElement("div");
    head.className = "myq-head";
    head.append(title, close);
    const list = document.createElement("ol");
    list.className = "myq-list";
    container.append(head, list);

    function row(item, isCurrent) {
        const line = document.createElement("li");
        line.className = `myq-item is-${item.status}${isCurrent ? " is-current" : ""}`;
        const text = document.createElement("button");
        text.type = "button";
        text.className = "myq-text";
        text.textContent = item.text;
        text.title = isCurrent ? item.text : `Ask this one now: ${item.text}`;
        text.addEventListener("click", () => send("myq.pick", item.id));
        const tools = document.createElement("span");
        tools.className = "myq-tools";
        for (const [type, label, hint, extra] of TOOLS[item.status] || []) {
            const button = document.createElement("button");
            button.type = "button";
            button.textContent = label;
            button.title = hint;
            button.addEventListener("click", () => send(type, item.id, extra || {}));
            tools.appendChild(button);
        }
        line.append(text, tools);
        return line;
    }

    return {
        update(state) {
            const items = orderForDisplay(state);
            container.hidden = !state?.active || !items.length;
            if (container.hidden) {
                return;
            }
            const left = items.filter((item) => item.status === "open").length;
            title.textContent = `My questions \u00b7 ${left} to ask`;
            list.replaceChildren(...items.map((item) => row(item, item.id === state.current)));
        },
    };
}
