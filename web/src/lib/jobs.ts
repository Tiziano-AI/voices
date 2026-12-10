import { EdgeRequestError, requestForm, requestJson } from './api';
import type { JobView, StageView } from './types';

/**
 * The Studio runs its engine work as jobs: a page submits one, then follows it until it ends. Every job this page
 * follows is watched through one long-poll (`GET /api/jobs?watch=`), so many waiting cards hold one connection. A
 * lost connection is retried while anything is followed: jobs outlive a Studio restart, so following resumes, and
 * the first answer after it is asked for at once, so a restarted Studio's jobs show as they now are. The watch also
 * says whether it last saw the queue paused (`stalled`): a pause records nothing, so only that wakes it.
 *
 * A cancel is the Studio's to keep: the page sends it and owes the person the truth about it until the Studio has
 * recorded it (`jobCancelNotice`). The Studio may hold a cancel it cannot save yet (`cancel_held`), which a restart
 * forgets: the watch follows each held cancel until it is recorded, and sends it again to a Studio that forgot it.
 * A cancel that did not reach the Studio is sent again until it does.
 */

const WATCH_WAIT_SECONDS = 25;
/** The wait of every job not ended while the queue is paused, because the Studio cannot record their progress. */
const QUEUE_STALLED = 'queue_stalled';
const QUEUE_STALLED_NOTICE = 'Paused until Voices can save its work again.';
/** A wait says how long it has lasted only from this many seconds on: a moment's wait is not worth a number. */
const SHOW_WAITED_FROM_SECONDS = 5;
const RETRY_DELAYS_MS = [1000, 2000, 5000];
const ENDED = new Set(['done', 'failed', 'cancelled']);

export const JOB_GONE_MESSAGE = 'The Studio no longer has this job. Run it again.';
export const STAGE_CANCELLED_MESSAGE = 'Cancelled before it finished.';

/** Following stopped because the page cancelled or left the work. */
export class JobAbandonedError extends Error {
  constructor() {
    super('Cancelled.');
    this.name = 'JobAbandonedError';
  }
}

/** A stage ended without a result: the product error's code and message, or `cancelled`. */
export class JobStageError extends Error {
  readonly code: string;

  constructor(code: string, message: string) {
    super(message);
    this.name = 'JobStageError';
    this.code = code;
  }
}

export function jobEnded(view: JobView): boolean {
  return ENDED.has(view.state);
}

function received(view: JobView): JobView {
  return { ...view, received_at: Date.now() };
}

/** Queue a preview, render or design job; a fresh client key per call, so a resubmission is a new job. */
export async function submitJob(kind: 'preview' | 'render' | 'design', request: object): Promise<JobView> {
  const body = JSON.stringify({ client_key: crypto.randomUUID(), request });
  return received(await requestJson<JobView>(`/api/jobs/${kind}`, { method: 'POST', body }));
}

/** Upload one take and queue its transcript review. */
export async function submitReview(input: {
  file: File;
  language: string;
  reviewPolicy: 'import' | 'record_guided' | 'record_free';
  transcript: string | null;
  name: string | null;
  voiceId: string | null;
}): Promise<JobView> {
  const formData = new FormData();
  formData.append('audio', input.file);
  formData.append('client_key', crypto.randomUUID());
  formData.append('language', input.language);
  formData.append('review_policy', input.reviewPolicy);
  for (const [field, value] of [
    ['transcript', input.transcript],
    ['name', input.name],
    ['voice_id', input.voiceId],
  ] as const) {
    if (value) formData.append(field, value);
  }
  return received(await requestForm<JobView>('/api/jobs/review', formData));
}

interface Follower {
  onUpdate?: (view: JobView) => void;
  settle: (outcome: JobView | Error) => void;
}

/** A followed job: the revision and the wait (`waitShown`) this page last showed of it, and who follows it. */
const watched = new Map<string, { revision: number; waitShown: string; followers: Set<Follower> }>();
const watchListeners = new Set<() => void>();
let watch: AbortController | null = null;
let restartQueued = false;
let connectionLost = false;
let queuePause: string | null = null;

function setConnectionLost(lost: boolean) {
  if (lost === connectionLost) return;
  connectionLost = lost;
  for (const listener of watchListeners) listener();
}

function setQueuePause(text: string | null) {
  if (text === queuePause) return;
  queuePause = text;
  for (const listener of watchListeners) listener();
}

/** Whether the watch lost the Studio while jobs are followed (for `useSyncExternalStore`). */
export function jobConnectionLost(): boolean {
  return connectionLost;
}

/** Why the queue is paused, in the Studio's words, while the jobs followed show it paused; null otherwise. */
export function jobQueuePause(): string | null {
  return queuePause;
}

/** Hear the watch lose or find the Studio, see the queue pause or carry on, or a cancel's notice change. */
export function subscribeJobWatch(listener: () => void): () => void {
  watchListeners.add(listener);
  return () => watchListeners.delete(listener);
}

/**
 * Ask the Studio to cancel a job; the request survives the page closing. A job already ended stays as it ended.
 * Until the Studio has recorded the cancel, the page says so (`jobCancelNotice`) and sends it again where that helps.
 */
export function cancelJob(jobId: string): void {
  void sendCancel(jobId);
}

/**
 * A cancel the Studio has not recorded: `held` while it cannot save it (at `revision`), `unsent` while the Studio
 * cannot be reached (sent again after a pause; `tries` so far), `refused` with the Studio's `detail` until dismissed.
 */
interface OwedCancel {
  state: 'held' | 'unsent' | 'refused';
  revision: number;
  detail: string | null;
  tries: number;
}

const owedCancels = new Map<string, OwedCancel>();
const sendingCancels = new Set<string>();
let cancelNotice: string | null = null;

async function sendCancel(jobId: string) {
  if (sendingCancels.has(jobId)) return;
  sendingCancels.add(jobId);
  const tries = (owedCancels.get(jobId)?.tries ?? 0) + 1;
  let owed: OwedCancel | null = null;
  try {
    const url = `/api/jobs/${encodeURIComponent(jobId)}/cancel`;
    const view = await requestJson<JobView>(url, { method: 'POST', keepalive: true });
    if (view.cancel_held) owed = { state: 'held', revision: view.revision, detail: null, tries: 0 };
  } catch (error) {
    // A 404 owes nothing: the Studio no longer keeps the job, so nothing of it can run.
    if (!(error instanceof EdgeRequestError)) owed = { state: 'unsent', revision: 0, detail: null, tries };
    else if (error.status !== 404) owed = { state: 'refused', revision: 0, detail: error.message, tries: 0 };
  } finally {
    sendingCancels.delete(jobId);
  }
  setOwedCancel(jobId, owed);
  if (owed?.state === 'unsent') {
    const unsent = owed;
    const delay = RETRY_DELAYS_MS[Math.min(tries, RETRY_DELAYS_MS.length) - 1] ?? 5000;
    window.setTimeout(() => {
      if (owedCancels.get(jobId) === unsent) void sendCancel(jobId);
    }, delay);
  }
}

function heldRevision(owed: OwedCancel | null | undefined): number | null {
  return owed?.state === 'held' ? owed.revision : null;
}

function setOwedCancel(jobId: string, owed: OwedCancel | null) {
  const before = owedCancels.get(jobId);
  if (owed) owedCancels.set(jobId, owed);
  else owedCancels.delete(jobId);
  const notice = describeOwedCancels();
  if (notice !== cancelNotice) {
    cancelNotice = notice;
    for (const listener of watchListeners) listener();
  }
  if (heldRevision(before) !== heldRevision(owed)) restartWatch(); // The watch follows each held cancel.
}

function describeOwedCancels(): string | null {
  const owed = [...owedCancels.values()];
  const held = owed.filter((item) => item.state === 'held').length;
  const unsent = owed.filter((item) => item.state === 'unsent').length;
  const sentences: string[] = [];
  if (held === 1) {
    sentences.push(
      'Voices stopped a job you cancelled, but cannot save that cancel until it can save its work again. Keep ' +
        'this page open: if the Studio restarts before then, this page cancels that job again.',
    );
  } else if (held > 1) {
    sentences.push(
      `Voices stopped ${held} jobs you cancelled, but cannot save those cancels until it can save its work again. ` +
        'Keep this page open: if the Studio restarts before then, this page cancels them again.',
    );
  }
  if (unsent > 0) {
    sentences.push(
      `This page could not reach the Studio to cancel ${unsent === 1 ? 'a job' : `${unsent} jobs`}. It keeps ` +
        'trying; until the Studio answers, that work may still run.',
    );
  }
  for (const item of owed) {
    if (item.state === 'refused') sentences.push(`Voices could not cancel a job: ${item.detail}`);
  }
  return sentences.length > 0 ? sentences.join(' ') : null;
}

/** What this page's cancels still owe the person (held, not yet sent, or refused); null once each is recorded. */
export function jobCancelNotice(): string | null {
  return cancelNotice;
}

/** Whether a cancel was refused: the person dismisses those (`dismissRefusedCancels`) once they have read why. */
export function jobCancelRefused(): boolean {
  return [...owedCancels.values()].some((item) => item.state === 'refused');
}

export function dismissRefusedCancels() {
  for (const [jobId, item] of [...owedCancels]) {
    if (item.state === 'refused') setOwedCancel(jobId, null);
  }
}

/** Settle the held cancels the watch asked about: drop those recorded or gone, send again those a restart forgot. */
function deliverCancels(asked: Map<string, number>, byId: Map<string, JobView>) {
  for (const jobId of asked.keys()) {
    const owed = owedCancels.get(jobId);
    const view = byId.get(jobId);
    if (owed?.state !== 'held') continue;
    if (view?.cancel_held) setOwedCancel(jobId, { ...owed, revision: view.revision });
    else if (!view || view.cancel_requested || jobEnded(view)) setOwedCancel(jobId, null);
    else void sendCancel(jobId);
  }
}

function heldCancels(): Map<string, number> {
  const held = new Map<string, number>();
  for (const [jobId, owed] of owedCancels) {
    if (owed.state === 'held') held.set(jobId, owed.revision);
  }
  return held;
}

function settleAll(jobId: string, outcome: JobView | Error) {
  const entry = watched.get(jobId);
  watched.delete(jobId);
  for (const follower of entry?.followers ?? []) follower.settle(outcome);
}

/** What a view says about its wait that can change without a new revision: the queue's pause, or the jobs ahead. */
function waitShown(view: JobView): string {
  return `${view.reason?.code ?? ''} ${view.reason?.since ?? ''} ${view.ahead}`;
}

function deliver(asked: Map<string, number>, followed: boolean, views: JobView[]) {
  const byId = new Map(views.map((view) => [view.id, received(view)]));
  // Only a job that has not ended shows the pause: cancelled jobs alone say nothing of it.
  if (followed) setQueuePause(views.find((view) => view.reason?.code === QUEUE_STALLED)?.reason?.text ?? null);
  deliverCancels(asked, byId);
  for (const jobId of asked.keys()) {
    const entry = watched.get(jobId);
    const view = byId.get(jobId);
    if (!entry) continue;
    if (!view) {
      settleAll(jobId, new Error(JOB_GONE_MESSAGE));
      continue;
    }
    if (view.revision === entry.revision && waitShown(view) === entry.waitShown && !jobEnded(view)) continue;
    entry.revision = view.revision;
    entry.waitShown = waitShown(view);
    for (const follower of entry.followers) follower.onUpdate?.(view);
    if (jobEnded(view)) settleAll(jobId, view);
  }
}

function pause(milliseconds: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = window.setTimeout(resolve, milliseconds);
    signal.addEventListener(
      'abort',
      () => {
        window.clearTimeout(timer);
        resolve();
      },
      { once: true },
    );
  });
}

async function watchLoop(signal: AbortSignal) {
  let failures = 0;
  while (!signal.aborted && (watched.size > 0 || heldCancels().size > 0)) {
    const followed = watched.size > 0;
    const asked = heldCancels();
    for (const [jobId, entry] of watched) asked.set(jobId, entry.revision);
    const pairs = [...asked].map(([jobId, revision]) => `${jobId}:${revision}`).join(',');
    try {
      const wait = failures > 0 ? 0 : WATCH_WAIT_SECONDS; // After a lost connection, see what the Studio holds now.
      const query = `watch=${pairs}&wait=${wait}${followed ? `&stalled=${queuePause !== null}` : ''}`;
      const views = await requestJson<JobView[]>(`/api/jobs?${query}`, { signal });
      failures = 0;
      setConnectionLost(false);
      deliver(asked, followed, views);
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof EdgeRequestError) {
        for (const jobId of asked.keys()) {
          settleAll(jobId, error);
          if (owedCancels.has(jobId)) setOwedCancel(jobId, null); // Asking again would be refused again.
        }
        continue;
      }
      failures += 1;
      setConnectionLost(true);
      await pause(RETRY_DELAYS_MS[Math.min(failures, RETRY_DELAYS_MS.length) - 1] ?? 5000, signal);
    }
  }
}

/** Start the watch over again once this task's changes to the followed set are done. */
function restartWatch() {
  if (restartQueued) return;
  restartQueued = true;
  queueMicrotask(() => {
    restartQueued = false;
    watch?.abort();
    watch = null;
    if (watched.size === 0 && heldCancels().size === 0) {
      setConnectionLost(false);
      setQueuePause(null);
      return;
    }
    const controller = new AbortController();
    watch = controller;
    void watchLoop(controller.signal);
  });
}

/** Resolve with the job's last view once it ends; `onUpdate` sees every change on the way. */
export function followJob(
  view: JobView,
  { signal, onUpdate }: { signal?: AbortSignal; onUpdate?: (view: JobView) => void },
): Promise<JobView> {
  if (jobEnded(view)) return Promise.resolve(view);
  if (signal?.aborted) return Promise.reject(new JobAbandonedError());
  return new Promise((resolve, reject) => {
    const follower: Follower = {
      onUpdate,
      settle: (outcome) => {
        signal?.removeEventListener('abort', abandon);
        if (outcome instanceof Error) reject(outcome);
        else resolve(outcome);
      },
    };
    function abandon() {
      const entry = watched.get(view.id);
      entry?.followers.delete(follower);
      if (entry?.followers.size === 0) {
        watched.delete(view.id);
        restartWatch();
      }
      follower.settle(new JobAbandonedError());
    }
    signal?.addEventListener('abort', abandon, { once: true });
    const entry = watched.get(view.id) ?? {
      revision: view.revision,
      waitShown: waitShown(view),
      followers: new Set<Follower>(),
    };
    entry.followers.add(follower);
    watched.set(view.id, entry);
    restartWatch();
  });
}

/**
 * Submit a job and follow it to its end. Aborting `signal` stops following and cancels the job, even one the
 * submission was still carrying; what that cancel still owes shows in `jobCancelNotice`.
 */
export async function runJob(
  submit: () => Promise<JobView>,
  options: { signal: AbortSignal; onUpdate?: (view: JobView) => void },
): Promise<JobView> {
  const { signal, onUpdate } = options;
  const view = await submit();
  if (signal.aborted) {
    if (!jobEnded(view)) cancelJob(view.id);
    throw new JobAbandonedError();
  }
  onUpdate?.(view);
  try {
    return await followJob(view, { signal, onUpdate });
  } catch (error) {
    if (signal.aborted) cancelJob(view.id);
    throw error;
  }
}

/** A finished job's stage, or the error saying why it produced nothing. */
export function finishedStage(view: JobView, index = 0): StageView {
  const stage = view.stages[index];
  if (stage?.state === 'done') return stage;
  if (stage?.error) throw new JobStageError(stage.error.code, stage.error.message);
  throw new JobStageError('cancelled', STAGE_CANCELLED_MESSAGE);
}

/**
 * Why a job waits, in words for the person at the Studio, and how long it has waited once that is a few seconds;
 * null if it does not wait. A queued job waits its turn; any job not ended waits while the queue is paused.
 */
export function jobWait(
  view: JobView | null,
  now: number,
): { code: string; text: string; waited: string | null } | null {
  if (!view?.reason || jobEnded(view)) return null;
  const { code, since, text } = view.reason;
  if (code === 'behind_job' && view.ahead === 0) return null;
  const waitedMs = Date.parse(view.observed_at) - Date.parse(since) + (now - view.received_at);
  return {
    code,
    text:
      code === 'behind_job'
        ? `Waiting for ${view.ahead} earlier ${view.ahead === 1 ? 'job' : 'jobs'} to finish.`
        : code === QUEUE_STALLED
          ? QUEUE_STALLED_NOTICE // The page says why once, above everything (`jobQueuePause`).
          : text,
    waited: waitedLabel(waitedMs),
  };
}

function waitedLabel(milliseconds: number): string | null {
  const seconds = Math.floor(milliseconds / 1000);
  if (seconds < SHOW_WAITED_FROM_SECONDS) return null;
  if (seconds < 60) return `Waited ${seconds} s so far.`;
  const rest = seconds % 60;
  return `Waited ${Math.floor(seconds / 60)} min${rest > 0 ? ` ${rest} s` : ''} so far.`;
}
