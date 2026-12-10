import type {
  EdgeErrorPayload,
  PreviewClip,
  PromptPackRow,
  RenderArtifact,
  UiConfig,
  VoiceDetail,
  VoiceSummary,
} from './types';

export class EdgeRequestError extends Error {
  readonly payload: EdgeErrorPayload;
  readonly status: number;

  constructor(status: number, payload: EdgeErrorPayload) {
    super(payload.detail);
    this.name = 'EdgeRequestError';
    this.payload = payload;
    this.status = status;
  }
}

export const STUDIO_CONNECTION_LOST_MESSAGE =
  'Studio connection lost. Relaunch uv run voices ui and keep the process running.';

async function parseResponse<T>(response: Response): Promise<T> {
  if (response.ok) {
    return (await response.json()) as T;
  }

  const fallback = {
    error_code: 'UnknownError',
    detail: response.statusText || 'Request failed.',
  } satisfies EdgeErrorPayload;

  let payload = fallback;
  try {
    payload = (await response.json()) as EdgeErrorPayload;
  } catch {
    payload = fallback;
  }
  throw new EdgeRequestError(response.status, payload);
}

async function send(input: string, init?: RequestInit): Promise<Response> {
  try {
    return await fetch(input, init);
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new Error('Request cancelled.');
    }
    throw new Error(STUDIO_CONNECTION_LOST_MESSAGE);
  }
}

export async function requestJson<T>(input: string, init?: RequestInit): Promise<T> {
  const response = await send(input, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...(init?.headers ?? {}),
    },
  });
  return parseResponse<T>(response);
}

export async function requestForm<T>(input: string, formData: FormData, init?: RequestInit): Promise<T> {
  return parseResponse<T>(await send(input, { ...init, method: 'POST', body: formData }));
}

export function fetchUiConfig(): Promise<UiConfig> {
  return requestJson<UiConfig>('/api/ui-config');
}

export function fetchVoices(): Promise<VoiceSummary[]> {
  return requestJson<VoiceSummary[]>('/api/voices');
}

export function fetchVoiceDetail(voiceId: string): Promise<VoiceDetail> {
  return requestJson<VoiceDetail>(`/api/voices/${voiceId}`);
}

/** Save a preview's take, the exact WAV that was auditioned, to the outputs; a repeat returns the same pair. */
export function exportPreviewTake(clip: PreviewClip): Promise<RenderArtifact> {
  return requestJson<RenderArtifact>(`/api/jobs/${encodeURIComponent(clip.job_id)}/stages/${clip.stage}/export`, {
    method: 'POST',
  });
}

/** Parse a prompt pack into the voices it would design; nothing is designed or saved. */
export function parsePromptPack(input: {
  file: File;
  language: string;
  text: string;
  overwrite: boolean;
}): Promise<PromptPackRow[]> {
  const formData = new FormData();
  formData.append('file', input.file);
  formData.append('language', input.language);
  formData.append('text', input.text);
  formData.append('overwrite', String(input.overwrite));
  return requestForm<PromptPackRow[]>('/api/design/pack', formData);
}

/** Save a finished review's take as a voice; the take saves once. */
export function saveClone(input: {
  reviewJobId: string;
  voiceId: string;
  name: string;
  transcript: string;
  overwrite: boolean;
  signal?: AbortSignal;
}): Promise<VoiceDetail> {
  return requestJson<VoiceDetail>('/api/clone/save', {
    method: 'POST',
    signal: input.signal,
    body: JSON.stringify({
      review_job_id: input.reviewJobId,
      voice_id: input.voiceId,
      name: input.name,
      transcript: input.transcript,
      overwrite: input.overwrite,
    }),
  });
}

export async function deleteVoice(voiceId: string): Promise<void> {
  const response = await send(`/api/voices/${voiceId}`, { method: 'DELETE' });
  if (!response.ok) {
    await parseResponse(response);
  }
}
