import { useCallback, useEffect, useRef, useState } from 'react';

import { finishedStage, runJob, submitReview } from '../lib/jobs';
import type { CloneReviewDraft, JobView } from '../lib/types';

/**
 * Follows one take's transcript review job for a creation pane. Leaving the pane, or stopping, cancels the job;
 * a review replaced by a newer one resolves to null rather than overwrite it.
 */
export function useReviewJob() {
  const [job, setJob] = useState<JobView | null>(null);
  const [busy, setBusy] = useState(false);
  const runRef = useRef<AbortController | null>(null);

  useEffect(
    () => () => {
      runRef.current?.abort();
      runRef.current = null;
    },
    [],
  );

  const stop = useCallback(() => {
    runRef.current?.abort();
    runRef.current = null;
    setBusy(false);
    setJob(null);
  }, []);

  /** Review one take: its draft, or null once stopped or replaced. A failed review throws its reason. */
  const review = useCallback(async (input: Parameters<typeof submitReview>[0]): Promise<CloneReviewDraft | null> => {
    runRef.current?.abort();
    const controller = new AbortController();
    runRef.current = controller;
    const owns = () => runRef.current === controller;
    setBusy(true);
    try {
      const view = await runJob(() => submitReview(input), {
        signal: controller.signal,
        onUpdate: (next) => {
          if (owns()) setJob(next);
        },
      });
      const draft = finishedStage(view).review;
      return owns() ? draft : null;
    } catch (error) {
      if (owns()) throw error;
      return null;
    } finally {
      if (owns()) {
        runRef.current = null;
        setBusy(false);
        setJob(null);
      }
    }
  }, []);

  return { job, busy, review, stop };
}
