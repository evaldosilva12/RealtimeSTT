# Interview Copilot Overlay

Desktop overlay version copied from `example_interviewcopilot_v2`.

This version keeps the Python STT/LLM backend and adds an Electron shell with:

- a normal control window for setup, profiles, audio and full responses;
- an always-on-top overlay window for meeting/interview use;
- global shortcuts for showing the overlay, pass-through mode and lock mode;
- automatic backend startup on WebSocket port `8015`.

## Setup

1. Install Node dependencies once:

```powershell
cd C:\wamp64\www\RealtimeSTT\example_interviewcopilot_overlay_improved
npm install
```

2. Start the desktop app:

```powershell
npm start
```

Electron starts `python server.py` automatically. It first tries
`venv\Scripts\python.exe` inside this folder, then
`..\venv\Scripts\python.exe`, then `python` from PATH.

Backend setup: see `requirements.txt` (torch must be the `cu121` build).

## Meeting recording

Audio menu > choose my microphone > **Record meeting**. The server saves two WAV files in
`recordings/<date_time>/`: `me_*` (my microphone) and `them_*` (the input started with **Start input**
or **Screen audio**). The status line shows the level of both sides and warns when one has no audio.
My voice is not sent to the live transcript or to the answers.

After the meeting, run `transcribe_last_meeting.bat`. It writes `transcript.md` in the same folder, with
both sides in spoken order. Use headphones: without them my microphone also records the other people.

## Windows Shortcuts

- `Ctrl+Shift+O`: show/hide overlay.
- `Ctrl+Shift+P`: toggle click pass-through.
- `Ctrl+Shift+C`: focus/open control window.
- `Ctrl+Shift+L`: lock/unlock overlay movement and resize.
- `Ctrl+Shift+1`: Answer (last 4 transcript items). Works in pass-through mode.
- `Ctrl+Shift+2`: Quick answer.
- `Ctrl+Shift+3`: clear the current answer (cancels it if still running).
- `Ctrl+Shift+4`: question to ask the interviewer.
- `Ctrl+Shift+Up` / `Ctrl+Shift+Down`: scroll a long answer.
- `Ctrl+Shift+5`: one sentence per line (easier to read aloud).
- `Ctrl+Shift+6` / `Ctrl+Shift+7`: smaller / larger answer text (14-24 px, remembered).
- `Ctrl+Shift+8`: auto draft: button / show / off (also the "Auto" button in the overlay).
- `Ctrl+Shift+9`: show the previous answer (the last 5 are kept; press again to go further back).
- `Alt+Shift+1` to `Alt+Shift+4`: open the prepared answer offered in that position (see Answer bank).

Auto draft (remembered): when the interviewer stops, the overlay asks for an
answer by itself. In `button` mode it asks as soon as the recognizer closes the
speech, and cancels that draft if the interviewer goes on (a "yep" or "okay"
does not count); the next closed speech asks again for all that was said. In
`show` mode, which writes on the screen by itself, it first waits for about
1.4 s of quiet. The model decides if a question was
asked; if not, nothing changes on screen and that speech is kept for the next
draft. Any manual action (Ask, Clarify, a card click, a prepared answer)
cancels the draft in progress. Only the overlay drafts, so the control window
never duplicates requests. Three modes:

- `button` (default): the answer waits as a green button at the right of the
  prepared answers ("Answer" + the title of the prepared answer, or the
  question). What I am reading is not replaced. Answer, Quick, `Ctrl+Shift+1`
  or a click on the button shows it at once, with no wait. When the
  interviewer says more than a "yep" after it was written, the button goes
  away and the next pause brings a new one. A draft that was
  not opened is stored apart (status `draft`) and is not part of the interview
  for the next prompts, the replay or the retold answers.
- `show`: the answer is put on screen when it is ready (as before).
- `off`: nothing is asked by itself.

While Auto is on, the quick local search offers a prepared answer only when it
is sure (the question and the words both fit, or a very close question). With
Auto off it also offers the weaker matches, as before.

Noise from the recognizer is dropped at the server: a speech that is nothing
but "Thank you.", "Thanks for watching!", "Mm-hmm." and the like (the list is
`PHANTOM_SPEECH` in `stt_service.py`) is not shown, not stored and not sent to
the model. "Okay." and "Yes." are kept: they can be a real reply.

The overlay opens where it was left, with the same size (saved in
`overlay-window.json` in Electron's user data folder; delete it to go back to
the default place). It is pulled back on screen if the monitors changed.

Answer covers what the interviewer said since the last answer was requested. If
nothing new arrived, it answers the latest speech again. A reply of "no question
yet" gives that speech back to the next Answer. A line above the answer shows
which question it is for.

When I ask for an answer myself (Answer, Quick, a click on a speech) and the
interviewer asked nothing, the reply is a short comment I can make on what
they said: two or three sentences, sometimes with a question back. The line
above it then starts with "Comment on:" and the bar at the left is blue. Auto
draft still shows nothing when no question was asked, and only a filler
("okay", "thanks") still gets "no question yet".

The transcript at the bottom shows every speech in full, oldest first, with
the speech going on now as the last card. Speech that already got an answer
is dimmed. A click on a card answers that whole speech. One or two word
fillers ("Okay.", "Thank you.") are left out. The overlay opens 720 px tall
(less on a small screen). When the speech going on now needs more room than
the transcript has, the window grows downward, at most to the bottom of the
screen, and the answer above keeps its size and place. It shrinks back when
that speech got an answer, when a new speech starts after a pause, or after
45 seconds. Resizing the window by hand sets the height it goes back to.

A click on the speech that is still coming in (or a prepared answer opened at
that moment) answers what was heard until then. When the final transcript of
that speech brings at least four more words, a line under the answer shows what
was added ("+ Then asked: ...") and what to say about it is written below. The
answer you are reading is not changed, and nothing is added when the rest asks
nothing new. A wrong word in the live text that the final text corrects is not
detected.

A small dot next to the overlay title shows connection health (green ready,
amber starting, red problem). Hover it for details. If a shortcut is already
taken by another app, the dot turns amber and lists it.

When pass-through or lock mode is enabled, a small always-clickable control
strip appears near the overlay so those modes can be turned off with the mouse.
The main setup dialog also includes an overlay transparency slider.

## Manual Backend Debug

For backend-only debugging:

```powershell
cd C:\wamp64\www\RealtimeSTT
venv\Scripts\activate
cd example_interviewcopilot_overlay_improved
$env:INTERVIEW_COPILOT_WS_PORT = "8015"
python server.py
```

Then open either:

```text
http://localhost/RealtimeSTT/example_interviewcopilot_overlay_improved/
```

or the Electron app with `npm start`.

## Defaults

- WebSocket: `ws://localhost:8015`
- Live answer model: `gpt-6-luna` (reasoning effort `none`)
- Improve model: `gpt-6.1-sol` (reasoning effort `low`)
- Groq fallback model: `openai/gpt-oss-20b`
- Setup model (internal profile): `gpt-4.1-mini`

GPT-6 models do not accept `temperature` or `max_tokens`; `llm_service.py`
sends `max_completion_tokens` and `reasoning_effort` for them. Override the
effort with `OPENAI_REASONING_EFFORT` (Sol does not accept `none`).

## Prompt layout

`prompt_builder.py` builds two messages. `system` is stable per profile
(rules, resume, cover letter, job description, guardrails from the profile's
"additional instructions") so the provider can cache it. `user` carries the
whole interview so far (everything the interviewer said and every answer that
was suggested, oldest first), then the interview notes, the selected text and
the task. Profile data is never truncated, and the interview is only trimmed
after about 80,000 characters (well over one hour). An answer that the provider
reports as cut off at the output limit is not shown as complete: the next
model in the chain is tried. The server log prints the first token time and
cached tokens for each OpenAI answer.

Two profile fields adapt the answers to the round. "Interview type" (HR
screening, hiring manager or team, technical, director/executive) adds a block
to `system` that says who is listening and how deep to go, plus a one-line
reminder next to the task. "Extra facts" holds true facts that are not on the
resume (salary expectation, start date, location, project details) and counts
like the resume. Without a salary or date there, the answer stays open and
gives no number. Use Duplicate to keep one profile per round.

"Prepared answers" holds answers you wrote and rehearsed: a question (a few
words are enough), then your answer on the next lines. They go into `system`
as `<prepared_answers>`, so they are cached and need no extra request. When the
interviewer asks one of them, in any wording, the model gives your text back
almost word for word; for other questions it copies their voice. There are two
boxes: one for this interview (company, role, salary) and one shared by every
interview (answers about yourself). The shared one is stored once, in
`app_state`, and saving it in any profile changes it for all of them.
`replay_session.py --prepared file.txt` tries a list of answers on a recorded
session without saving it to any profile.

## Answer bank

"Answer bank" (interview setup) imports a JSON list of questions with your
rehearsed answers: `[{"id", "title", "category", "question", "variants",
"answer"}]`; only `question` and `answer` are required. Choose "This interview
only" or "Every interview"; the file replaces the bank of that place, and on
the same id the interview wins. Duplicate copies the bank with the interview.
It works next to the two "Prepared answers" boxes, which stay as they were.

The bank is used in two ways:

- While the interviewer speaks, `answer_bank.py` searches the bank locally on
  every transcript update (a small embedding model in `models/` plus shared
  words; a few milliseconds, no request). The overlay offers up to four
  entries above the answer. `Alt+Shift+1` to `Alt+Shift+4`, or a click, shows
  that entry exactly as you wrote it. Nothing is opened by itself, and the
  answer on screen never changes until you ask. For a question with several
  parts, the best entry of each part comes first, in spoken order. Entries you
  already gave in this session are marked "(said)". A button keeps its place
  and its number while the same stretch of speech goes on: nothing is
  reordered or taken away. When the four places are taken, a new entry replaces
  the one that stopped fitting first (never a button younger than 6 seconds)
  and lights up for a moment. A weak match is offered only after the search
  kept finding it for 2.5 seconds, or when the speech ends. The buttons are
  cleared when speech that got an answer is followed by new speech with options
  of its own. Long speech without punctuation is searched in windows of 24
  words.
- Answer, Quick and Auto send only the ids and questions of the bank in
  `system` (`<answer_bank>`), plus the full text of the five nearest entries
  in `user`. When the question has an entry, the model replies with a marker
  such as `[[leaving-908]]` and the app shows the stored text in its place,
  word for word; two or three markers for a question with several parts. When
  no entry fits, it writes the answer as before.

The answer model does not always use an entry that fits: on some runs it
writes its own answer for a question I have rehearsed. So every answer request
runs next to a second, small request, the entry picker (`PICK_SYSTEM` in
`prompt_builder.py`): it sees the question, the ids with their questions and
hand-written variants, and the ids already given, and replies with ids or
`none`. It is asked only when the answer model starts to write an answer of
its own (not for a marker, "no question yet" or a comment). When it names an
entry that was not given yet, that entry is shown and the written text never
reaches the screen. The written answer waits at most 1.2 seconds for it. The
picker reads the hand-written variants, so a question it misses is fixed by
adding the interviewer's wording as a variant of the entry.

An entry is given once. When the model points at an entry that I already gave
for an earlier question, the app refuses it and asks once more for an answer
written for the new question (the entry stays open for the speech it was opened
in, and for asking again about the same question). Entries given together are
shown without the sentences that repeat each other; when they are still longer
than the interview type allows (120 words for an HR screening), the model
shortens them using my own sentences, and a result that is not made of my words
is thrown away. A reply that is only markers is held back until it is complete,
so none of this flashes on screen.

Late in a long interview the model sometimes retells an entry in its own
words in place of the marker, mostly when the entry is longer than the length
rules of the interview type. When the local search is sure of the entry for
that question (score 0.8 or more), the entry was not given yet and at least 60%
of the words of the reply are words of the entry, the app shows the stored text
in its place. On screen, the shorter text is replaced when the answer ends.

The local search is a first guess: it misses questions that are worded very
differently and can offer a wrong entry. Answer is the safe path. "Write other
wordings" asks the model once for five other ways to ask each question (one
request per 30 questions, about a minute) and adds them to the search only.

`evaluate_bank.py bank.json cases.json [--variants file] [--llm]` measures
both paths on a list of test questions. `tests/test_answer_bank.py` checks the
bank without speech recognition or model calls. `tests/simulate_interview.py`
runs the server without speech recognition on a temporary database, so the
overlay can be tried by typing what the interviewer says. With
`--session [id] [--speed 3] [--from seconds]` it plays what the interviewer
said in a recorded session, with the interview and the bank that are active
now, on a copy of the database. To watch it in the real overlay, start the
desktop app with `INTERVIEW_COPILOT_NO_BACKEND=1` so it does not start its own
server. `node tests/test_bank_slots.mjs` checks the buttons of the overlay.

Without the files in `models/all-MiniLM-L6-v2` (`tokenizer.json`,
`model_quantized.onnx`; Apache-2.0, from Xenova/all-MiniLM-L6-v2) the search
uses shared words only and the setup dialog says so.

To keep answers from repeating, `user` also carries a short list of the words
and names (tools, systems, clients) that already appear in three or more
suggested answers (`<said_too_often>`, built in `prompt_builder.py`). Employer
names, the words of the current question and the role and company of the
interview are never listed. When the selected text starts with a question that
the last answer already covered, only the new part is sent as the question.

After a round, "Add session summary" (interview setup, under Previous
interview context) writes a short record of a session: what they asked, what
you told them, what they told you. The list next to the button has the last 20
sessions in which answers were given, newest first, so the round of this
company can be chosen when another interview or a test came after it. Review it, save, and duplicate the interview
for the next round so the answers stay consistent with the earlier one.

`replay_session.py` requests every answer of a recorded session again with the
current prompts, on a temporary copy of the database, and compares the recorded
and the new answers (most repeated words and names, `--count` patterns, and a
side-by-side file in `replay_results/`). Use it after changing a prompt. Pass
`--profile` when the session was recorded with another interview.

`compare_prompts.py` re-runs a fixed set of interview questions across models
and guardrails (the profile's own versus a fixed set) and writes
`compare_results/`. Every config uses the same prompt layout.

## Live Interview Reliability

The control window and overlay include a `Quick` action for faster, shorter
answers. Quick mode sends the same context and caps the response length
(at most 90 words).

Optional `.env` knobs:

```text
OPENAI_TEXT_MODEL=gpt-4.1-mini
OPENAI_IMPROVE_MODEL=gpt-5.4-mini
GROQ_API_KEY_2=...
OPENAI_API_KEY=...
LLM_REQUEST_TIMEOUT_SECONDS=30
LLM_FIRST_WAIT_NOTICE_SECONDS=10
```

Live answers use OpenAI first when `OPENAI_API_KEY` is available, then fall back
to Groq key 1 and Groq key 2 with the same `openai/gpt-oss-20b` model. Improve
answers use `OPENAI_IMPROVE_MODEL`. The UI also shows the planned model chain,
actual answering model, and estimated prompt tokens in `Context used`.

## Notes

This folder was intentionally copied with local runtime files such as `.env`,
SQLite data, logs and caches. The `.gitignore` keeps those files out of Git
unless explicitly changed later.

## My questions for the interviewer

A prepared answer that is a list of questions (two or more lines that end with a question mark, for example the answer to "Do you have any questions for us?") is asked one question at a time. When it is opened, the answer area shows only the first question, and a list under it shows the plan. After the interviewer answers, Answer (or the ready button of Auto) gives one short sentence that picks up what they said, then the next question. Questions that the interviewer already answered in passing are struck out and not asked. If the interviewer asks me something in the middle, the answer is written as usual and the plan goes on afterwards.

The plan is mine to change at any time, in the list: click a question to ask it now, the arrows move it up or down, the check marks it as already answered, the cross takes it out ("do not ask"), and the round arrow puts it back. "Done" closes the list. The code is in `my_questions.py` (plan and prompt), `actions.py` (`_questions_turn`, `question_command`) and `js/my_questions.js` (the list).

Checks: `python tests/test_my_questions.py` (no model calls) and `python tests/audio_my_questions.py tests/my_questions_scenario.json tmp/myq_audio` (spoken scenario through the real recognizer and model, on a copy of the database; `--typed` skips the recognizer).
