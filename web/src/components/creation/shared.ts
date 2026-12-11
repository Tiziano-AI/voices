import { JobStageError } from '../../lib/jobs';
import type { AudioSource, UiConfig, VoiceDetail } from '../../lib/types';

export interface CreationPaneProps {
  config: UiConfig;
  onCreated: (detail: VoiceDetail) => void;
  onError: (message: string | null) => void;
  onPlayReviewAudio: (source: AudioSource) => void;
  /** Says in words what closing the dialog would lose from this form right now, or null when nothing. */
  onUnsaved: (losing: string | null) => void;
}

/** Joins parts as a sentence would: "a", "a and b", "a, b and c". */
export function listed(parts: string[]): string {
  return parts.length < 2 ? parts.join('') : `${parts.slice(0, -1).join(', ')} and ${parts.at(-1)}`;
}

/** What closing would lose from fields typed into on a tab, named by their labels: "the name and transcript you typed in Clone file". */
export function typedLoss(tab: string, fields: Array<[label: string, value: string]>): string | null {
  const typed = fields.filter(([, value]) => value.trim() !== '').map(([label]) => label);
  return typed.length === 0 ? null : `the ${listed(typed)} you typed in ${tab}`;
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
