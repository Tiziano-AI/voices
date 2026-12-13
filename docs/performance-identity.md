# Performance identity and local admission

One performance binds the actual text, language, reference and model to its
audio. Export preserves that occurrence rather than generating a replacement.

## Reference capture and inference

`library_store.load_voice_snapshot` anchors a directory descriptor and opens
metadata, WAV and transcript descriptors with `O_NOFOLLOW` before reading any
of them. `O_NONBLOCK` prevents a FIFO from hanging before regular-file checks.
The store validates schema/id, transcript agreement and the digest of those
captured WAV bytes, then owns them in memory through runtime admission and
inference. A staged overwrite/delete either leaves the original capture usable
or fails capture before synthesis. This does not promise transactions for
arbitrary external in-place writers. HTTP reference audition returns captured
bytes too, never a validated path reopened later.

On Mac, Base synthesis decodes bytes under `serialized_mlx_runtime()` through
`audio_io.read(BytesIO(...), dtype="float32", sample_rate=runtime.sample_rate,
nchannels=1)` and passes an MLX float32 array. It exhausts generation and
post-yield cleanup under the same lock.

The adopted mlx-audio 0.6.10 `_icl_cache` keys references by transcript, size
and sum: different waveforms can collide. The adapter clears this private cache
before every Base generation, retaining cached model weights. This is a narrow
upstream coupling to reassess on dependency changes, not another cache, a
model reload or a claim that an upgrade alone repairs the key.

New output drafts require `reference_text_sha256`, computed over the effective
UTF-8 transcript, alongside `reference_sha256`. Sidecars preserve both at
generation; historical missing provenance remains unknown/null, without edits.

## HTTP input contract

UI config includes `base_model_id/base_model_revision`. Voice summaries include
`reference_sha256/reference_text_sha256` and `generation`, the SHA-256 of the
whole saved record (its creation time included), worked out on reading and
never stored. `DELETE /api/voices/{id}?generation=&client_key=` deletes only
the voice its caller read as that generation, once per key: a voice saved again
under the id since is refused with 409 `publication_conflict` and left as it
is, and a repeat of the key (its answer lost) is answered 204 from the first
delete's receipt in the library's journal, kept 24 hours, never removing a
later voice. The page keeps a delete's key until the Studio answers it;
`voices delete` names the generation it read too. A preview stage's `clip` carries an
`input` object derived from the generation draft, with:

- `voice_id`, `text`, `language`
- `base_model_id`, `base_model_revision`
- `reference_sha256`, `reference_text_sha256`

A [preview job](studio-jobs.md), one voice or a compare of several,
accepts `expected_references`, a map from voice id to both reference digests,
`expected_languages`, a map to each observed effective language, and
`expected_model` (model id/revision). A render job accepts `expected_reference`
(both digests) and `expected_model`. The language precondition prevents a
changed saved default from silently changing a compared performance. Missing
expectations request current inputs; the bundled browser always supplies them.
The job compares them with the coherent capture/model selection at submit,
before inference. A mismatch fails that voice's stage with `input_conflict` and
a refresh instruction, not silent replacement; other stages still run, one
ordered stage per requested voice. Malformed requests are refused whole and
queue nothing. Reference-read I/O failures fail their stage with
`invalid_voice_entry` the same way. An open page can follow a retained job across a restart.
[Temporary takes](studio-jobs.md#kept-takes) can expire or be evicted early,
even with a page open.

The browser submits its exact trimmed text; the server returns its effective
normalized text. Conservative non-reuse when their normalization differs is
allowed; false reuse is not.

## Browser ownership

`useAuditionBoard` gives each performance card and attempt an opaque identity.
Freshness compares exact input fields against the latest observed library and
selection; changing a display name or ordering does not invalidate audio.
Returning to the original inputs restores freshness. **Refresh voices** observes
external changes without discarding session clips; this is not continuous
external-state monitoring.

Coverage counts distinct ready, pending, failed and unattempted targets.
Generation visits unattempted targets; failures require explicit retry. A late
response updates only its card and attempt, never recreates a removed card or
replaces a newer attempt. Playback belongs to `useAudioSession`, not generation
status.

`usePerformanceSession` owns stage preview/compare/export occurrences. Stage and
board retain original clips and successful download links across input edits.
While retained, noncurrent clips are playable and saveable as their original
performance, with original text and a reason they are not current. Remove/Clear
cannot discard a card while saving. Export always names its original job and
stage; a take the Studio no longer keeps fails without replacement synthesis. No persistent browser journal
or alternate audio store is introduced.

Compare retains each successful clip and export if another target fails. Retry
requests only failed or missing current inputs, without replacing ready current
clips. A failed replacement attempt retains the previous clip as original audio
with its own effective input, not as the attempted replacement. Failures leave
successful exports linked. Removing the last library voice does not hide retained
stage/compare/board work; it disables generation without a usable target.

## Local HTTP admission

`voices.edge.listener_gate` wraps every other layer, FastAPI's error handler
included, so every refusal happens before reference capture, inference or a
write: a page from another site can neither start a preview, compare, render
or export nor read one back. `voices.edge.local_admission` holds the rules.

- **Authority.** The listener binds `127.0.0.1`. A request needs exactly one
  `Host`, `127.0.0.1:<port>` or `localhost:<port>` on the socket's port (no
  port means 80), and any `Origin` must carry that same authority. Forwarding
  headers are ignored. `Host` faults are 400 `RequestNotAdmitted`; origin and
  fetch-metadata refusals are 403.
- **Public origin.** `voices ui --public-origin` admits one exact `https://`
  origin, as a browser serializes it; any other value refuses to start. On
  its `Host`, `Origin` must equal it when present, and every method but GET
  and HEAD needs it; a missing or `null` `Origin` never falls back to the
  local rule. Unset, that `Host` is refused. This check neither publishes Studio
  nor authenticates users.
- **Private reads.** Every `/api` route refuses a `Sec-Fetch-Site` other than
  `same-origin` or `none` before lookup, `HEAD` and `Range` included.
  `same-site` is refused too, because another port on 127.0.0.1 or a sibling
  subdomain is same-site. No fetch metadata means a local client, admitted by
  authority alone. Every route that returns library, job, transcript or
  output data is under `/api`, whose responses all carry
  `Cross-Origin-Resource-Policy: same-origin` and `Cache-Control: private,
  no-store`, as do refusals on any path; the page shell outside `/api` serves
  cross-site navigations without them.
- **Downloads.** An outputs file is opened once, its folder and the file each
  without following a symlink and the file without waiting on a pipe, checked
  to be a regular file and sent from that descriptor, whole or one byte
  `Range`, so a name changed after the check changes nothing sent. A `Range`
  the Studio does not read (several ranges, numbers past 18 digits) gets the
  whole file, as a kept take's audio does.
- **Every response** (shell, errors, unhandled 500s) carries
  `Content-Security-Policy: frame-ancestors 'none'` and `X-Frame-Options:
  DENY`. WebSocket handshakes get 403 and other non-HTTP connections raise.
  FastAPI's `/docs`, `/redoc` and `/openapi.json` are off.
- **Bodies.** A declared `Content-Length` past the route's cap is refused
  before any byte is read, and received bytes are counted, past the cap or
  the declared length (1 MiB outside uploads; uploads per
  [capture](audio-inference.md#browser-uploads)). A declared length past 18
  digits, leading zeros aside, is past every cap and never converted. Oversize
  is 413 `RequestTooLarge` in the browser envelope.
