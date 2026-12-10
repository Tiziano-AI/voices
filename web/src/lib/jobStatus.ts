import { jobEnded, QUEUE_STALLED } from './jobs';
import type { Home, JobView } from './types';

/**
 * What a job the page follows is doing, in words for the person at the Studio: why it waits, or, while it runs or
 * saves, what Cancel does at that moment on this home. The Mac's Studio cannot stop a speech model midway (MLX runs
 * in its own process; the SSH lane to a DGX lets accepted GPU work finish), so a cancelled step still finishes and is
 * thrown away; the DGX Spark's own service ends its worker at once.
 * A save under way always finishes. Either way nothing after the cancel runs, and what is already saved stays.
 */

const QUEUE_STALLED_NOTICE = 'Paused until Voices can save its work again.';
/** A wait says how long it has lasted only from this many seconds on: a moment's wait is not worth a number. */
const SHOW_WAITED_FROM_SECONDS = 5;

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

/** What Cancel does while a step runs, by home; `brief` is the form a small card has room for. */
const CANCEL_WHILE_RUNNING: Record<Home | 'unknown', { full: string; brief: string }> = {
  mac: {
    full:
      'If you cancel, the step under way still finishes, because its speech model cannot be stopped midway; ' +
      'then it is thrown away and nothing after it runs.',
    brief: 'Cancel lets this take finish, then throws it away.',
  },
  spark: {
    full: 'If you cancel, the DGX Spark stops its speech model at once and keeps nothing of the step under way.',
    brief: 'Cancel stops it at once and keeps nothing.',
  },
  unknown: {
    full: 'If you cancel, it stops as soon as it can and keeps nothing of the step under way.',
    brief: 'Cancel stops it as soon as it can.',
  },
};
const CANCEL_WHILE_SAVING = 'If you cancel, this save still finishes and is kept; nothing after it runs.';
const DESIGNS_KEPT = 'Voices it already saved stay saved.';

/**
 * While a job runs or saves what it made (and does not wait), say so and what Cancel would do now on `home`; null
 * otherwise. A queued job with nothing ahead of it is starting: it may be running before the page hears of it, so
 * Cancel is described as for a running job. `brief` gives the short form for an audition card.
 */
export function jobUnderWay(
  view: JobView | null,
  home: Home | null,
  brief = false,
): { state: 'starting' | 'running' | 'publishing'; text: string; cancel: string } | null {
  if (!view || jobEnded(view) || jobWait(view, view.received_at) !== null) return null;
  if (view.state === 'publishing') return { state: 'publishing', text: 'Saving.', cancel: CANCEL_WHILE_SAVING };
  const words = CANCEL_WHILE_RUNNING[home ?? 'unknown'];
  const kept = view.kind === 'design' && view.stages.some((stage) => stage.state === 'done');
  const cancel = brief ? words.brief : kept ? `${words.full} ${DESIGNS_KEPT}` : words.full;
  if (view.state === 'queued') return { state: 'starting', text: 'Starting.', cancel };
  return { state: 'running', text: 'Running.', cancel };
}
