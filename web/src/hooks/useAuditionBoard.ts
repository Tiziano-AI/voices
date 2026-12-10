import { useCallback, useMemo, useRef, useState } from 'react';

import { EdgeRequestError, exportPreviewTake } from '../lib/api';
import { cancelJob, finishedStage, followJob, JobStageError, submitJob } from '../lib/jobs';
import { freshnessReason, previewInput, previewJobRequest, samePreviewInput } from '../lib/previewInput';
import type {
  AudioPlayResult,
  AudioSource,
  AuditionLanguageFilter,
  ClipCandidate,
  ClipPosition,
  JobView,
  ModelIdentity,
  PreviewInput,
  VoiceSummary,
} from '../lib/types';

interface UseAuditionBoardInput {
  voices: VoiceSummary[];
  defaultLanguage: string;
  model: ModelIdentity;
  scriptText: string;
  playAudio: (source: AudioSource) => Promise<AudioPlayResult>;
  refreshInputs: () => Promise<void>;
}

export interface BoardCandidate extends ClipCandidate {
  current: boolean;
  freshnessReason: string | null;
}

export interface AuditionBoardState {
  text: string;
  languageFilter: AuditionLanguageFilter;
  candidates: BoardCandidate[];
  targetCount: number;
  currentCount: number;
  pendingCount: number;
  failedCount: number;
  cancelledCount: number;
  unattemptedCount: number;
  nextBatchSize: number;
  generationLimit: number;
  busy: boolean;
  saving: boolean;
  message: string | null;
}

export interface AuditionBoardActions {
  setText: (text: string) => void;
  syncFromScript: () => void;
  setLanguageFilter: (filter: AuditionLanguageFilter) => void;
  generate: () => Promise<void>;
  retryCandidate: (id: string) => Promise<void>;
  moveCandidate: (id: string, position: ClipPosition) => void;
  resetLayout: () => void;
  removeCandidate: (id: string) => void;
  cancelCandidate: (id: string) => void;
  clear: () => void;
  refresh: () => Promise<void>;
  playCandidate: (id: string) => Promise<void>;
  renderCandidate: (id: string) => Promise<void>;
}

export const AUDITION_CARD_WIDTH = 220;
export const AUDITION_CARD_HEIGHT = 262;
export const AUDITION_CARD_GAP = 14;
export const AUDITION_BOARD_PADDING = 14;
const BOARD_COLS = 4;
const GENERATION_BATCH_LIMIT = 8;

function positionForIndex(index: number): ClipPosition {
  return {
    x: AUDITION_BOARD_PADDING + (index % BOARD_COLS) * (AUDITION_CARD_WIDTH + AUDITION_CARD_GAP),
    y: AUDITION_BOARD_PADDING + Math.floor(index / BOARD_COLS) * (AUDITION_CARD_HEIGHT + AUDITION_CARD_GAP),
  };
}

function targetStatus(
  target: PreviewInput,
  candidates: ClipCandidate[],
): 'ready' | 'pending' | 'failed' | 'cancelled' | 'unattempted' {
  const matching = candidates.filter(
    (candidate) =>
      samePreviewInput(candidate.requestedInput, target) &&
      (!candidate.clip || samePreviewInput(candidate.clip.input, target)),
  );
  if (matching.some((candidate) => candidate.generationStatus === 'ready')) return 'ready';
  if (matching.some((candidate) => candidate.generationStatus === 'pending')) return 'pending';
  if (matching.some((candidate) => candidate.generationStatus === 'failed')) return 'failed';
  if (matching.some((candidate) => candidate.generationStatus === 'cancelled')) return 'cancelled';
  return 'unattempted';
}

export function useAuditionBoard({
  voices,
  defaultLanguage,
  model,
  scriptText,
  playAudio,
  refreshInputs,
}: UseAuditionBoardInput): { state: AuditionBoardState; actions: AuditionBoardActions } {
  const [text, setText] = useState('');
  const [languageFilter, setLanguageFilter] = useState<AuditionLanguageFilter>('all');
  const [candidates, setCandidates] = useState<ClipCandidate[]>([]);
  const [message, setMessage] = useState<string | null>(null);
  const [generationBusy, setGenerationBusy] = useState(false);
  const runs = useRef(new Map<string, AbortController>());
  const onBoard = useRef(new Set<string>());
  const exports = useRef(new Set<string>());
  const batchRunning = useRef(false);

  const targets = useMemo(
    () =>
      voices
        .filter((voice) => languageFilter === 'all' || voice.language === languageFilter)
        .map((voice) => ({ voice, input: previewInput(voice, text.trim(), voice.language || defaultLanguage, model) })),
    [voices, languageFilter, text, defaultLanguage, model],
  );
  const targetStates = targets.map((target) => ({ ...target, status: targetStatus(target.input, candidates) }));
  const unattempted = targetStates.filter((target) => target.status === 'unattempted');
  const saving = candidates.some((candidate) => candidate.saveStatus === 'saving');
  const busy = generationBusy;
  const visibleCandidates = candidates.map((candidate) => {
    const target = targets.find((item) => item.input.voice_id === candidate.requestedInput.voice_id);
    const reason = freshnessReason(candidate.requestedInput, candidate.clip, target?.input);
    return { ...candidate, current: reason === null, freshnessReason: reason };
  });

  /** Stop following the jobs of one card (or of all, for null), cancelling them. */
  const abandonRuns = useCallback((id: string | null) => {
    for (const [attemptKey, controller] of runs.current) {
      if (id === null || attemptKey.startsWith(`${id}:`)) {
        controller.abort();
        runs.current.delete(attemptKey);
      }
    }
  }, []);

  /** Queue one card's preview job; the card then follows it until it ends. */
  const submitCandidate = async (candidate: ClipCandidate) => {
    const attemptKey = `${candidate.id}:${candidate.attempt}`;
    if (runs.current.has(attemptKey)) return null;
    const controller = new AbortController();
    runs.current.set(attemptKey, controller);
    const update = (change: Partial<ClipCandidate>) =>
      setCandidates((current) =>
        current.map((item) =>
          item.id === candidate.id && item.attempt === candidate.attempt ? { ...item, ...change } : item,
        ),
      );
    const fail = async (error: unknown) => {
      runs.current.delete(attemptKey);
      if (controller.signal.aborted) return;
      if (error instanceof JobStageError && error.code === 'cancelled') {
        update({ job: null, generationStatus: 'cancelled', generationError: null }); // Cancelled elsewhere.
        return;
      }
      update({
        job: null,
        generationStatus: 'failed',
        generationError: error instanceof Error ? error.message : 'Preview failed.',
      });
      if (
        (error instanceof EdgeRequestError && error.status === 409) ||
        (error instanceof JobStageError && error.code === 'input_conflict')
      ) {
        try {
          await refreshInputs();
        } catch {
          setMessage('Input changed; refresh the studio before retrying.');
        }
      }
    };
    let view: JobView;
    try {
      view = await submitJob(
        'preview',
        previewJobRequest([candidate.requestedInput], candidate.requestedInput.language),
      );
    } catch (error) {
      // The Studio takes no new work now (its queue is full, or it cannot save): said once, in full, above the cards.
      if (error instanceof EdgeRequestError && (error.status === 429 || error.status === 503))
        setMessage(error.message);
      await fail(error);
      return null;
    }
    if (controller.signal.aborted) {
      runs.current.delete(attemptKey);
      cancelJob(view.id);
      return null;
    }
    update({ job: view });
    return async () => {
      try {
        const ended = await followJob(view, { signal: controller.signal, onUpdate: (next) => update({ job: next }) });
        const clip = finishedStage(ended).clip;
        runs.current.delete(attemptKey);
        update({ job: null, clip, generationStatus: 'ready', generationError: null });
      } catch (error) {
        if (controller.signal.aborted) cancelJob(view.id);
        await fail(error);
      }
    };
  };

  /** Queue every card in order, so each waits behind the one before it, then follow them all. */
  const generateCandidates = async (next: ClipCandidate[]) => {
    const follows: Array<() => Promise<void>> = [];
    for (const candidate of next) {
      if (!onBoard.current.has(candidate.id)) continue; // Removed or cleared before its turn to be queued.
      const follow = await submitCandidate(candidate);
      if (follow) follows.push(follow);
    }
    await Promise.all(follows.map((follow) => follow()));
  };

  const generate = async () => {
    if (batchRunning.current || busy) return;
    if (!text.trim()) {
      setMessage('Enter audition text first.');
      return;
    }
    const next = unattempted.slice(0, GENERATION_BATCH_LIMIT).map(
      ({ voice, input }, index): ClipCandidate => ({
        id: crypto.randomUUID(),
        voiceName: voice.name,
        requestedInput: input,
        attempt: 1,
        generationStatus: 'pending',
        job: null,
        clip: null,
        generationError: null,
        position: positionForIndex(candidates.length + index),
        renderArtifact: null,
        saveStatus: 'idle',
        saveError: null,
      }),
    );
    if (next.length === 0) return;
    batchRunning.current = true;
    setGenerationBusy(true);
    setMessage(null);
    setCandidates((current) => [...current, ...next]);
    for (const candidate of next) onBoard.current.add(candidate.id);
    try {
      await generateCandidates(next);
    } finally {
      batchRunning.current = false;
      setGenerationBusy(false);
    }
  };

  const retryCandidate = async (id: string) => {
    const previous = visibleCandidates.find((candidate) => candidate.id === id);
    const ended = previous?.generationStatus === 'failed' || previous?.generationStatus === 'cancelled';
    if (!previous?.current || !ended || runs.current.size > 0) return;
    const next: ClipCandidate = {
      ...previous,
      attempt: previous.attempt + 1,
      generationStatus: 'pending',
      generationError: null,
    };
    setGenerationBusy(true);
    setCandidates((current) => current.map((candidate) => (candidate.id === id ? next : candidate)));
    try {
      await generateCandidates([next]);
    } finally {
      setGenerationBusy(false);
    }
  };

  /** Stop following a card's job and cancel it; the card keeps its place, cancelled, so it can be retried. */
  const cancelCandidate = (id: string) => {
    abandonRuns(id);
    setCandidates((current) =>
      current.map((candidate) =>
        candidate.id === id && candidate.generationStatus === 'pending'
          ? { ...candidate, job: null, generationStatus: 'cancelled', generationError: null }
          : candidate,
      ),
    );
  };

  const moveCandidate = useCallback((id: string, position: ClipPosition) => {
    setCandidates((current) =>
      current.map((candidate) =>
        candidate.id === id
          ? {
              ...candidate,
              position: { x: Math.max(0, Math.round(position.x)), y: Math.max(0, Math.round(position.y)) },
            }
          : candidate,
      ),
    );
  }, []);
  const resetLayout = useCallback(() => {
    setCandidates((current) =>
      current.map((candidate, index) => ({ ...candidate, position: positionForIndex(index) })),
    );
  }, []);
  const removeCandidate = useCallback(
    (id: string) => {
      if (exports.current.has(id)) return;
      abandonRuns(id);
      onBoard.current.delete(id);
      setCandidates((current) => current.filter((candidate) => candidate.id !== id));
    },
    [abandonRuns],
  );
  const clear = () => {
    if (saving || exports.current.size > 0) return;
    abandonRuns(null);
    onBoard.current.clear();
    setCandidates([]);
    setMessage(null);
  };
  const playCandidate = async (id: string) => {
    const candidate = candidates.find((item) => item.id === id);
    const url = candidate?.renderArtifact?.audio_url ?? candidate?.clip?.audio_url;
    if (candidate && url) await playAudio({ id, kind: 'board', label: candidate.voiceName, url });
  };
  const renderCandidate = async (id: string) => {
    const candidate = candidates.find((item) => item.id === id);
    if (!candidate?.clip || exports.current.has(id)) return;
    const clip = candidate.clip;
    exports.current.add(id);
    const update = (change: Partial<ClipCandidate>) =>
      setCandidates((current) =>
        current.map((item) => (item.id === id && item.clip?.id === clip.id ? { ...item, ...change } : item)),
      );
    update({ saveStatus: 'saving', saveError: null });
    try {
      const artifact = await exportPreviewTake(clip);
      update({ saveStatus: 'saved', renderArtifact: artifact });
    } catch (error) {
      update({ saveStatus: 'failed', saveError: error instanceof Error ? error.message : 'Save failed.' });
    } finally {
      exports.current.delete(id);
    }
  };

  return {
    state: {
      text,
      languageFilter,
      candidates: visibleCandidates,
      targetCount: targets.length,
      currentCount: targetStates.filter((target) => target.status === 'ready').length,
      pendingCount: targetStates.filter((target) => target.status === 'pending').length,
      failedCount: targetStates.filter((target) => target.status === 'failed').length,
      cancelledCount: targetStates.filter((target) => target.status === 'cancelled').length,
      unattemptedCount: unattempted.length,
      nextBatchSize: Math.min(GENERATION_BATCH_LIMIT, unattempted.length),
      generationLimit: GENERATION_BATCH_LIMIT,
      busy,
      saving,
      message,
    },
    actions: {
      setText,
      syncFromScript: () => setText(scriptText),
      setLanguageFilter,
      generate,
      retryCandidate,
      moveCandidate,
      resetLayout,
      removeCandidate,
      cancelCandidate,
      clear,
      refresh: async () => {
        try {
          await refreshInputs();
          setMessage('Voice and model inputs refreshed.');
        } catch (error) {
          setMessage(error instanceof Error ? error.message : 'Unable to refresh inputs.');
        }
      },
      playCandidate,
      renderCandidate,
    },
  };
}
