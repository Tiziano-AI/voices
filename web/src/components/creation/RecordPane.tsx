import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { type RecorderMode, useRecorder } from '../../hooks/useRecorder';
import { useReviewJob } from '../../hooks/useReviewJob';
import { saveClone } from '../../lib/api';
import type { CloneReviewDraft } from '../../lib/types';
import { JobNotice } from '../JobNotice';
import { type CreationPaneProps, displayNameFromVoiceId, typedLoss } from './shared';

function takeFilename(blob: Blob): string {
  const extension = blob.type.includes('mp4') ? 'mp4' : blob.type.includes('ogg') ? 'ogg' : 'webm';
  return `recorded-take.${extension}`;
}

interface RecordPaneProps extends CreationPaneProps {
  /** Told whenever the microphone starts or stops being in use, so the dialog keeps this form in view meanwhile. */
  onCapturing: (capturing: boolean) => void;
}

export function RecordPane({ config, onCreated, onError, onPlayReviewAudio, onUnsaved, onCapturing }: RecordPaneProps) {
  const { audioBlob, consumeAudioBlob, elapsedSeconds, error, isRecording, level, reset, start, status, stop } =
    useRecorder();
  const [recordLanguage, setRecordLanguage] = useState(config.default_language);
  const [recordName, setRecordName] = useState('');
  const [recordVoiceId, setRecordVoiceId] = useState('');
  const [recordOverwrite, setRecordOverwrite] = useState(false);
  const [recordMode, setRecordMode] = useState<RecorderMode>('guided');
  const [customGuidedScript, setCustomGuidedScript] = useState(false);
  // The person's own script once they edit it; until then a custom script follows the language, as the default does.
  const [ownScript, setOwnScript] = useState<string | null>(null);
  const scriptLabelId = useId();
  const [recordReview, setRecordReview] = useState<CloneReviewDraft | null>(null);
  const [recordReviewName, setRecordReviewName] = useState('');
  const [recordReviewVoiceId, setRecordReviewVoiceId] = useState('');
  const [recordReviewTranscript, setRecordReviewTranscript] = useState('');
  const [recordSaveBusy, setRecordSaveBusy] = useState(false);
  const reviewJob = useReviewJob();
  const recordReviewBusy = reviewJob.busy;
  const [recordErrorMessage, setRecordErrorMessage] = useState<string | null>(null);
  const [takeUrl, setTakeUrl] = useState<string | null>(null);
  const saveRequestIdRef = useRef(0);
  const saveAbortControllerRef = useRef<AbortController | null>(null);
  const recordLanguageRef = useRef(recordLanguage);
  const recordModeRef = useRef(recordMode);
  const recordNameRef = useRef(recordName);
  const recordVoiceIdRef = useRef(recordVoiceId);
  // The microphone is in use only while it is being asked for or recording; a stopped take is merely held.
  const capturing = status === 'requesting' || status === 'recording';
  const taken = audioBlob !== null || recordReview !== null || recordReviewBusy || recordSaveBusy;
  const languageScript = config.guided_scripts[recordLanguage] ?? '';
  const guidedScript = customGuidedScript && ownScript !== null ? ownScript : languageScript;
  const writtenScript = guidedScript === languageScript ? '' : guidedScript;
  // Waiting for microphone permission holds no take yet, so only what was typed counts then.
  const unsaved =
    status === 'recording'
      ? 'the take you are recording'
      : taken
        ? 'the take you recorded'
        : typedLoss('Record live', [
            ['name', recordName],
            ['voice id', recordVoiceId],
            ['guided script', writtenScript],
          ]);

  useEffect(() => {
    onUnsaved(unsaved);
  }, [onUnsaved, unsaved]);

  useEffect(() => {
    onCapturing(capturing);
  }, [capturing, onCapturing]);

  useEffect(() => {
    recordLanguageRef.current = recordLanguage;
    recordModeRef.current = recordMode;
    recordNameRef.current = recordName;
    recordVoiceIdRef.current = recordVoiceId;
  }, [recordLanguage, recordMode, recordName, recordVoiceId]);

  useEffect(
    () => () => {
      saveRequestIdRef.current += 1;
      saveAbortControllerRef.current?.abort();
      saveAbortControllerRef.current = null;
    },
    [],
  );

  useEffect(() => {
    if (!audioBlob) {
      setTakeUrl(null);
      return;
    }
    const url = URL.createObjectURL(audioBlob);
    setTakeUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [audioBlob]);

  const reviewRecordedTake = useCallback(async () => {
    if (audioBlob === null) {
      return;
    }

    const reviewLanguage = recordLanguageRef.current;
    const reviewMode = recordModeRef.current;
    const reviewName = recordNameRef.current;
    const reviewVoiceId = recordVoiceIdRef.current;

    setRecordErrorMessage(null);
    onError(null);
    try {
      const recordedFile = new File([audioBlob], takeFilename(audioBlob), {
        type: audioBlob.type || 'audio/webm',
      });
      const review = await reviewJob.review({
        file: recordedFile,
        language: reviewLanguage,
        reviewPolicy: reviewMode === 'guided' ? 'record_guided' : 'record_free',
        transcript: null,
        name: reviewName || null,
        voiceId: reviewVoiceId || null,
      });
      if (!review) {
        return;
      }
      setRecordReview(review);
      setRecordReviewVoiceId(review.suggested_voice_id);
      setRecordReviewName(reviewName || displayNameFromVoiceId(review.suggested_voice_id));
      setRecordReviewTranscript(review.transcript);
      consumeAudioBlob();
    } catch (error) {
      const detail = error instanceof Error ? error.message : 'Unable to review the recorded take.';
      setRecordErrorMessage(detail);
      onError(detail);
    }
  }, [audioBlob, consumeAudioBlob, onError, reviewJob.review]);

  useEffect(() => {
    void reviewRecordedTake();
  }, [reviewRecordedTake]);

  const guidedLimit = config.guided_record_target_seconds;
  const recorderModeLabel = useMemo(() => (recordMode === 'guided' ? 'Guided read' : 'Free take'), [recordMode]);
  const recordStartDisabled =
    status === 'requesting' || status === 'processing' || audioBlob !== null || recordReviewBusy || recordSaveBusy;
  const recordResetDisabled = isRecording || recordReviewBusy || recordSaveBusy;
  const captureSettingsDisabled = status === 'requesting' || isRecording || audioBlob !== null;

  const handleRecordStart = async () => {
    if (recordStartDisabled) {
      return;
    }
    setRecordErrorMessage(null);
    onError(null);
    await start({ mode: recordMode, limitSeconds: guidedLimit });
  };

  const handleRecordSave = async () => {
    if (!recordReview) {
      return;
    }
    saveRequestIdRef.current += 1;
    const requestId = saveRequestIdRef.current;
    const abortController = new AbortController();
    saveAbortControllerRef.current = abortController;
    setRecordSaveBusy(true);
    setRecordErrorMessage(null);
    onError(null);
    try {
      const detail = await saveClone({
        reviewJobId: recordReview.job_id,
        voiceId: recordReviewVoiceId,
        name: recordReviewName,
        transcript: recordReviewTranscript,
        overwrite: recordOverwrite,
        signal: abortController.signal,
      });
      if (requestId !== saveRequestIdRef.current) {
        return;
      }
      onCreated(detail);
    } catch (error) {
      if (requestId !== saveRequestIdRef.current) {
        return;
      }
      const detail = error instanceof Error ? error.message : 'Unable to save the recorded voice.';
      setRecordErrorMessage(detail);
      onError(detail);
    } finally {
      if (saveAbortControllerRef.current === abortController) {
        saveAbortControllerRef.current = null;
      }
      if (requestId === saveRequestIdRef.current) {
        setRecordSaveBusy(false);
      }
    }
  };

  if (!recordReview) {
    return (
      <section className="creation-body">
        <div className="form-grid-two">
          <label>
            <span>Name</span>
            <input value={recordName} onChange={(event) => setRecordName(event.target.value)} placeholder="Optional" />
          </label>
          <label>
            <span>Language</span>
            <select
              value={recordLanguage}
              onChange={(event) => setRecordLanguage(event.target.value)}
              disabled={captureSettingsDisabled}
            >
              {config.supported_languages.map((language) => (
                <option key={language} value={language}>
                  {language}
                </option>
              ))}
            </select>
          </label>
        </div>
        <div className="form-grid-two">
          <label>
            <span>Voice id</span>
            <input
              value={recordVoiceId}
              onChange={(event) => setRecordVoiceId(event.target.value)}
              placeholder="Optional"
            />
          </label>
          <label>
            <span>Capture mode</span>
            <select
              value={recordMode}
              onChange={(event) => setRecordMode(event.target.value as RecorderMode)}
              disabled={captureSettingsDisabled}
            >
              <option value="guided">Guided</option>
              <option value="free">Free</option>
            </select>
          </label>
        </div>
        <label className="checkbox-row">
          <input
            type="checkbox"
            checked={recordOverwrite}
            onChange={(event) => setRecordOverwrite(event.target.checked)}
          />
          <span>Overwrite existing voice</span>
        </label>
        {recordMode === 'guided' ? (
          <div className="guided-script-panel">
            <div className="script-header">
              <span id={scriptLabelId}>Guided script</span>
              <label className="checkbox-row compact-checkbox">
                <input
                  type="checkbox"
                  checked={customGuidedScript}
                  onChange={(event) => {
                    setCustomGuidedScript(event.target.checked);
                    setOwnScript(null); // Unticked, the language's script shows again; ticked, it starts from that.
                  }}
                  disabled={captureSettingsDisabled}
                />
                <span>Custom</span>
              </label>
            </div>
            <textarea
              aria-labelledby={scriptLabelId}
              value={guidedScript}
              onChange={(event) => setOwnScript(event.target.value === languageScript ? null : event.target.value)}
              rows={6}
              disabled={!customGuidedScript || captureSettingsDisabled}
            />
            <p className="muted-copy">Auto-stops after {guidedLimit.toFixed(0)}s.</p>
          </div>
        ) : (
          <p className="muted-copy">
            Free mode records until you stop. Takes under {config.free_record_minimum_seconds.toFixed(0)}s are rejected.
          </p>
        )}
        <div className="record-panel">
          <div className="record-readout">
            <span>{recorderModeLabel}</span>
            <strong>{elapsedSeconds.toFixed(1)}s</strong>
          </div>
          <div className="level-meter" aria-hidden="true">
            <div className="level-meter-fill" style={{ width: `${Math.max(level * 100, 4)}%` }} />
          </div>
          <div className="primary-action-row">
            {isRecording ? (
              <button type="button" className="primary-button" onClick={stop}>
                Stop
              </button>
            ) : (
              <button
                type="button"
                className="primary-button"
                onClick={() => void handleRecordStart()}
                disabled={recordStartDisabled}
              >
                {status === 'requesting' ? 'Requesting mic…' : 'Start recording'}
              </button>
            )}
            <button
              type="button"
              className="ghost-button"
              onClick={() => {
                setRecordErrorMessage(null);
                reset();
              }}
              disabled={recordResetDisabled}
            >
              Reset
            </button>
          </div>
        </div>
        {error ? <p className="edge-message">{error}</p> : null}
        {recordErrorMessage ? <p className="edge-message">{recordErrorMessage}</p> : null}
        {audioBlob && recordErrorMessage && !recordReviewBusy ? (
          <div className="review-panel">
            <p className="muted-copy">
              Your take is kept while this recording panel stays open. Retry review without recording again, download
              it, or reset to discard it.
            </p>
            <div className="primary-action-row">
              <button type="button" className="primary-button" onClick={() => void reviewRecordedTake()}>
                Retry review
              </button>
              {takeUrl ? (
                <a className="ghost-button" href={takeUrl} download={takeFilename(audioBlob)}>
                  Download take
                </a>
              ) : null}
            </div>
          </div>
        ) : null}
        {recordReviewBusy ? <p className="muted-copy">Preparing transcript review…</p> : null}
        <JobNotice
          job={reviewJob.job}
          label="the transcript review"
          onCancel={() => {
            reviewJob.stop();
            setRecordErrorMessage('Transcript review cancelled.');
          }}
        />
      </section>
    );
  }

  return (
    <section className="creation-body">
      <div className="review-panel">
        <button
          type="button"
          className="ghost-button"
          onClick={() =>
            onPlayReviewAudio({
              id: `review:${recordReview.job_id}`,
              kind: 'review',
              label: recordReviewName || recordReview.suggested_voice_id,
              url: recordReview.audio_url,
            })
          }
        >
          Play take
        </button>
        <p className="muted-copy">Listen, edit the transcript if needed, then save it as a clone voice.</p>
      </div>
      <div className="form-grid-two">
        <label>
          <span>Name</span>
          <input value={recordReviewName} onChange={(event) => setRecordReviewName(event.target.value)} />
        </label>
        <label>
          <span>Voice id</span>
          <input value={recordReviewVoiceId} onChange={(event) => setRecordReviewVoiceId(event.target.value)} />
        </label>
      </div>
      <label>
        <span>Transcript</span>
        <textarea
          value={recordReviewTranscript}
          onChange={(event) => setRecordReviewTranscript(event.target.value)}
          rows={5}
        />
      </label>
      {recordErrorMessage ? <p className="edge-message">{recordErrorMessage}</p> : null}
      <div className="segment-list">
        {recordReview.segments.map((segment) => (
          <div key={`${segment.start}-${segment.end}-${segment.text}`} className="segment-row">
            <span>{segment.start.toFixed(1)}s</span>
            <span>{segment.end.toFixed(1)}s</span>
            <span>{segment.text}</span>
          </div>
        ))}
      </div>
      <div className="primary-action-row">
        <button
          type="button"
          className="ghost-button"
          onClick={() => {
            saveRequestIdRef.current += 1;
            saveAbortControllerRef.current?.abort();
            saveAbortControllerRef.current = null;
            setRecordSaveBusy(false);
            setRecordErrorMessage(null);
            setRecordReview(null);
            setRecordReviewName('');
            setRecordReviewVoiceId('');
            setRecordReviewTranscript('');
            reset();
          }}
        >
          Retry
        </button>
        <button type="button" className="primary-button" onClick={handleRecordSave} disabled={recordSaveBusy}>
          {recordSaveBusy ? 'Saving…' : 'Save recording'}
        </button>
      </div>
    </section>
  );
}
