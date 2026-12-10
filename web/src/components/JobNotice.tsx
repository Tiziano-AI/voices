import { useEffect, useState } from 'react';

import { knownStudioHome } from '../lib/api';
import { jobUnderWay, jobWait } from '../lib/jobStatus';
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
 * While a job waits its turn, or the queue is paused, say why (and for how long once that is a few seconds); while
 * it runs or saves what it made, say what Cancel does now on this home. Either way offer to cancel it. A paused
 * queue cannot save a cancel yet, so the Studio holds it and the page says so above everything (`jobCancelNotice`).
 * Shows nothing once the job has ended.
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
  const underWay = wait ? null : jobUnderWay(job, knownStudioHome(), compact);
  if (!wait && !underWay) return null;
  const text = wait?.text ?? underWay?.text;
  return (
    <div
      className={compact ? 'job-notice is-compact' : 'job-notice'}
      role="status"
      data-wait-code={wait?.code}
      data-under-way={underWay?.state}
    >
      <p>
        <strong>{heading ? `${heading}: ${text}` : text}</strong>
        {wait?.waited ? <span className="job-notice-waited"> {wait.waited}</span> : null}
        {underWay ? <span className="job-notice-cancel"> {underWay.cancel}</span> : null}
      </p>
      <button
        type="button"
        className={compact ? 'micro-button' : 'ghost-button'}
        aria-label={`Cancel ${label}`}
        onClick={onCancel}
      >
        Cancel
      </button>
    </div>
  );
}
