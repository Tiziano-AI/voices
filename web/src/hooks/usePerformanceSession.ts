import { useRef, useState } from 'react';

import { EdgeRequestError, exportPreviewTake } from '../lib/api';
import { errorDetail } from '../lib/appState';
import { finishedStage, JobStageError, runJob, submitJob } from '../lib/jobs';
import {
  freshnessReason,
  previewInput,
  previewJobRequest,
  renderJobRequest,
  samePreviewInput,
} from '../lib/previewInput';
import type {
  AudioPlayResult,
  AudioSource,
  ComparedPerformance,
  JobView,
  PreviewClip,
  PreviewInput,
  RenderArtifact,
  UiConfig,
  VoiceSummary,
} from '../lib/types';

interface PerformanceSessionInput {
  voices: VoiceSummary[];
  selectedVoiceId: string | null;
  scriptText: string;
  overrideLanguage: string | null;
  uiConfig: UiConfig;
  playAudio: (source: AudioSource) => Promise<AudioPlayResult>;
  setMessage: (message: string | null) => void;
  refreshInputs: () => Promise<void>;
}

/** The deck's three kinds of queued work; each has at most one job at a time. */
export type DeckJob = 'preview' | 'compare' | 'render';
export type DeckJobs = Record<DeckJob, JobView | null>;

const NO_JOBS: DeckJobs = { preview: null, compare: null, render: null };

/** An input the Studio refused because it changed since the page observed it. */
function inputConflict(error: unknown): boolean {
  return (
    (error instanceof EdgeRequestError && error.status === 409) ||
    (error instanceof JobStageError && error.code === 'input_conflict')
  );
}

/** Owns the displayed performances, their jobs and their exports, separately from editing and playback. */
export function usePerformanceSession({
  voices,
  selectedVoiceId,
  scriptText,
  overrideLanguage,
  uiConfig,
  playAudio,
  setMessage,
  refreshInputs,
}: PerformanceSessionInput) {
  const [preview, setPreview] = useState<{ requestedInput: PreviewInput; clip: PreviewClip } | null>(null);
  const [compareVoiceIds, setCompareVoiceIds] = useState<string[]>([]);
  const [compareClips, setCompareClips] = useState<ComparedPerformance[]>([]);
  const [compareArtifacts, setCompareArtifacts] = useState<Record<string, RenderArtifact>>({});
  const [renderArtifact, setRenderArtifact] = useState<RenderArtifact | null>(null);
  const [jobs, setJobs] = useState<DeckJobs>(NO_JOBS);
  const [previewBusy, setPreviewBusy] = useState(false);
  const [compareBusy, setCompareBusy] = useState(false);
  const [renderBusy, setRenderBusy] = useState(false);
  const [compareRenderBusy, setCompareRenderBusy] = useState(false);
  const runs = useRef<Record<DeckJob, AbortController | null>>({ preview: null, compare: null, render: null });
  const savingPreview = useRef(false);
  const savingCompare = useRef(false);
  const targetFor = (voiceId: string): PreviewInput | undefined => {
    const voice = voices.find((item) => item.id === voiceId);
    return voice
      ? previewInput(
          voice,
          scriptText.trim(),
          overrideLanguage ?? voice.language ?? uiConfig.default_language,
          uiConfig,
        )
      : undefined;
  };
  const selectedTarget = selectedVoiceId ? targetFor(selectedVoiceId) : undefined;
  const renderedInput: PreviewInput | undefined = renderArtifact
    ? {
        ...renderArtifact.record,
        base_model_revision: renderArtifact.record.base_model_revision ?? '',
        reference_text_sha256: renderArtifact.record.reference_text_sha256 ?? '',
      }
    : undefined;
  const outputReason = preview
    ? freshnessReason(
        preview.requestedInput,
        preview.clip,
        preview.clip.voice_id === selectedVoiceId ? selectedTarget : undefined,
      )
    : renderedInput
      ? freshnessReason(renderedInput, null, renderedInput.voice_id === selectedVoiceId ? selectedTarget : undefined)
      : null;
  const compared = compareClips.map((performance) => ({
    ...performance,
    freshnessReason: freshnessReason(
      performance.requestedInput,
      performance.clip,
      compareVoiceIds.includes(performance.requestedInput.voice_id)
        ? targetFor(performance.requestedInput.voice_id)
        : undefined,
    ),
  }));
  const compareTargets = compareVoiceIds.map(targetFor).filter((input): input is PreviewInput => input !== undefined);
  const pendingTargets = compareTargets.filter((input) => {
    const previous = compareClips.find((item) => item.requestedInput.voice_id === input.voice_id);
    return !previous?.clip || previous.failureDetail || !samePreviewInput(previous.clip.input, input);
  });
  const nextCompareTargets = pendingTargets.length > 0 ? pendingTargets : compareTargets;
  const retryingFailures =
    nextCompareTargets.length > 0 &&
    nextCompareTargets.every((input) => {
      const previous = compareClips.find((item) => item.requestedInput.voice_id === input.voice_id);
      return previous?.failureDetail && samePreviewInput(previous.requestedInput, input);
    });
  const compareActionLabel = `${retryingFailures ? 'Retry' : 'Compare'} ${nextCompareTargets.length || ''}`.trim();
  const currentTarget = useRef(selectedTarget);
  currentTarget.current = selectedTarget;

  const reportError = async (error: unknown, fallback: string) => {
    setMessage(errorDetail(error, fallback));
    if (inputConflict(error)) {
      try {
        await refreshInputs();
      } catch {
        setMessage(`${errorDetail(error, fallback)} Refresh the studio before retrying.`);
      }
    }
  };

  const busySetters: Record<DeckJob, (busy: boolean) => void> = {
    preview: setPreviewBusy,
    compare: setCompareBusy,
    render: setRenderBusy,
  };
  /** Stop following one kind of deck work (cancelling its job) and leave it idle. */
  const cancel = (which: DeckJob) => {
    runs.current[which]?.abort();
    runs.current[which] = null;
    setJobs((current) => ({ ...current, [which]: null }));
    busySetters[which](false);
    if (which === 'render') savingPreview.current = false;
  };
  /** Start one kind of deck work, cancelling the job it replaces; the returned run follows the new job. */
  const begin = (which: DeckJob) => {
    runs.current[which]?.abort();
    const controller = new AbortController();
    runs.current[which] = controller;
    busySetters[which](true);
    const owns = () => runs.current[which] === controller;
    return {
      signal: controller.signal,
      owns,
      onUpdate: (view: JobView) => {
        if (owns()) setJobs((current) => ({ ...current, [which]: view }));
      },
      end: () => {
        if (owns()) cancel(which);
      },
    };
  };

  const abandonGeneration = () => {
    cancel('preview');
    cancel('compare');
  };

  const generatePreview = async () => {
    if (!selectedTarget?.text || savingPreview.current) return;
    const requestedInput = selectedTarget;
    const run = begin('preview');
    setMessage(null);
    try {
      const request = previewJobRequest([requestedInput], requestedInput.language);
      const view = await runJob(() => submitJob('preview', request), run);
      const clip = finishedStage(view).clip;
      if (!run.owns() || !clip) return;
      setPreview({ requestedInput, clip });
      setRenderArtifact(null);
      if (freshnessReason(requestedInput, clip, currentTarget.current) === null) {
        await playAudio({ id: `preview:${clip.id}`, kind: 'preview', label: clip.voice_id, url: clip.audio_url });
      }
    } catch (error) {
      if (run.owns()) await reportError(error, 'Unable to preview the current voice.');
    } finally {
      run.end();
    }
  };

  const generateCompare = async () => {
    if (!scriptText.trim() || compareVoiceIds.length === 0 || savingCompare.current) return;
    if (compareTargets.length !== compareVoiceIds.length) {
      setMessage('A queued voice is no longer available. Refresh the selection.');
      return;
    }
    const requested = nextCompareTargets;
    const run = begin('compare');
    const retainResults = (results: Array<{ clip: PreviewClip | null; error: Error | null }>, fallback: string) => {
      setCompareClips((current) => {
        const updated = requested.map((input, index) => {
          const result = results[index];
          const previous = current.find((item) => item.requestedInput.voice_id === input.voice_id);
          return {
            requestedInput: input,
            clip: result?.clip ?? previous?.clip ?? null,
            failureDetail: result?.clip ? null : (result?.error?.message ?? fallback),
          };
        });
        return [
          ...current.filter((item) => !requested.some((input) => input.voice_id === item.requestedInput.voice_id)),
          ...updated,
        ];
      });
    };
    setMessage(null);
    try {
      const request = previewJobRequest(requested, overrideLanguage);
      const view = await runJob(() => submitJob('preview', request), run);
      if (!run.owns()) return;
      const results = requested.map((_input, index) => {
        try {
          return { clip: finishedStage(view, index).clip, error: null };
        } catch (error) {
          return { clip: null, error: error as Error };
        }
      });
      retainResults(results, 'No compared performance returned.');
      const failures = results.filter((result) => !result.clip).length;
      if (failures > 0) {
        setMessage(
          `${failures} ${failures === 1 ? 'voice could' : 'voices could'} not be compared. Retry the failed inputs; existing clips remain available.`,
        );
      }
      if (results.some((result) => inputConflict(result.error))) {
        try {
          await refreshInputs();
        } catch {
          setMessage('An input changed. Refresh the studio before retrying; existing clips remain available.');
        }
      }
    } catch (error) {
      if (run.owns()) {
        retainResults([], errorDetail(error, 'Unable to compare the selected voices.'));
        await reportError(error, 'Unable to compare the selected voices.');
      }
    } finally {
      run.end();
    }
  };

  const savePreview = async () => {
    if (savingPreview.current || (!preview && !selectedTarget?.text)) return;
    setMessage(null);
    savingPreview.current = true;
    if (preview) {
      // A preview exports the take that was auditioned, whatever changed since; only a render speaks again.
      setRenderBusy(true);
      try {
        setRenderArtifact(await exportPreviewTake(preview.clip));
      } catch (error) {
        await reportError(error, 'Unable to save the performance.');
      } finally {
        savingPreview.current = false;
        setRenderBusy(false);
      }
      return;
    }
    const request = renderJobRequest(selectedTarget as PreviewInput);
    const run = begin('render');
    try {
      const artifact = finishedStage(await runJob(() => submitJob('render', request), run)).artifact;
      if (!run.owns()) return;
      if (!artifact) throw new Error('The render finished, but its outputs are no longer there.');
      setRenderArtifact(artifact);
    } catch (error) {
      if (run.owns()) await reportError(error, 'Unable to save the performance.');
    } finally {
      run.end();
    }
  };

  const saveCompare = async () => {
    const clips = compareClips.flatMap((item) => (item.clip ? [item.clip] : []));
    if (savingCompare.current || compareBusy || clips.length === 0) return;
    savingCompare.current = true;
    setCompareRenderBusy(true);
    setMessage(null);
    const results = await Promise.allSettled(
      clips.map(async (clip) => ({ id: clip.id, artifact: await exportPreviewTake(clip) })),
    );
    const failures: string[] = [];
    const saved: Record<string, RenderArtifact> = {};
    for (const result of results) {
      if (result.status === 'fulfilled') saved[result.value.id] = result.value.artifact;
      else failures.push(errorDetail(result.reason, 'Unable to save a compared clip.'));
    }
    setCompareArtifacts((current) => ({ ...current, ...saved }));
    if (failures.length > 0)
      setMessage(`${failures.length} compared clip(s) could not be saved. ${failures.join(' ')}`);
    savingCompare.current = false;
    setCompareRenderBusy(false);
  };

  return {
    previewClip: preview?.clip ?? null,
    outputReason,
    compareVoiceIds,
    compareActionLabel,
    compareClips: compared,
    compareArtifacts,
    renderArtifact,
    jobs,
    previewBusy,
    compareBusy,
    renderBusy,
    compareRenderBusy,
    generatePreview,
    generateCompare,
    savePreview,
    saveCompare,
    abandonGeneration,
    cancelJob: cancel,
    toggleCompare: (voiceId: string) =>
      setCompareVoiceIds((current) =>
        current.includes(voiceId) ? current.filter((id) => id !== voiceId) : [...current, voiceId],
      ),
    removeCompareVoice: (voiceId: string) => setCompareVoiceIds((current) => current.filter((id) => id !== voiceId)),
  };
}
