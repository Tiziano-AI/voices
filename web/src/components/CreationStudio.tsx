import {
  type KeyboardEvent,
  type ReactNode,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';

import { useBackLayer } from '../lib/backLayer';
import type { AudioSource, CreationMode, UiConfig, VoiceDetail } from '../lib/types';
import { ClonePane } from './creation/ClonePane';
import { DesignPane } from './creation/DesignPane';
import { RecordPane } from './creation/RecordPane';
import { listed } from './creation/shared';

interface CreationStudioProps {
  open: boolean;
  mode: CreationMode;
  config: UiConfig;
  errorMessage: string | null;
  /** The page's connection, sign-in, queue and cancel notices, shown here while this dialog covers the page. */
  notices: ReactNode;
  onModeChange: (mode: CreationMode) => void;
  onClose: () => void;
  onBatchCreated: (preferredVoiceId: string | null) => Promise<void>;
  onCreated: (detail: VoiceDetail) => void;
  onError: (message: string | null) => void;
  onPlayReviewAudio: (source: AudioSource) => void;
}

const MODES = ['design', 'clone', 'record'] as const;
const TAB_LABELS: Record<CreationMode, string> = { design: 'Design', clone: 'Clone file', record: 'Record live' };
/** The forms that can hold unsaved work, in the order the question names what each would lose. */
const SOURCES = ['design', 'batch', 'clone', 'record'] as const;
type Losses = Record<(typeof SOURCES)[number], string | null>;
const NOTHING_LOST: Losses = { design: null, batch: null, clone: null, record: null };

function modeHeading(mode: CreationMode): string {
  if (mode === 'design') {
    return 'Design a fresh reference voice';
  }
  if (mode === 'clone') {
    return 'Clone from an existing recording';
  }
  return 'Record a voice live';
}

function modeCopy(mode: CreationMode): string {
  if (mode === 'design') {
    return 'Say who speaks and to whom, add a typical line of the real text, and save the voice to the library.';
  }
  if (mode === 'clone') {
    return 'Upload a recording, review the transcript, then save the approved reference voice.';
  }
  return 'Capture a take, review the transcript, and save it as a clone voice.';
}

/** Everything closing would lose, in words; empty when nothing would be. */
function lossOf(losses: Losses): string {
  return listed(SOURCES.map((source) => losses[source]).filter((text): text is string => text !== null));
}

/** The tab an arrow, Home or End key moves to among those that can be chosen, or null for any other key. */
function tabAfterKey(key: string, current: CreationMode, choosable: CreationMode[]): CreationMode | null {
  const at = choosable.indexOf(current);
  switch (key) {
    case 'ArrowRight':
    case 'ArrowDown':
      return choosable[(at + 1) % choosable.length] ?? null;
    case 'ArrowLeft':
    case 'ArrowUp':
      return choosable[(at - 1 + choosable.length) % choosable.length] ?? null;
    case 'Home':
      return choosable[0] ?? null;
    case 'End':
      return choosable.at(-1) ?? null;
    default:
      return null;
  }
}

/** The dialog exists only while open, so every opening starts from empty forms. */
export function CreationStudio({ open, ...dialog }: CreationStudioProps) {
  return open ? <CreationDialog {...dialog} /> : null;
}

function CreationDialog({
  mode,
  config,
  errorMessage,
  notices,
  onModeChange,
  onClose,
  onBatchCreated,
  onCreated,
  onError,
  onPlayReviewAudio,
}: Omit<CreationStudioProps, 'open'>) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const questionRef = useRef<HTMLDivElement>(null);
  const keepRef = useRef<HTMLButtonElement>(null);
  const tabRefs = useRef<Partial<Record<CreationMode, HTMLButtonElement | null>>>({});
  // Where the person was last, outside the question; focus goes back there when the question goes.
  const lastFocus = useRef<HTMLElement | null>(null);
  const id = useId();
  // A form is built the first time its tab is opened and then kept, so a glance at another tab loses nothing.
  const [visited, setVisited] = useState<CreationMode[]>([mode]);
  const [capturing, setCapturing] = useState(false);
  // What closing would lose from each form: read at once by a close request, and shown by the question.
  const lossesRef = useRef<Losses>(NOTHING_LOST);
  const [losses, setLosses] = useState<Losses>(NOTHING_LOST);
  // Whether the dialog asks before closing. The question says what would be lost, as that changes.
  const [asking, setAsking] = useState(false);
  // The current handlers, for the listeners that are attached once when the dialog opens.
  const live = useRef({ onEscape: () => {}, requestClose: (): boolean => true });
  const report = useMemo(() => {
    const reporter = (source: keyof Losses) => (losing: string | null) => {
      if (lossesRef.current[source] !== losing) {
        lossesRef.current = { ...lossesRef.current, [source]: losing };
        setLosses(lossesRef.current);
      }
    };
    return {
      design: reporter('design'),
      batch: reporter('batch'),
      clone: reporter('clone'),
      record: reporter('record'),
    };
  }, []);

  if (!visited.includes(mode)) {
    setVisited([...visited, mode]);
  }
  const loss = lossOf(losses);
  // Once nothing would be lost (a run finished, a field was cleared), there is nothing left to ask.
  if (asking && loss === '') {
    setAsking(false);
  }
  const questionShown = asking && loss !== '';

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    // Escape is answered here, on the key itself, and never reaches the browser's own close request:
    // a browser lets a page refuse that request only once per gesture, so a repeated Escape would
    // close the dialog under the question and leave the page behind it dead.
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === 'Escape' && !event.defaultPrevented && !event.isComposing) {
        event.preventDefault();
        live.current.onEscape();
      }
    };
    const onFocusIn = (event: FocusEvent) => {
      if (event.target instanceof HTMLElement && !questionRef.current?.contains(event.target)) {
        lastFocus.current = event.target;
      }
    };
    // Any close the browser carried out by itself (a close request it would not let the page refuse,
    // such as a repeated Android Back) is settled here: close for real when nothing is lost,
    // otherwise open again with everything in place and ask.
    const onNativeClose = () => {
      if (dialog.open || live.current.requestClose()) {
        return;
      }
      const before = lastFocus.current;
      dialog.showModal();
      lastFocus.current = before; // Opening focused the first control, not where the person was.
      keepRef.current?.focus();
    };
    document.addEventListener('keydown', onKeyDown);
    dialog.addEventListener('focusin', onFocusIn);
    dialog.addEventListener('close', onNativeClose);
    dialog.showModal();
    dialog.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.focus();
    return () => {
      document.removeEventListener('keydown', onKeyDown);
      dialog.removeEventListener('focusin', onFocusIn);
      dialog.removeEventListener('close', onNativeClose);
      if (dialog.open) {
        dialog.close();
      }
      if (opener?.isConnected) {
        opener.focus();
      }
    };
  }, []);

  const questionWasShown = useRef(false);
  useEffect(() => {
    if (questionShown) {
      keepRef.current?.focus();
    } else if (questionWasShown.current) {
      // The question went, taking its focused button with it, unless the person had moved on already.
      const active = document.activeElement;
      if (active === null || active === document.body || active === dialogRef.current) {
        const target = lastFocus.current;
        target?.focus();
        if (document.activeElement !== target) {
          dialogRef.current?.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.focus();
        }
      }
    }
    questionWasShown.current = questionShown;
  }, [questionShown]);

  /** Closes at once when nothing would be lost; otherwise asks first. Answers whether it closed. */
  const requestClose = (): boolean => {
    if (lossOf(lossesRef.current) === '') {
      onClose();
      return true;
    }
    setAsking(true);
    return false;
  };
  /** Escape on the question means "keep editing"; anywhere else it is a request to close. */
  const onEscape = () => {
    if (questionShown) {
      setAsking(false);
    } else {
      requestClose();
    }
  };
  useEffect(() => {
    live.current = { onEscape, requestClose };
  });
  useBackLayer(true, requestClose);

  const onTabKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const choosable = MODES.filter((tab) => !(capturing && tab !== 'record'));
    const next = tabAfterKey(event.key, mode, choosable);
    if (next === null) {
      return;
    }
    event.preventDefault();
    onModeChange(next);
    tabRefs.current[next]?.focus();
  };

  const pane = (tab: CreationMode) => {
    if (tab === 'design') {
      return (
        <DesignPane
          config={config}
          onBatchCreated={onBatchCreated}
          onCreated={onCreated}
          onError={onError}
          onPlayReviewAudio={onPlayReviewAudio}
          onUnsaved={report.design}
          onBatchUnsaved={report.batch}
        />
      );
    }
    if (tab === 'clone') {
      return (
        <ClonePane
          config={config}
          onCreated={onCreated}
          onError={onError}
          onPlayReviewAudio={onPlayReviewAudio}
          onUnsaved={report.clone}
        />
      );
    }
    return (
      <RecordPane
        config={config}
        onCreated={onCreated}
        onError={onError}
        onPlayReviewAudio={onPlayReviewAudio}
        onUnsaved={report.record}
        onCapturing={setCapturing}
      />
    );
  };

  // One Close, shown beside the form's heading on a wide screen and beside the dialog's title on a
  // narrow one, where the form scrolls under a rail that stays put. CSS hides the other copy.
  const close = (
    <button type="button" className="text-button creation-close" onClick={requestClose}>
      Close
    </button>
  );

  return (
    <dialog
      ref={dialogRef}
      className="studio-modal"
      aria-labelledby={`${id}-title`}
      onCancel={(event) => {
        // Only the dialog's own cancel counts. A file input inside fires a bubbling `cancel` when its
        // picker is dismissed or the same file is chosen again; that must not close the form.
        if (event.target !== event.currentTarget) {
          return;
        }
        // Escape never gets here (see the keydown listener); this is another close request, such as
        // Android's Back. One the browser will not let the page refuse closes the dialog, and the
        // `close` listener settles it.
        if (event.cancelable) {
          event.preventDefault();
          onEscape();
        }
      }}
    >
      <aside className="creation-rail">
        <div className="creation-rail-copy">
          <h2 id={`${id}-title`}>Build a new voice</h2>
          {close}
        </div>
        {/* While the microphone is in use, only its own tab can be chosen. */}
        <div className="creation-tabs" role="tablist" aria-label="Ways to build a voice" onKeyDown={onTabKeyDown}>
          {MODES.map((tab) => (
            <button
              key={tab}
              ref={(element) => {
                tabRefs.current[tab] = element;
              }}
              type="button"
              role="tab"
              id={`${id}-tab-${tab}`}
              aria-selected={mode === tab}
              aria-controls={`${id}-panel-${tab}`}
              tabIndex={mode === tab ? 0 : -1}
              className="creation-tab"
              disabled={capturing && tab !== 'record'}
              onClick={() => onModeChange(tab)}
            >
              <strong>{TAB_LABELS[tab]}</strong>
            </button>
          ))}
        </div>
      </aside>

      {/* Focusable so that clicking its text lets PageDown and the arrow keys scroll it. */}
      <div className={questionShown ? 'creation-main is-asking' : 'creation-main'} tabIndex={-1}>
        {questionShown ? (
          <div className="close-guard-anchor">
            <div
              ref={questionRef}
              className="close-guard"
              role="alertdialog"
              aria-labelledby={`${id}-question`}
              aria-describedby={`${id}-loss`}
            >
              <div className="close-guard-copy">
                <h3 id={`${id}-question`} className="close-guard-title">
                  Close without saving?
                </h3>
                <p id={`${id}-loss`} className="close-guard-text">
                  Closing now loses {loss}.
                </p>
              </div>
              <div className="close-guard-actions">
                <button ref={keepRef} type="button" className="primary-button" onClick={() => setAsking(false)}>
                  Keep editing
                </button>
                <button type="button" className="danger-button" onClick={onClose}>
                  Close anyway
                </button>
              </div>
            </div>
          </div>
        ) : null}

        <div className="modal-header">
          <div>
            <h3>{modeHeading(mode)}</h3>
            <p className="muted-copy">{modeCopy(mode)}</p>
          </div>
          {close}
        </div>

        <p className={errorMessage ? 'edge-message' : 'edge-message sr-only'} role="alert">
          {errorMessage}
        </p>
        {notices}

        {MODES.map((tab) => (
          <div
            key={tab}
            role="tabpanel"
            id={`${id}-panel-${tab}`}
            aria-labelledby={`${id}-tab-${tab}`}
            hidden={mode !== tab}
          >
            {visited.includes(tab) ? pane(tab) : null}
          </div>
        ))}
      </div>
    </dialog>
  );
}
