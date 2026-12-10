import { JobStageError } from '../../lib/jobs';
import type { AudioSource, UiConfig, VoiceDetail } from '../../lib/types';

export interface CreationPaneProps {
  config: UiConfig;
  onCreated: (detail: VoiceDetail) => void;
  onError: (message: string | null) => void;
  onPlayReviewAudio: (source: AudioSource) => void;
}

export function displayNameFromVoiceId(voiceId: string): string {
  return voiceId
    .replaceAll('-', ' ')
    .replaceAll('_', ' ')
    .replace(/\b\w/g, (match) => match.toUpperCase());
}

/** A job's failure in words, with this form's own way out when the voice id is taken: its overwrite checkbox. */
export function creationFailure(error: unknown, fallback: string, overwriteCheckbox: string): string {
  if (error instanceof JobStageError && error.code === 'voice_already_exists') {
    return `${error.message} Tick "${overwriteCheckbox}" to replace it.`;
  }
  return error instanceof Error ? error.message : fallback;
}
