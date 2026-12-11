import {
  type KeyboardEvent,
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';

import { useBackLayer } from '../lib/backLayer';
import { holdPlace, type Place, placeOf } from '../lib/holdPlace';
import { tabAfterKey } from '../lib/tabKeys';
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
  /** A voice was saved from a tab: the library shows it, and the dialog closes when `close` says so. */
  onCreated: (detail: VoiceDetail, close: boolean) => void;
  onError: (message: string | null) => void;
  onPlayReviewAudio: (source: AudioSource) => void;
}

const MODES = ['design', 'clone', 'record'] as const;
const TAB_LABELS: Record<CreationMode, string> = { design: 'Design', clone: 'Clone file', record: 'Record live' };
/** The forms that can hold unsaved work, in the order the question names what each would lose. */
const SOURCES = ['design', 'batch', 'clone', 'record'] as const;
type Source = (typeof SOURCES)[number];
type Losses = Record<Source, string | null>;
const NOTHING_LOST: Losses = { design: null, batch: null, clone: null, record: null };
/** The forms that save one voice and then start afresh; the prompt-pack panel saves its own voices and keeps its pack. */
type SavingSource = Exclude<Source, 'batch'>;
/** A voice saved while the dialog still held other work: its name, those forms, and whether its own tab was shown. */
interface Saved {
  name: string;
  still: Source[];
  here: boolean;
  tab: SavingSource;
}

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

/** Whether focus fell out of every control: to the page, the dialog, or its column, where WebKit leaves a click. */
function focusLost(dialog: HTMLDialogElement | null): boolean {
  const active = document.activeElement;
  return (
    active === null ||
    active === document.body ||
    active === dialog ||
    active === dialog?.querySelector('.creation-main')
  );
}

/** Focuses where the person was, or the dialog's chosen tab once that place has gone. */
function focusBack(dialog: HTMLDialogElement | null, target: HTMLElement | null) {
  target?.focus();
  if (target === null || document.activeElement !== target) {
    dialog?.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.focus();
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
  const savedRef = useRef<HTMLParagraphElement>(null);
  const placeRef = useRef<Place | null>(null);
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
  // How many voices each form saved while the dialog stayed open; each one starts that form afresh.
  const [fresh, setFresh] = useState<Record<SavingSource, number>>({ design: 0, clone: 0, record: 0 });
  const [saved, setSaved] = useState<Saved | null>(null);
  // The current handlers and tab, for the listeners attached once and for saves that finish later.
  const live = useRef({ onEscape: () => {}, requestClose: (): boolean => true, mode });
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
  // What the save left in the dialog, as it stands now: work finished or cleared since drops out.
  const stillHere = saved ? listed(saved.still.flatMap((source) => losses[source] ?? [])) : '';
  const savedText = saved ? `Saved "${saved.name}".${stillHere ? ` Still here: ${stillHere}.` : ''}` : '';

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
    } else if (questionWasShown.current && focusLost(dialogRef.current)) {
      // The question went by itself, taking its focused button with it; the person had not moved on.
      focusBack(dialogRef.current, lastFocus.current);
    }
    questionWasShown.current = questionShown;
  }, [questionShown]);

  // Saved from another tab: what the person is looking at stays put; that tab carries a mark.
  useLayoutEffect(() => {
    if (saved && !saved.here) {
      holdPlace(placeRef.current, savedRef.current);
    }
    placeRef.current = null;
  }, [saved]);

  // Saved from the tab in view: say so where the person can see it, and keep focus off the page.
  useEffect(() => {
    if (saved?.here) {
      savedRef.current?.scrollIntoView({ block: 'nearest' });
      if (focusLost(dialogRef.current)) {
        focusBack(dialogRef.current, null);
      }
    }
  }, [saved]);

  /** Closes at once when nothing would be lost; otherwise asks first. Answers whether it closed. */
  const requestClose = (): boolean => {
    if (lossOf(lossesRef.current) === '') {
      onClose();
      return true;
    }
    setAsking(true);
    return false;
  };
  /** The answer "keep editing", by click, key or Escape: the question goes and the person is back where they were. */
  const keepEditing = () => {
    setAsking(false);
    focusBack(dialogRef.current, lastFocus.current);
  };
  /** Escape on the question means "keep editing"; anywhere else it is a request to close. */
  const onEscape = () => {
    if (questionShown) {
      keepEditing();
    } else {
      requestClose();
    }
  };
  useEffect(() => {
    live.current = { onEscape, requestClose, mode };
  });
  useBackLayer(true, requestClose);

  /**
   * A form saved its voice. With nothing else in the dialog to lose, the dialog closes as it always did.
   * Otherwise it stays: that form starts afresh, and the dialog says what was saved and what is still here.
   */
  const created = (source: SavingSource) => (detail: VoiceDetail) => {
    const still = SOURCES.filter((other) => other !== source && lossesRef.current[other] !== null);
    if (still.length === 0) {
      onCreated(detail, true);
      return;
    }
    report[source](null); // Saved: closing no longer loses it, even before the fresh form says so.
    setFresh((counts) => ({ ...counts, [source]: counts[source] + 1 }));
    const here = source === live.current.mode;
    placeRef.current = here ? null : placeOf(document.getElementById(`${id}-panel-${live.current.mode}`));
    setSaved({ name: detail.summary.name, still, here, tab: source });
    onCreated(detail, false);
  };
  // A form's next action, or its failure, replaces the word that a voice was saved.
  const paneError = useCallback(
    (message: string | null) => {
      setSaved(null);
      onError(message);
    },
    [onError],
  );
  const changeMode = (next: CreationMode) => {
    if (next !== mode) {
      setSaved(null);
    }
    onModeChange(next);
  };

  const onTabKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const choosable = MODES.filter((tab) => !(capturing && tab !== 'record'));
    const next = tabAfterKey(event.key, mode, choosable);
    if (next === null) {
      return;
    }
    event.preventDefault();
    changeMode(next);
    tabRefs.current[next]?.focus();
  };

  const pane = (tab: CreationMode) => {
    if (tab === 'design') {
      return (
        <DesignPane
          formKey={fresh.design}
          config={config}
          onBatchCreated={onBatchCreated}
          onCreated={created('design')}
          onError={paneError}
          onPlayReviewAudio={onPlayReviewAudio}
          onUnsaved={report.design}
          onBatchUnsaved={report.batch}
        />
      );
    }
    if (tab === 'clone') {
      return (
        <ClonePane
          key={fresh.clone}
          config={config}
          onCreated={created('clone')}
          onError={paneError}
          onPlayReviewAudio={onPlayReviewAudio}
          onUnsaved={report.clone}
        />
      );
    }
    return (
      <RecordPane
        key={fresh.record}
        config={config}
        onCreated={created('record')}
        onError={paneError}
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
              onClick={() => changeMode(tab)}
            >
              <strong id={`${id}-name-${tab}`}>{TAB_LABELS[tab]}</strong>
              {saved && !saved.here && saved.tab === tab ? (
                <span className="creation-tab-saved" aria-hidden="true">
                  Saved
                </span>
              ) : null}
            </button>
          ))}
        </div>
      </aside>

      {/* Focusable so that clicking its text lets PageDown and the arrow keys scroll it. */}
      <div className={questionShown ? 'creation-main is-asking' : 'creation-main'} tabIndex={-1}>
        {questionShown ? (
          <div className="close-guard-anchor">
            {/* A click here leaves focus where it is: WebKit would move it to the column, losing the person's place. */}
            <div
              ref={questionRef}
              className="close-guard"
              role="alertdialog"
              aria-labelledby={`${id}-question`}
              aria-describedby={`${id}-loss`}
              onMouseDown={(event) => event.preventDefault()}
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
                <button ref={keepRef} type="button" className="primary-button" onClick={keepEditing}>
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

        <p ref={savedRef} className={savedText ? 'creation-saved' : 'sr-only'} role="status">
          {savedText}
        </p>
        <p className={errorMessage ? 'edge-message' : 'edge-message sr-only'} role="alert">
          {errorMessage}
        </p>
        {notices}

        {MODES.map((tab) => (
          <div
            key={tab}
            role="tabpanel"
            id={`${id}-panel-${tab}`}
            aria-labelledby={`${id}-name-${tab}`}
            hidden={mode !== tab}
          >
            {visited.includes(tab) ? pane(tab) : null}
          </div>
        ))}
      </div>
    </dialog>
  );
}
