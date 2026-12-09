import { cancelOperation } from '../../lib/api';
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

export function cancelOperationToken(operationToken: string, onError: (message: string | null) => void) {
  void cancelOperation(operationToken).catch((error: unknown) => {
    onError(error instanceof Error ? error.message : 'Unable to cancel the in-flight request.');
  });
}
