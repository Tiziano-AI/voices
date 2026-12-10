import { useEffect, useState } from 'react';

import { jobWait, QUEUE_STALLED } from '../lib/jobs';
import type { JobView } from '../lib/types';

interface JobNoticeProps {
  job: JobView | null;
  /** What the job makes, for the Cancel button's accessible name: "Cancel {label}". */
  label: string;
  onCancel: () => void;
  /** Names the work where several jobs can wait side by side, such as "Preview". */
  heading?: string;
  /** A smaller form for audition cards. */
  compact?: boolean;
}

/**
 * While a job waits its turn, or the queue is paused, say why (and for how long once that is a few seconds), and
 * offer to cancel it. A paused queue cannot record a cancel, so none is offered until it carries on. Shows nothing
 * otherwise.
 */
export function JobNotice({ job, label, onCancel, heading, compact = false }: JobNoticeProps) {
  const [now, setNow] = useState(() => Date.now());
  const waiting = jobWait(job, now) !== null;

  useEffect(() => {
    if (!waiting) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [waiting]);

  const wait = jobWait(job, now);
  if (!wait) return null;
  return (
    <div className={compact ? 'job-notice is-compact' : 'job-notice'} role="status" data-wait-code={wait.code}>
      <p>
        <strong>{heading ? `${heading}: ${wait.text}` : wait.text}</strong>
        {wait.waited ? <span className="job-notice-waited"> {wait.waited}</span> : null}
      </p>
      {wait.code === QUEUE_STALLED ? null : (
        <button
          type="button"
          className={compact ? 'micro-button' : 'ghost-button'}
          aria-label={`Cancel ${label}`}
          onClick={onCancel}
        >
          Cancel
        </button>
      )}
    </div>
  );
}
