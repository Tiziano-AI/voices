import { startTransition, useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';

import { deleteVoice, fetchService, fetchUiConfig, fetchVoiceDetail, fetchVoices } from '../lib/api';
import {
  errorDetail,
  FALLBACK_CONFIG,
  integrityErrorDetail,
  resolveInitialTheme,
  THEME_STORAGE_KEY,
} from '../lib/appState';
import {
  dismissRefusedCancels,
  jobCancelNotice,
  jobCancelRefused,
  jobConnection,
  jobQueuePause,
  subscribeJobWatch,
} from '../lib/jobs';
import type { StudioThemeId } from '../lib/themes';
import type { CreationMode, JobProblem, UiConfig, VoiceDetail, VoiceSummary } from '../lib/types';
import type { StudioController } from './studioControllerTypes';
import { useAudioSession } from './useAudioSession';
import { useAuditionBoard } from './useAuditionBoard';
import { usePerformanceSession } from './usePerformanceSession';

export function useStudioController(): StudioController {
  const audioSession = useAudioSession();
  const [theme, setTheme] = useState<StudioThemeId>(resolveInitialTheme);
  const [uiConfig, setUiConfig] = useState<UiConfig>(FALLBACK_CONFIG);
  const [voices, setVoices] = useState<VoiceSummary[]>([]);
  const [selectedVoiceId, setSelectedVoiceId] = useState<string | null>(null);
  const [selectedVoiceDetail, setSelectedVoiceDetail] = useState<VoiceDetail | null>(null);
  const [scriptText, setScriptText] = useState('');
  const [searchQuery, setSearchQuery] = useState('');
  const [creationMode, setCreationMode] = useState<CreationMode>('design');
  const [creationOpen, setCreationOpen] = useState(false);
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [creationMessage, setCreationMessage] = useState<string | null>(null);
  const [edgeMessage, setEdgeMessage] = useState<string | null>(null);
  const [libraryIntegrityError, setLibraryIntegrityError] = useState<string | null>(null);
  const [bootstrapError, setBootstrapError] = useState<string | null>(null);
  const [appLoading, setAppLoading] = useState(true);
  const [overrideLanguage, setOverrideLanguage] = useState<string | null>(null);
  const [detailReloadCount, setDetailReloadCount] = useState(0);
  const detailRequestIdRef = useRef(0);
  const connection = useSyncExternalStore(subscribeJobWatch, jobConnection);
  const queuePause = useSyncExternalStore(subscribeJobWatch, jobQueuePause);
  const cancelNotice = useSyncExternalStore(subscribeJobWatch, jobCancelNotice);
  const cancelRefused = useSyncExternalStore(subscribeJobWatch, jobCancelRefused);
  const [jobProblems, setJobProblems] = useState<JobProblem[]>([]);
  const selectedVoice = voices.find((voice) => voice.id === selectedVoiceId);
  const activeVoiceDetail = selectedVoiceDetail?.summary.id === selectedVoiceId ? selectedVoiceDetail : null;

  const refreshVoices = useCallback(async (preferredVoiceId: string | null = null) => {
    const nextVoices = await fetchVoices();
    setLibraryIntegrityError(null);
    setBootstrapError(null);
    startTransition(() => {
      setVoices(nextVoices);
      if (nextVoices.length === 0) {
        setSelectedVoiceId(null);
        setSelectedVoiceDetail(null);
        return;
      }
      const preferred = preferredVoiceId && nextVoices.some((voice) => voice.id === preferredVoiceId);
      const nextSelectedVoiceId = preferred ? preferredVoiceId : (nextVoices[nextVoices.length - 1]?.id ?? null);
      setSelectedVoiceId(nextSelectedVoiceId);
      setSelectedVoiceDetail((current) => (current?.summary.id === nextSelectedVoiceId ? current : null));
    });
  }, []);
  const refreshInputs = useCallback(async () => {
    setUiConfig(await fetchUiConfig());
    await refreshVoices(selectedVoiceId);
  }, [refreshVoices, selectedVoiceId]);

  const bootstrapStudio = useCallback(async () => {
    setAppLoading(true);
    setBootstrapError(null);
    setEdgeMessage(null);
    try {
      setUiConfig(await fetchUiConfig());
      // What the Studio leaves as it is (job folders, interrupted saves) is told, never awaited: they hold up no other work. A Studio that
      // cannot answer this shows that where the page next asks it for anything.
      void fetchService().then(
        (service) => setJobProblems(service.queue.problems),
        () => undefined,
      );
      await refreshVoices();
    } catch (error) {
      const integrityDetail = integrityErrorDetail(error);
      if (integrityDetail !== null) {
        setLibraryIntegrityError(integrityDetail);
        return;
      }
      setLibraryIntegrityError(null);
      setBootstrapError(errorDetail(error, 'Unable to load the studio.'));
    } finally {
      setAppLoading(false);
    }
  }, [refreshVoices]);

  const performance = usePerformanceSession({
    voices,
    selectedVoiceId,
    scriptText,
    overrideLanguage,
    uiConfig,
    playAudio: audioSession.play,
    setMessage: setEdgeMessage,
    refreshInputs,
  });
  const auditionBoard = useAuditionBoard({
    voices,
    defaultLanguage: uiConfig.default_language,
    model: uiConfig,
    scriptText,
    playAudio: audioSession.play,
    refreshInputs,
  });

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    window.localStorage.setItem(THEME_STORAGE_KEY, theme);
  }, [theme]);
  useEffect(() => {
    void bootstrapStudio();
  }, [bootstrapStudio]);
  useEffect(() => {
    void detailReloadCount;
    const requestId = ++detailRequestIdRef.current;
    if (!selectedVoice) {
      setSelectedVoiceDetail(null);
      return;
    }
    setSelectedVoiceDetail(null);
    void fetchVoiceDetail(selectedVoice.id)
      .then((detail) => {
        if (requestId === detailRequestIdRef.current) setSelectedVoiceDetail(detail);
      })
      .catch((error: unknown) => {
        if (requestId === detailRequestIdRef.current)
          setEdgeMessage(errorDetail(error, 'Unable to load voice details.'));
      });
  }, [selectedVoice, detailReloadCount]);

  const openCreation = (mode: CreationMode) => {
    performance.abandonGeneration();
    audioSession.stop();
    setCreationMode(mode);
    setCreationOpen(true);
    setCreationMessage(null);
    setEdgeMessage(null);
  };
  const selectVoice = (voiceId: string) => {
    if (voiceId === selectedVoiceId) {
      if (activeVoiceDetail === null) {
        setEdgeMessage(null);
        setDetailReloadCount((count) => count + 1);
      }
      return;
    }
    performance.abandonGeneration();
    setSelectedVoiceId(voiceId);
    setSelectedVoiceDetail(null);
    setEdgeMessage(null);
    audioSession.stop();
  };
  const auditionReference = async (voiceId: string) => {
    setEdgeMessage(null);
    await audioSession.play({
      id: `reference:${voiceId}`,
      kind: 'reference',
      label: voices.find((voice) => voice.id === voiceId)?.name ?? voiceId,
      url: `/api/voices/${voiceId}/reference-audio`,
    });
  };
  const handleDeleteVoice = async (voice: VoiceSummary) => {
    if (!window.confirm(`Delete voice '${voice.name}'?`)) return;
    try {
      await deleteVoice(voice);
      performance.abandonGeneration();
      performance.removeCompareVoice(voice.id);
      setInspectorOpen(false);
      await refreshVoices(selectedVoiceId === voice.id ? null : selectedVoiceId);
    } catch (error) {
      const integrityDetail = integrityErrorDetail(error);
      if (integrityDetail !== null) {
        setLibraryIntegrityError(integrityDetail);
        setBootstrapError(null);
        return;
      }
      setEdgeMessage(errorDetail(error, 'Unable to delete the voice.'));
    }
  };
  /** A voice saved in the creation dialog joins the library, selected; the dialog closes unless it still holds work. */
  const handleVoiceCreated = async (detail: VoiceDetail, close: boolean) => {
    if (close) {
      setCreationOpen(false);
    }
    setCreationMessage(null);
    setEdgeMessage(null);
    await refreshVoices(detail.record.id);
    setSelectedVoiceDetail(detail);
  };

  return {
    state: {
      theme,
      uiConfig,
      voices,
      selectedVoiceId,
      activeVoiceDetail,
      scriptText,
      previewClip: performance.previewClip,
      outputReason: performance.outputReason,
      compareVoiceIds: performance.compareVoiceIds,
      compareActionLabel: performance.compareActionLabel,
      compareClips: performance.compareClips,
      compareArtifacts: performance.compareArtifacts,
      renderArtifact: performance.renderArtifact,
      deckJobs: performance.jobs,
      jobConnection: connection,
      jobQueuePause: queuePause,
      jobCancelNotice: cancelNotice,
      jobCancelRefused: cancelRefused,
      jobProblems,
      previewBusy: performance.previewBusy,
      compareBusy: performance.compareBusy,
      renderBusy: performance.renderBusy,
      compareRenderBusy: performance.compareRenderBusy,
      searchQuery,
      creationMode,
      creationOpen,
      inspectorOpen,
      creationMessage,
      edgeMessage,
      libraryIntegrityError,
      bootstrapError,
      appLoading,
      overrideLanguage,
      hasVoices: voices.length > 0,
      audioSession: audioSession.state,
      auditionBoard: auditionBoard.state,
    },
    actions: {
      bootstrapStudio,
      setTheme,
      setSearchQuery,
      setScriptText,
      setOverrideLanguage,
      setCreationMessage,
      openCreation,
      // A take or clone review played from the dialog has no Stop there, so it ends with its tab or the dialog.
      closeCreation: () => {
        audioSession.stop();
        setCreationOpen(false);
      },
      changeCreationMode: (mode) => {
        if (mode === creationMode) {
          return; // The tab already shown: nothing changes, and what plays keeps playing.
        }
        audioSession.stop();
        setCreationMode(mode);
        setCreationMessage(null);
      },
      openInspector: () => setInspectorOpen(true),
      closeInspector: () => setInspectorOpen(false),
      selectVoice,
      auditionReference,
      preview: performance.generatePreview,
      compare: performance.generateCompare,
      render: performance.savePreview,
      renderCompareSet: performance.saveCompare,
      cancelDeckJob: performance.cancelJob,
      dismissRefusedCancels,
      toggleCompare: performance.toggleCompare,
      deleteVoice: handleDeleteVoice,
      voiceCreated: handleVoiceCreated,
      batchCreated: async (preferredVoiceId) => {
        setCreationMessage(null);
        setEdgeMessage(null);
        await refreshVoices(preferredVoiceId);
      },
      playAudio: audioSession.play,
      stopAudio: audioSession.stop,
      auditionBoard: auditionBoard.actions,
    },
  };
}
