export type SourceKind = 'design' | 'clone';

export interface EdgeErrorPayload {
  error_code: string;
  detail: string;
}

/** The machine whose Studio this is. */
export type Home = 'mac' | 'spark';

export interface UiConfig {
  home: Home;
  compute_backend?: 'mlx' | 'dgx';
  base_model_id: string;
  base_model_revision: string;
  supported_languages: string[];
  default_language: string;
  guided_record_target_seconds: number;
  free_record_minimum_seconds: number;
  guided_scripts: Record<string, string>;
}

export interface VoiceRecord {
  schema_version: 2;
  id: string;
  name: string;
  created_at: string;
  language: string;
  base_model_id: string;
  reference_text: string;
  reference_sha256: string;
  source:
    | {
        kind: 'design';
        model_id: string;
        instruct: string;
      }
    | {
        kind: 'clone';
      };
}

export interface VoiceSummary {
  id: string;
  name: string;
  language: string;
  source_kind: SourceKind;
  description: string;
  created_at: string;
  reference_sha256: string;
  reference_text_sha256: string;
  /** This save of the voice; a delete names it, so it never removes a voice saved again under the same id. */
  generation: string;
}

export interface ReferenceIdentity {
  reference_sha256: string;
  reference_text_sha256: string;
}

export interface ModelIdentity {
  base_model_id: string;
  base_model_revision: string;
}

export interface PreviewInput extends ReferenceIdentity, ModelIdentity {
  voice_id: string;
  text: string;
  language: string;
}

export interface VoiceDetail {
  summary: VoiceSummary;
  record: VoiceRecord;
  reference_text: string;
  reference_audio_url: string;
}

/** One take a preview job kept: stage ``stage`` of job ``job_id``, playable and exportable once. */
export interface PreviewClip {
  id: string;
  job_id: string;
  stage: number;
  voice_id: string;
  kind: 'generated' | 'reference';
  language: string;
  audio_url: string;
  input: PreviewInput;
}

export interface ComparedPerformance {
  requestedInput: PreviewInput;
  clip: PreviewClip | null;
  failureDetail: string | null;
  freshnessReason?: string | null;
}

export interface RenderArtifact {
  record: {
    schema_version: 2;
    voice_id: string;
    created_at: string;
    language: string;
    base_model_id: string;
    base_model_revision: string | null;
    text: string;
    output_audio: string;
    reference_voice_id: string;
    reference_sha256: string;
    reference_text_sha256: string | null;
  };
  audio_url: string;
  sidecar_url: string;
}

export interface TranscriptionSegment {
  text: string;
  language: string;
  start: number;
  end: number;
}

export interface CloneReviewDraft {
  job_id: string;
  suggested_voice_id: string;
  transcript: string;
  language: string;
  duration_seconds: number;
  segments: TranscriptionSegment[];
  audio_url: string;
}

/** What saving a voice id would do: create it, replace the saved voice (overwrite) or be refused (it exists). */
export type VoiceSaveOutcome = 'create' | 'replace' | 'refuse';

/** One prompt-pack row as the Studio parsed it: what it would design and what saving its id would do now. */
export interface PromptPackRow {
  voice_id: string;
  name: string;
  instruct: string;
  reference_text: string | null;
  language: string;
  save: VoiceSaveOutcome;
}

export type JobKind = 'preview' | 'render' | 'design' | 'review';
export type JobState = 'queued' | 'running' | 'publishing' | 'done' | 'failed' | 'cancelled';
export type StageState = 'pending' | 'running' | 'publishing' | 'done' | 'failed' | 'cancelled';

/** Why a job waits, and since when (the Studio's clock); `queue_stalled` while the queue is paused. */
export interface JobWaitReason {
  code: string;
  text: string;
  holder: string | null;
  since: string;
}

/** One stage of a job and, once done, what it produced for its kind. */
export interface StageView {
  index: number;
  state: StageState;
  since: string;
  error: { code: string; message: string } | null;
  clip: PreviewClip | null;
  artifact: RenderArtifact | null;
  voice_id: string | null;
  review: CloneReviewDraft | null;
}

/**
 * A job as the Studio reported it. `ahead` (open jobs submitted before it) is set while it is queued, and `reason`
 * then too, or on any job not ended while the queue is paused; `observed_at` is the Studio's clock at that report
 * and `received_at` this page's clock on receiving it. `cancel_held`: the Studio honours its cancel but cannot save
 * it yet, so a restart before then would forget it.
 */
export interface JobView {
  id: string;
  kind: JobKind;
  state: JobState;
  since: string;
  submitted_at: string;
  revision: number;
  cancel_requested: boolean;
  cancel_held: boolean;
  reason: JobWaitReason | null;
  ahead: number;
  observed_at: string;
  stages: StageView[];
  received_at: number;
}

/** What the Studio leaves as it is: a job folder whose record cannot be read, or a save it could not finish. */
export interface JobProblem {
  folder: string;
  text: string;
}

/** What serves this Studio; the page reads the job folders and interrupted saves it leaves as they are. */
export interface ServiceView {
  home: Home;
  queue: { problems: JobProblem[] };
}

export type CreationMode = 'design' | 'clone' | 'record';

export type AudioSourceKind = 'reference' | 'preview' | 'compare' | 'board' | 'review';

export interface AudioSource {
  id: string;
  kind: AudioSourceKind;
  label: string;
  url: string;
}

export type AudioSessionStatus = 'idle' | 'loading' | 'playing' | 'paused' | 'blocked' | 'error';
export type AudioPlayResult = 'playing' | 'blocked' | 'error' | 'superseded';

export interface AudioSessionState {
  status: AudioSessionStatus;
  source: AudioSource | null;
  message: string | null;
}

export interface ClipPosition {
  x: number;
  y: number;
}

export interface ClipCandidate {
  id: string;
  voiceName: string;
  requestedInput: PreviewInput;
  attempt: number;
  generationStatus: 'pending' | 'ready' | 'failed' | 'cancelled';
  /** The card's preview job while it has not ended. */
  job: JobView | null;
  clip: PreviewClip | null;
  position: ClipPosition;
  renderArtifact: RenderArtifact | null;
  generationError: string | null;
  saveStatus: 'idle' | 'saving' | 'saved' | 'failed';
  saveError: string | null;
}

export type AuditionLanguageFilter = 'all' | string;
