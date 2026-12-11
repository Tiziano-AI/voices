# Voice design

`voices design` turns a description (`--instruct`; the Studio's **Voice
design**) and one spoken line (`--text`; **Reference text**) into a saved
voice. The description is read once, to make a single recording of that line.
The recording and its line are then the voice: every later `say`, `render` and
preview continues from them, and the description is never used again, though
it is kept with the voice. So the description decides who is speaking, once,
and the line decides how they usually sound, for good.

## Start from the use

Before writing either, know who speaks, to whom, where it will be heard, in
which language, and what will actually be said. Take these from the request
and what came with it, keep the person's own words for their world, and ask
once for whatever is missing and would change the voice, usually a few lines
of the real text. If the person leaves a point open, say what you assumed in
one line and go on. If there is no text yet, write a line of the kind the
voice will say and tell the person it stands in for theirs. When they can
send their own line, it is worth the wait: the voice keeps the line it was
made from.

## The description

Say who the listener should hear and how they speak in that moment. Two kinds
of detail do the work:

- Who it is: a man or a woman, roughly how old, how low or high the voice
  sits. The use usually decides these, because someone would really be
  speaking there; when it does not and the person has no preference, choose
  and say that you chose. A voice that will be heard next to another, a
  co-host or a cast, should be easy to tell from it. What you leave open,
  each take settles differently.
- How they speak there: how close, how loud, how quick, how much warmth or
  weight the words carry, how the sentences run.

The [hosted guidance](https://www.alibabacloud.com/help/en/model-studio/voice-design-user-guide)
asks for specific, perceptual, original descriptions. The situation is how you
find them: it tells you which details are true here, where a list of
adjectives could belong to any voice. A few sentences are enough.

Describe the voice, not the sounds around it. The place can frame how they
speak; what would be heard there stays out. A room's echo, a device,
background noise or something the speaker is doing can end up inside the
recording, and every later line inherits it. Let them decide how the voice
carries instead: "firm enough to carry across a workshop", not "over the
noise of the machines".

Describe an original voice. A role, a trade or a character is fine. A real
person's name or style is not, even when asked: offer an original voice with
the qualities they are after.

Write the description in English: the hosted guidance documents English and
Chinese descriptions only. Everything else comes from the voice's own language
and world.

## The reference line

Use a typical line of the real text, said the way most of it should sound, in
the voice's language. Whatever the line performs becomes the baseline, so a
climax, a whisper or an aphorism returns in every later line. Give the voice
room to settle: a full sentence or two, even when the real lines are a few
words. The line is saved as the recording's transcript without a check that
the recording says it, so keep it easy to say exactly as written and try the
hard names and numbers in auditions instead. The line and the description are
both stored in the library with the voice: keep names and private details out
of the description, and for a private text write a line of the same kind that
carries nothing private.

Set the language to the listeners' language: `--language` for one voice, each
row's `language` (or `design-batch --language`) for a pack. It defaults to
English, is saved, and every render defaults to it. Before generating, read
the dry run, which shows the exact description, line and language that will
be sent:

```bash
voices --json design --id <id> --name "<name>" --language <language> \
  --instruct "<description>" --text "<line>" --dry-run
```

## First answers

Some answers arrive before the use has been read. Each is right somewhere:

| First answer | Right when |
| --- | --- |
| A calm, warm adult narrator, clear and measured | long reading where the voice should disappear |
| Warm, unhurried and mid-range, whoever is speaking | the listener needs reassurance more than speed |
| A genre figure: radio host, wise storyteller, trailer voice | the voice is that character, reading that genre's text |
| One timbre word: thinner, darker, drier | correcting something you heard in a take |
| "Slow" as the pace | instructions the listener carries out step by step |
| English as the voice's language | the listeners speak English |
| A polished line as the reference | the voice will read prose like it |

Elsewhere, start from the use. A request that names one of these still takes
its details from its own text and listener.

## Three unlike uses

The people, the moods and the sentence shapes differ on purpose. What to copy
is where the details come from, not the wording: a phrase lifted from here is
a first answer too.

Safety notes read out before a warehouse shift. The first answer would be
"Authoritative, commanding male voice, crisp diction."

    --instruct "A shift supervisor in her forties reading the day's safety notes to the forklift drivers before they start. Mid-low and level, plain words in short phrases with a breath between them; firm enough to carry across the floor without shouting."
    --text "Aisle four stays closed until the racking is checked. Use the outside lane and keep your speed down past the dock doors."

The morning bulletin of a mountain refuge, for hikers who call before setting
out. The first answer would be "Deep male voice, calm and authoritative,
mountain guide."

    --instruct "The keeper of a mountain refuge, a man in his sixties, telling hikers the morning's conditions before they set out. Low and dry, in no hurry and with nothing to prove; he says the names of the trails clearly."
    --text "Il sentiero del passo è aperto. Più in alto la neve è dura fino a mezzogiorno: partite presto."
    --language Italian

A Saturday planetarium show for small children. The first answer would be
"Friendly, energetic young female voice, upbeat tone."

    --instruct "A woman in her twenties who runs the Saturday planetarium show, talking to the six-year-olds in the front row. Mid-high and bright, quick and close, with a smile in it; her sentences run on when something delights her."
    --text "Now look just above the trees, at the bright one that isn't twinkling. That's not a star at all, that's Jupiter, and tonight it has four tiny moons beside it."

## Listen and adjust

Play lines from the real text with `say` on a Mac (on DGX Spark, `render` them
and play the downloaded WAVs, or speak them in the Studio): an ordinary one, a long one, one with the hard names
or numbers, one where the mood turns. When the voice will be heard somewhere
else, `render` a WAV and play it there, or say that you could not: Mac speakers
are not earbuds or a car. Ask whether it sounds like
this person talking to this listener there, and whether it holds across
different lines.

Each design is one sampled take, and a take cannot be made again. A redesign
saves another voice, so it needs the person's go-ahead as the first one did.
When one misses:

- The person asked for a change, or the description missed (wrong age, wrong
  person, wrong distance): rewrite the description.
- The description still looks right and the take is just weak: design it
  again unchanged and compare the two.
- The right person in the wrong mood: change the reference line.
- Sounds like any narrator: the description says what the voice is, not who
  is speaking to whom, or the reference line is generic.
- Performs instead of speaking: the reference line is a showpiece, or the
  description gives the role's stock traits where this speaker and listener
  should be.
- Changes from line to line: the reference line is too short or unlike the
  rest of the text; use a fuller, more typical one.
- Wrong weight (thin, breathy, boomy): name the one quality to change.
- Misreads a name, number or term: write it in the text the way it is said.
  After design, the text is the only control left.

Change one thing per attempt, and design each attempt under a new id. Keep
the earlier takes until the person has chosen; removing one is theirs to
confirm. Replace an existing voice with `--overwrite` only when the person
asks for that voice to be replaced.

## Several voices

Give each voice its own speaker, listener or situation and its own reference
line from its own text; a shared line gives every voice the same way of
speaking. Write JSONL rows (`id`, `instruct`, optional `name`, `language`,
`text`; `design-batch` rejects other fields). Resolve `SKILL_ROOT` to the
directory holding this package's `SKILL.md`, as the host supplies it, then:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 "$SKILL_ROOT/scripts/voice_prompt_workbench.py" audit ./voices.jsonl
voices --json design-batch ./voices.jsonl --dry-run
```

The audit needs only Python's standard library. It checks that `design-batch`
can read each row, notes rows that share one reference line, and warns when a
description seems to name someone to imitate. That check reads words, not
people: it warns on any "imitate" or "mimic" wording and on capitalised
words where a name would stand ("like …", "in the style of …", "… voice"),
so it misses some names and flags some words that are not names. Describing
an original voice stays your rule to keep. Add `--default-text "<line>"` when the
pack relies on a shared `--text`; `audit --instruct "<description>"` checks
one description. The audit judges no style and cannot see the library: a
clean result does not mean the voices fit, or that an id is free. Listen to
the set side by side: two voices that could swap uses are one voice.
