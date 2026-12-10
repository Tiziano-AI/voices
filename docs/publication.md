# Publication

`voices.store.publication` makes every change to a library or outputs folder: a voice saved, overwritten or deleted,
a render or an exported take. Every caller goes through it: the command line, the Studio's direct saves and every
job stage that publishes ([jobs](jobs.md)). This page owns what a publication's record promises and what recovery
acts on. The exact order of effects lives in the module docstrings (`publication_render`, `publication_library`) and
is pinned by the traces in `tests/test_publication_effects.py`.

## The record

Each root keeps a journal, `<root>/.publications/`: a lock that serializes every publication in that root, and one
`<publication_id>.json` record per publication that has begun and not finished, or that finished and keeps a receipt
for its caller (`keep_receipt`). A record is `staging` (names reserved, nothing visible yet), `committing` (everything
staged is durable; the commit point), `cleaning` (published; only hidden leftovers remain) or `done` (a receipt).

A record never says more than the disk holds durably. Each state follows a flush of every folder whose names it
depends on: a render flushes its voice's output folder and the outputs root before it commits, at every attempt, so a
folder made by an attempt whose flush failed is flushed again; a rename or link is flushed before the record moves
on, also when recovery finds it already made. While a folder refuses to be flushed the record stays where it was and
the caller gets the disk's error with a note that the publication stays recorded; a job stage then stays
`publishing` and its queue pauses.

A delete names the generation of the voice its caller read (`VoiceRecord.generation`, the digest of the whole
record). It reads the voice through the one folder descriptor whose identity it records, and refuses
(`publication_conflict`), untouched, a voice saved again under that id since.

## What recovery acts on

Every publication first finishes or undoes the unfinished ones in its root; `recover()` does the same on its own and
raises naming every one it had to leave, and `recover_each()` returns those beside what it resolved. Committed work
is finished, uncommitted work undone. Recovery acts on a record only once it reads whole and consistent:

- one regular file, read without following a symlink, at most 1 MiB, with no field Voices does not write, whose id is
  its file name;
- every name in it is one name in its folder: a voice id (letters, digits, `-` and `_`, no separator or `..`), and
  for a render a canonical `<timestamp>__<slug>[-N].wav` whose sidecar is the same stem's `.json`;
- its fields agree with each other: a voice saved under its own id, a render's draft for the voice it names, and the
  digest of what it publishes recomputed from what it records (a render's draft and WAV digest; a saved voice, its
  reference digest and whether it overwrites; the deleted voice's id and generation);
- its state fits its kind: a delete is never `staging`, a render never `cleaning`; past `staging`, the identities of
  what it staged are recorded; a save that does not overwrite replaces nothing.

A record that fails stays as it is and is named, with the first field it fails on. No publication runs in that root
until it reads whole or is gone, and a Studio start shows it ([Start](#start)).

A staged object is this publication's own only when its identity (device and inode) is the one its record holds.
A publication creates each staged file or folder empty and records its identity before writing a byte into it, so
undoing removes a staged name only when it holds that object (a staged voice holding nothing but `reference.wav`,
`reference.txt` and `voice.json`), or, before the identity was recorded, when it is still an empty file or folder.
Anything else at a staged or final name, a symlink included, is left alone and named.

These checks cannot tell a forged record from a real one when it is consistent and names identities a person copied
from the disk, and they check before they act by name in a folder: a writer that ignores the journal's lock can still
change a name between the two.

## Receipts

A caller that may repeat a publication after a crash asks for `keep_receipt` and calls `forget()` once it has
recorded the result; `release()` drops every receipt beneath a stem as its owner goes, and `forget_older()` the
finished ones beneath a stem last written before a time (the Studio's deletes, `delete.<key digest>`, after 24 hours). Repeating an id returns the
first publication; one used for different content is refused. A repeat whose own record recovery undid (the voice an
overwrite was told to replace changed) raises that refusal and never begins again. `receipt()` says where one
publication stands without acting; `published()` settles it first.

A job stage publishes as `<job>.<stage>` with a receipt. A disk that refuses a write pauses the queue. Any other
failure settles the stage's own publication: the stage is `done` with the result read from the receipt when it was
published, `failed` ("Nothing of it was published.") only when nothing was, and stays `publishing`, with the queue
paused and saying which save waits, while the publication committed and cannot be finished yet or its record cannot
be used. A job is never told failed for output it published, and nothing is published twice.

## Start

Every Studio and service recovers its library and outputs before it takes any work: the job runner does it as the
Studio is built, while the Mac Studio holds its pair's `studio.lock` ([Studio jobs](studio-jobs.md)) and the DGX
Spark service its service lock ([service](spark-service.md)). Nothing refuses to start. A publication recovery has
to leave is listed in `GET /api/service` under `queue.problems` (its record and, in plain words, why and what to do)
for as long as its record is there, and the Studio page shows it; the library and outputs still read. A folder
recovery cannot use at all (its journal is not a folder, or the disk refuses) is listed by folder while its journal
holds any record.
