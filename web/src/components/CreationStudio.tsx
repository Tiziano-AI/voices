import { type ReactNode, useId, useLayoutEffect, useRef } from 'react';

import type { AudioSource, CreationMode, UiConfig, VoiceDetail } from '../lib/types';
import { ClonePane } from './creation/ClonePane';
import { DesignPane } from './creation/DesignPane';
import { RecordPane } from './creation/RecordPane';

interface CreationStudioProps {
  open: boolean;
  mode: CreationMode;
  config: UiConfig;
  errorMessage: string | null;
  /** The page's cancel notice, shown here too while this dialog covers the page. */
  cancelNotice: ReactNode;
  onModeChange: (mode: CreationMode) => void;
  onClose: () => void;
  onBatchCreated: (preferredVoiceId: string | null) => Promise<void>;
  onCreated: (detail: VoiceDetail) => void;
  onError: (message: string | null) => void;
  onPlayReviewAudio: (source: AudioSource) => void;
}

function modeHeading(mode: CreationMode): string {
  if (mode === 'design') {
    return 'Design a fresh reference voice';
  }
  if (mode === 'clone') {
    return 'Clone from an existing recording';
  }
  return 'Record a voice live on this Mac';
}

function modeCopy(mode: CreationMode): string {
  if (mode === 'design') {
    return 'Say who speaks and to whom, add a typical line of the real text, and save the voice to the library.';
  }
  if (mode === 'clone') {
    return 'Upload a recording, review the transcript, then save the approved reference voice.';
  }
  return 'Capture a take, review the local transcript, and save it as a clone voice.';
}

export function CreationStudio({
  open,
  mode,
  config,
  errorMessage,
  cancelNotice,
  onModeChange,
  onClose,
  onBatchCreated,
  onCreated,
  onError,
  onPlayReviewAudio,
}: CreationStudioProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!open || !dialog) {
      return;
    }
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    dialog.showModal();
    return () => {
      if (dialog.open) {
        dialog.close();
      }
      if (opener?.isConnected) {
        opener.focus();
      }
    };
  }, [open]);

  if (!open) {
    return null;
  }

  return (
    <dialog
      ref={dialogRef}
      className="studio-modal"
      aria-labelledby={titleId}
      onCancel={(event) => {
        // Only the dialog's own cancel (Escape) closes it. A file input inside fires a bubbling `cancel`
        // when its picker is dismissed or the same file is chosen again; that must not close the form.
        if (event.target !== event.currentTarget) {
          return;
        }
        event.preventDefault();
        onClose();
      }}
    >
      <aside className="creation-rail">
        <div className="creation-rail-copy">
          <h2 id={titleId}>Build a new voice</h2>
        </div>
        <div className="creation-tabs">
          {(['design', 'clone', 'record'] as const).map((tab) => (
            <button
              key={tab}
              type="button"
              className={`creation-tab ${mode === tab ? 'is-active' : ''}`}
              onClick={() => onModeChange(tab)}
            >
              <strong>{tab === 'design' ? 'Design' : tab === 'clone' ? 'Clone file' : 'Record live'}</strong>
            </button>
          ))}
        </div>
      </aside>

      {/* Focusable so that clicking its text lets PageDown and the arrow keys scroll it. */}
      <div className="creation-main" tabIndex={-1}>
        <div className="modal-header">
          <div>
            <h3>{modeHeading(mode)}</h3>
            <p className="muted-copy">{modeCopy(mode)}</p>
          </div>
          <button type="button" className="text-button" onClick={onClose}>
            Close
          </button>
        </div>

        <p className={errorMessage ? 'edge-message' : 'edge-message sr-only'} role="alert">
          {errorMessage}
        </p>
        {cancelNotice}

        {mode === 'design' ? (
          <DesignPane
            config={config}
            onBatchCreated={onBatchCreated}
            onCreated={onCreated}
            onError={onError}
            onPlayReviewAudio={onPlayReviewAudio}
          />
        ) : null}
        {mode === 'clone' ? (
          <ClonePane config={config} onCreated={onCreated} onError={onError} onPlayReviewAudio={onPlayReviewAudio} />
        ) : null}
        {mode === 'record' ? (
          <RecordPane config={config} onCreated={onCreated} onError={onError} onPlayReviewAudio={onPlayReviewAudio} />
        ) : null}
      </div>
    </dialog>
  );
}
