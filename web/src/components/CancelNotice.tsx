interface CancelNoticeProps {
  /** What this page's cancels still owe the person, in the words `jobCancelNotice` chose. */
  text: string;
  /** Whether a refused cancel is among them, which the person dismisses once read. */
  refused: boolean;
  onDismiss: () => void;
}

/** Say which cancels the Studio has not recorded yet: held while it cannot save them, not yet sent, or refused. */
export function CancelNotice({ text, refused, onDismiss }: CancelNoticeProps) {
  return (
    <div className="studio-banner cancel-banner" role="status">
      <p className="cancel-banner-text">{text}</p>
      {refused ? (
        <button type="button" className="micro-button" onClick={onDismiss}>
          Dismiss
        </button>
      ) : null}
    </div>
  );
}
