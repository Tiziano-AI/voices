import type {
  EdgeErrorPayload,
  Home,
  PreviewClip,
  PromptPackRow,
  RenderArtifact,
  ServiceView,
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

/**
 * How a person brings each home's Studio back once it stops answering, with the installed product: the Mac's runs in
 * a Terminal, the DGX Spark's is a service that systemd restarts.
 */
const RESTART_ADVICE: Record<Home, string> = {
  mac: 'Run "voices ui" in Terminal again and leave it running.',
  spark: 'If it does not come back by itself, run "voices service start" on the DGX Spark.',
};

let studioHome: Home | null = null;

/** The home whose Studio this page talks to, once the page has read its config; null before. */
export function knownStudioHome(): Home | null {
  return studioHome;
}

/** What the page says once the Studio stops answering: the advice for its home, once the page knows that home. */
export function studioConnectionLostMessage(home: Home | null = studioHome): string {
  const advice = home === null ? null : RESTART_ADVICE[home];
  return advice ? `Studio connection lost. ${advice}` : 'Studio connection lost.';
}

/**
 * What a proxy in front of the Studio answers while the Studio does not answer it, such as the DGX Spark's public
 * hostname while its service restarts: bad gateway, unavailable, gateway timeout. The Studio itself answers 503 only
 * with its error envelope, and never 502 or 504.
 */
const GATEWAY_STATUSES = new Set([502, 503, 504]);

function studioEnvelope(body: unknown): body is EdgeErrorPayload {
  if (typeof body !== 'object' || body === null) return false;
  const { error_code: code, detail } = body as Record<string, unknown>;
  return typeof code === 'string' && typeof detail === 'string';
}

async function parseResponse<T>(response: Response): Promise<T> {
  if (response.ok) {
    return (await response.json()) as T;
  }

  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    body = null; // Not JSON: a proxy's own page, or no body at all.
  }
  // A proxy saying the Studio is out of reach is a lost connection, not the Studio's refusal: the page keeps
  // following and retries, as when the Studio cannot be reached at all.
  if (GATEWAY_STATUSES.has(response.status) && !studioEnvelope(body)) {
    throw new Error(studioConnectionLostMessage());
  }
  const fallback = {
    error_code: 'UnknownError',
    detail: response.statusText || 'Request failed.',
  } satisfies EdgeErrorPayload;
  throw new EdgeRequestError(
    response.status,
    typeof body === 'object' && body !== null ? (body as EdgeErrorPayload) : fallback,
  );
}

async function send(input: string, init?: RequestInit): Promise<Response> {
  try {
    return await fetch(input, init);
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new Error('Request cancelled.');
    }
    throw new Error(studioConnectionLostMessage());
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

export async function fetchUiConfig(): Promise<UiConfig> {
  const config = await requestJson<UiConfig>('/api/ui-config');
  studioHome = config.home;
  return config;
}

export function fetchService(): Promise<ServiceView> {
  return requestJson<ServiceView>('/api/service');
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
