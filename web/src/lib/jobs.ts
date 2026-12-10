import { EdgeRequestError, requestForm, requestJson } from './api';
import type { JobView, StageView } from './types';

/**
 * The Studio runs its engine work as jobs: a page submits one, then follows it until it ends. Every job this page
 * follows is watched through one long-poll (`GET /api/jobs?watch=`), so many waiting cards hold one connection. A
 * lost connection is retried while anything is followed: jobs outlive a Studio restart, so following resumes.
 */

const WATCH_WAIT_SECONDS = 25;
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

/** Ask the Studio to cancel a job; it survives the page closing. A job already ended stays as it ended. */
export async function cancelJob(jobId: string): Promise<void> {
  await requestJson<JobView>(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST', keepalive: true });
}

interface Follower {
  onUpdate?: (view: JobView) => void;
  settle: (outcome: JobView | Error) => void;
}

const watched = new Map<string, { revision: number; followers: Set<Follower> }>();
const connectionListeners = new Set<() => void>();
let watch: AbortController | null = null;
let restartQueued = false;
let connectionLost = false;

function setConnectionLost(lost: boolean) {
  if (lost === connectionLost) return;
  connectionLost = lost;
  for (const listener of connectionListeners) listener();
}

/** Whether the watch lost the Studio while jobs are followed (for `useSyncExternalStore`). */
export function jobConnectionLost(): boolean {
  return connectionLost;
}

export function subscribeJobConnection(listener: () => void): () => void {
  connectionListeners.add(listener);
  return () => connectionListeners.delete(listener);
}

function settleAll(jobId: string, outcome: JobView | Error) {
  const entry = watched.get(jobId);
  watched.delete(jobId);
  for (const follower of entry?.followers ?? []) follower.settle(outcome);
}

function deliver(asked: Map<string, number>, views: JobView[]) {
  const byId = new Map(views.map((view) => [view.id, received(view)]));
  for (const jobId of asked.keys()) {
    const entry = watched.get(jobId);
    const view = byId.get(jobId);
    if (!entry) continue;
    if (!view) {
      settleAll(jobId, new Error(JOB_GONE_MESSAGE));
      continue;
    }
    if (view.revision === entry.revision && !jobEnded(view)) continue;
    entry.revision = view.revision;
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
  while (!signal.aborted && watched.size > 0) {
    const asked = new Map([...watched].map(([jobId, entry]) => [jobId, entry.revision]));
    const pairs = [...asked].map(([jobId, revision]) => `${jobId}:${revision}`).join(',');
    try {
      const views = await requestJson<JobView[]>(`/api/jobs?watch=${pairs}&wait=${WATCH_WAIT_SECONDS}`, { signal });
      failures = 0;
      setConnectionLost(false);
      deliver(asked, views);
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof EdgeRequestError) {
        for (const jobId of asked.keys()) settleAll(jobId, error);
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
    if (watched.size === 0) {
      setConnectionLost(false);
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
    const entry = watched.get(view.id) ?? { revision: view.revision, followers: new Set<Follower>() };
    entry.followers.add(follower);
    watched.set(view.id, entry);
    restartWatch();
  });
}

/**
 * Submit a job and follow it to its end. Aborting `signal` stops following and cancels the job, even one the
 * submission was still carrying; `onCancelError` hears a cancel the Studio did not receive.
 */
export async function runJob(
  submit: () => Promise<JobView>,
  options: { signal: AbortSignal; onUpdate?: (view: JobView) => void; onCancelError?: (message: string) => void },
): Promise<JobView> {
  const { signal, onUpdate, onCancelError } = options;
  const cancel = (jobId: string) =>
    void cancelJob(jobId).catch((error: unknown) => {
      onCancelError?.(error instanceof Error ? error.message : 'Unable to cancel the job.');
    });
  const view = await submit();
  if (signal.aborted) {
    if (!jobEnded(view)) cancel(view.id);
    throw new JobAbandonedError();
  }
  onUpdate?.(view);
  try {
    return await followJob(view, { signal, onUpdate });
  } catch (error) {
    if (signal.aborted) cancel(view.id);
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

/** Why a queued job waits, in words for the person at the Studio, and how long it has waited; null if it does not. */
export function jobWait(view: JobView | null, now: number): { code: string; text: string; waited: string } | null {
  if (view?.state !== 'queued' || !view.reason) return null;
  const { code, since, text } = view.reason;
  if (code === 'behind_job' && view.ahead === 0) return null;
  const waitedMs = Date.parse(view.observed_at) - Date.parse(since) + (now - view.received_at);
  return {
    code,
    text:
      code === 'behind_job'
        ? `Waiting for ${view.ahead} earlier ${view.ahead === 1 ? 'job' : 'jobs'} to finish.`
        : text,
    waited: waitedLabel(waitedMs),
  };
}

function waitedLabel(milliseconds: number): string {
  const seconds = Math.max(0, Math.floor(milliseconds / 1000));
  if (seconds < 60) return `Waited ${seconds} s so far.`;
  const rest = seconds % 60;
  return `Waited ${Math.floor(seconds / 60)} min${rest > 0 ? ` ${rest} s` : ''} so far.`;
}
