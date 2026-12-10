import { randomBytes } from 'node:crypto';
import type { APIRequestContext, Request, Route } from '@playwright/test';

import type {
  CloneReviewDraft,
  JobKind,
  JobView,
  ModelIdentity,
  PreviewClip,
  ReferenceIdentity,
  StageState,
  StageView,
} from '../src/lib/types';

/** A job as the Studio sends it; the page stamps `received_at` itself. */
export type StudioJob = Omit<JobView, 'received_at'>;

export interface PreviewJobRequest {
  voice_ids: string[];
  text: string;
  language: string | null;
  expected_languages: Record<string, string>;
  expected_references: Record<string, ReferenceIdentity>;
  expected_model: ModelIdentity;
}

const OBSERVED_AT = '2026-12-10T12:00:00+00:00';
const ENDED = new Set(['done', 'failed', 'cancelled']);

export function jobId(): string {
  return randomBytes(16).toString('hex');
}

/** The `request` a page submitted to `POST /api/jobs/{kind}`. */
export function submittedRequest<T = Record<string, unknown>>(request: Request): T {
  return (request.postDataJSON() as { request: T }).request;
}

export function stage(index: number, fields: Partial<StageView> = {}): StageView {
  return {
    index,
    state: 'done',
    since: OBSERVED_AT,
    error: null,
    clip: null,
    artifact: null,
    voice_id: null,
    review: null,
    ...fields,
  };
}

export function failedStage(index: number, message: string, code = 'generation'): StageView {
  return stage(index, { state: 'failed', error: { code, message } });
}

/** A job that has already ended with `stages`, as the Studio answers a submission whose stages all ended. */
export function endedJob(kind: JobKind, stages: StageView[], id = jobId()): StudioJob {
  const states = new Set<StageState>(stages.map((item) => item.state));
  const state = states.has('cancelled') ? 'cancelled' : states.has('failed') ? 'failed' : 'done';
  return {
    id,
    kind,
    state,
    since: OBSERVED_AT,
    submitted_at: OBSERVED_AT,
    revision: 2,
    cancel_requested: false,
    cancel_held: false,
    reason: null,
    ahead: 0,
    observed_at: OBSERVED_AT,
    stages,
  };
}

/** The take a preview stage reports for the `index`th voice the page asked for, pinned to what it asked. */
export function previewClip(request: PreviewJobRequest, index: number, id: string): PreviewClip {
  const voiceId = request.voice_ids[index] ?? 'missing_voice';
  const language = request.language ?? request.expected_languages[voiceId] ?? 'English';
  return {
    id: `${id}.${index}`,
    job_id: id,
    stage: index,
    voice_id: voiceId,
    kind: 'generated',
    language,
    audio_url: `/api/jobs/${id}/stages/${index}/audio`,
    input: {
      voice_id: voiceId,
      text: request.text,
      language,
      ...(request.expected_references[voiceId] as ReferenceIdentity),
      ...request.expected_model,
    },
  };
}

export async function fulfillJob(route: Route, job: StudioJob): Promise<void> {
  await route.fulfill({ status: 202, json: job });
}

/** Answer a preview submission as a job whose takes are all done (their audio is not served). */
export async function fulfillPreview(route: Route, id = jobId()): Promise<void> {
  const request = submittedRequest<PreviewJobRequest>(route.request());
  const stages = request.voice_ids.map((_voice, index) => stage(index, { clip: previewClip(request, index, id) }));
  await fulfillJob(route, endedJob('preview', stages, id));
}

/** Answer a preview submission as a job whose every stage failed with `message`. */
export async function fulfillFailedPreview(route: Route, message: string, code = 'generation'): Promise<void> {
  const request = submittedRequest<PreviewJobRequest>(route.request());
  await fulfillJob(
    route,
    endedJob(
      'preview',
      request.voice_ids.map((_voice, index) => failedStage(index, message, code)),
    ),
  );
}

/** A review job that has finished, with its draft; `fields` override the draft's defaults. */
export function reviewedJob(fields: Partial<CloneReviewDraft> = {}): StudioJob {
  const id = jobId();
  const review: CloneReviewDraft = {
    job_id: id,
    suggested_voice_id: 'reviewed-voice',
    transcript: 'Hello from local STT.',
    language: 'English',
    duration_seconds: 4,
    segments: [],
    audio_url: `/api/jobs/${id}/stages/0/audio`,
    ...fields,
  };
  return endedJob('review', [stage(0, { review })], id);
}

/** An answer to a job submission, as the page or a route handler received it. */
interface Submitted {
  json(): Promise<unknown>;
}

/** Follow a submitted job, through the Studio itself, until it ends. */
export async function jobOutcome(
  request: APIRequestContext,
  baseUrl: string,
  submitted: Submitted,
): Promise<StudioJob> {
  let view = (await submitted.json()) as StudioJob;
  while (!ENDED.has(view.state)) {
    const next = await request.get(`${baseUrl}/api/jobs/${view.id}?wait=5&revision=${view.revision}`);
    view = (await next.json()) as StudioJob;
  }
  return view;
}

/** The take of a preview job's first stage, once it has run. */
export async function previewOutcome(request: APIRequestContext, baseUrl: string, submitted: Submitted) {
  const clip = (await jobOutcome(request, baseUrl, submitted)).stages[0]?.clip;
  if (!clip) throw new Error('The preview job ended without its take.');
  return clip;
}
