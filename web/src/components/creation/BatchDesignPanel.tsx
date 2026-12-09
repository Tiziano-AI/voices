import { useEffect, useId, useRef, useState } from 'react';

import { batchDesignVoicePack } from '../../lib/api';
import type { BatchDesignResult, BatchDesignRow, UiConfig, VoiceSaveOutcome } from '../../lib/types';
import { cancelOperationToken } from './shared';

interface BatchDesignPanelProps {
  config: UiConfig;
  onBatchCreated: (preferredVoiceId: string | null) => Promise<void>;
  onError: (message: string | null) => void;
}

const MISSING_REFERENCE_TEXT = 'Missing: add "text" to this row or fill Shared text.';
const SAVE_NOTES: Record<VoiceSaveOutcome, string | null> = {
  create: null,
  replace: 'Replaces the saved voice with this id.',
  refuse:
    'Already in the library: a real run fails this row. Tick "Overwrite matches" to replace it, or change its id.',
};

function counted(count: number, singular: string, plural: string): string {
  return `${count} ${count === 1 ? singular : plural}`;
}

/** Says what a real run would do with the previewed rows: which it designs, which it replaces, which fail and why. */
function previewSummary(rows: BatchDesignRow[]): string {
  if (rows.length === 0) {
    return 'Previewed the pack; nothing was saved. It has no voices.';
  }
  const missing = rows.filter((row) => !row.reference_text).length;
  const existing = rows.filter((row) => row.reference_text && row.save === 'refuse').length;
  const replacing = rows.filter((row) => row.reference_text && row.save === 'replace').length;
  const designed = rows.length - missing - existing;
  const reasons = [
    missing > 0 ? `${missing} ${missing === 1 ? 'has' : 'have'} no reference text` : null,
    existing > 0 ? `${existing} already ${existing === 1 ? 'exists' : 'exist'}` : null,
  ]
    .filter((reason) => reason !== null)
    .join(' and ');
  const previewed = `Previewed ${counted(rows.length, 'voice', 'voices')}; nothing was saved.`;
  if (designed === 0) {
    return `${previewed} None would be designed: ${reasons}.`;
  }
  const replaced = replacing > 0 ? `, ${replacing} of them replacing a saved voice` : '';
  const outcome = `${previewed} ${designed} would be designed${replaced}.`;
  return reasons ? `${outcome} ${missing + existing} would fail without stopping the others: ${reasons}.` : outcome;
}

/** States in one line what a finished run saved and what it did not. */
function batchSummary(result: BatchDesignResult): string {
  if (result.dry_run) {
    return previewSummary(result.rows);
  }
  const total = result.rows.length;
  if (total === 0) {
    return 'Designed nothing: the pack has no voices.';
  }
  const saved = result.rows.filter((row) => row.status === 'ok').length;
  const failed = total - saved;
  if (saved === 0) {
    return `Designed nothing: ${counted(failed, 'voice', 'voices')} failed and nothing was saved.`;
  }
  const savedLine = `Designed and saved ${counted(saved, 'voice', 'voices')} to the library.`;
  return failed === 0 ? savedLine : `${savedLine} ${failed} failed and ${failed === 1 ? 'was' : 'were'} not saved.`;
}

function BatchResultRow({ row }: { row: BatchDesignRow }) {
  const saveNote = row.status === 'dry_run' && row.save ? SAVE_NOTES[row.save] : null;
  return (
    <article className={`batch-row batch-${row.status}`}>
      <div className="batch-row-title">
        <strong>{row.voice_id}</strong>
        {row.name ? <span>{row.name}</span> : null}
      </div>
      {saveNote ? <p className="batch-row-save">{saveNote}</p> : null}
      {row.status === 'dry_run' ? (
        <dl>
          <div className="batch-row-language">
            <dt>Language</dt>
            <dd>{row.language}</dd>
          </div>
          <div>
            <dt>Voice design</dt>
            <dd>{row.detail}</dd>
          </div>
          <div>
            <dt>Reference text</dt>
            {row.reference_text ? (
              <dd>{row.reference_text}</dd>
            ) : (
              <dd className="is-missing">{MISSING_REFERENCE_TEXT}</dd>
            )}
          </div>
        </dl>
      ) : (
        <p>{row.detail}</p>
      )}
    </article>
  );
}

/** Names what the button does now: a dry run only previews, a real run designs and saves. */
function runLabel(dryRun: boolean, busy: boolean): string {
  if (dryRun) {
    return busy ? 'Previewing…' : 'Preview prompt pack';
  }
  return busy ? 'Designing…' : 'Design and save voices';
}

/**
 * Runs a prompt pack and shows its outcome beside the controls that started it.
 * Changing what the pack would design clears the previous outcome, so no preview outlives its inputs.
 */
export function BatchDesignPanel({ config, onBatchCreated, onError }: BatchDesignPanelProps) {
  const [open, setOpen] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [text, setText] = useState('');
  const [language, setLanguage] = useState(config.default_language);
  const [overwrite, setOverwrite] = useState(false);
  const [dryRun, setDryRun] = useState(true);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<BatchDesignResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const requestIdRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const operationTokenRef = useRef<string | null>(null);
  const runRef = useRef<HTMLDivElement>(null);
  const packHintId = useId();

  useEffect(() => {
    setLanguage(config.default_language);
  }, [config.default_language]);

  useEffect(
    () => () => {
      requestIdRef.current += 1;
      abortRef.current?.abort();
      if (operationTokenRef.current) {
        cancelOperationToken(operationTokenRef.current, onError);
        operationTokenRef.current = null;
      }
    },
    [onError],
  );

  useEffect(() => {
    if (result || error) {
      runRef.current?.scrollIntoView({ block: 'nearest' });
    }
  }, [result, error]);

  const clearOutcome = () => {
    setResult(null);
    setError(null);
  };

  const handleRun = async () => {
    if (busy) {
      return;
    }
    clearOutcome();
    if (!file) {
      setError('Choose a prompt pack first.');
      return;
    }
    requestIdRef.current += 1;
    const requestId = requestIdRef.current;
    abortRef.current?.abort();
    if (operationTokenRef.current) {
      cancelOperationToken(operationTokenRef.current, onError);
    }
    const operationToken = globalThis.crypto.randomUUID();
    operationTokenRef.current = operationToken;
    const abortController = new AbortController();
    abortRef.current = abortController;
    setBusy(true);
    onError(null);
    try {
      const next = await batchDesignVoicePack({
        file,
        language,
        text,
        overwrite,
        dryRun,
        operationToken,
        signal: abortController.signal,
      });
      if (requestId !== requestIdRef.current) {
        return;
      }
      setResult(next);
      if (!next.dry_run) {
        const createdRows = next.rows.filter((row) => row.status === 'ok');
        if (createdRows.length > 0) {
          await onBatchCreated(createdRows[createdRows.length - 1]?.voice_id ?? null);
        }
      }
    } catch (caught) {
      if (abortController.signal.aborted || requestId !== requestIdRef.current) {
        return;
      }
      setError(caught instanceof Error ? caught.message : 'Unable to run the prompt pack.');
    } finally {
      if (requestId === requestIdRef.current) {
        setBusy(false);
      }
      if (abortRef.current === abortController) {
        abortRef.current = null;
      }
      if (operationTokenRef.current === operationToken) {
        operationTokenRef.current = null;
      }
    }
  };

  const summary = result ? batchSummary(result) : null;

  return (
    <details className="power-panel" open={open} onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>Prompt-pack batch design</summary>
      <div className="power-panel-body">
        <div className="batch-pack-field">
          <label>
            <span>Prompt pack</span>
            <input
              type="file"
              accept=".jsonl,.txt"
              aria-describedby={packHintId}
              disabled={busy}
              onChange={(event) => {
                setFile(event.target.files?.[0] ?? null);
                clearOutcome();
              }}
            />
          </label>
          <p id={packHintId} className="field-hint">
            A .jsonl file with one voice per line (<code>id</code>, <code>instruct</code>, <code>text</code>, which
            Shared text can supply; optional <code>name</code>, <code>language</code>), or a .txt file with one
            description per line plus Shared text.
          </p>
        </div>
        <div className="form-grid-two">
          <label>
            <span>Language for rows without their own</span>
            <select
              value={language}
              disabled={busy}
              onChange={(event) => {
                setLanguage(event.target.value);
                clearOutcome();
              }}
            >
              {config.supported_languages.map((option) => (
                <option key={option} value={option}>
                  {option}
                </option>
              ))}
            </select>
          </label>
          <label>
            <span>Shared text</span>
            <input
              value={text}
              disabled={busy}
              onChange={(event) => {
                setText(event.target.value);
                clearOutcome();
              }}
              placeholder="For rows without their own text"
            />
          </label>
        </div>
        <div className="form-grid-two compact-grid">
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={dryRun}
              disabled={busy}
              onChange={(event) => {
                setDryRun(event.target.checked);
                clearOutcome();
              }}
            />
            <span>Dry run</span>
          </label>
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={overwrite}
              disabled={busy}
              onChange={(event) => {
                setOverwrite(event.target.checked);
                clearOutcome();
              }}
            />
            <span>Overwrite matches</span>
          </label>
        </div>
        <div className="batch-run" ref={runRef}>
          <button type="button" className="ghost-button" aria-disabled={busy} onClick={handleRun}>
            {runLabel(dryRun, busy)}
          </button>
          <div role="status" className={summary || error ? 'batch-outcome' : 'sr-only'}>
            {summary ? <p>{summary}</p> : null}
            {error ? <p className="edge-message">{error}</p> : null}
          </div>
          {result && result.rows.length > 0 ? (
            <div className="batch-result-list">
              {result.rows.map((row) => (
                <BatchResultRow key={`${row.voice_id}-${row.status}`} row={row} />
              ))}
            </div>
          ) : null}
        </div>
      </div>
    </details>
  );
}
