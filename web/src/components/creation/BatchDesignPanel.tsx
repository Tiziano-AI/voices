import { useEffect, useId, useRef, useState } from 'react';

import { parsePromptPack } from '../../lib/api';
import { finishedStage, runJob, submitJob } from '../../lib/jobs';
import type { JobView, PromptPackRow, UiConfig, VoiceSaveOutcome } from '../../lib/types';
import { JobNotice } from '../JobNotice';
import { creationFailure } from './shared';

interface BatchDesignPanelProps {
  config: UiConfig;
  onBatchCreated: (preferredVoiceId: string | null) => Promise<void>;
  onError: (message: string | null) => void;
  /** Says what closing the dialog would lose from this panel right now, or null when nothing. */
  onUnsaved: (losing: string | null) => void;
}

const MISSING_REFERENCE_TEXT = 'Missing: add "text" to this row or fill Shared text.';
const NO_REFERENCE_TEXT = 'No reference text: add "text" to this row or fill Shared text.';
const SAVE_NOTES: Record<VoiceSaveOutcome, string | null> = {
  create: null,
  replace: 'Replaces the saved voice with this id.',
  refuse:
    'Already in the library: a real run fails this row. Tick "Overwrite matches" to replace it, or change its id.',
};

/** One row of a run's outcome: a dry run shows what the row would design, a real run what became of it. */
interface BatchDesignRow {
  voice_id: string;
  name: string;
  status: 'dry_run' | 'ok' | 'error';
  detail: string;
  reference_text: string | null;
  language: string | null;
  save: VoiceSaveOutcome | null;
}

interface BatchDesignResult {
  dry_run: boolean;
  rows: BatchDesignRow[];
}

function previewRow(row: PromptPackRow): BatchDesignRow {
  return { ...row, status: 'dry_run', detail: row.instruct };
}

function outcomeRow(row: PromptPackRow, status: 'ok' | 'error', detail: string): BatchDesignRow {
  return {
    voice_id: row.voice_id,
    name: status === 'ok' ? row.name : '',
    status,
    detail,
    reference_text: null,
    language: null,
    save: null,
  };
}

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
export function BatchDesignPanel({ config, onBatchCreated, onError, onUnsaved }: BatchDesignPanelProps) {
  const [open, setOpen] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [text, setText] = useState('');
  const [language, setLanguage] = useState(config.default_language);
  const [overwrite, setOverwrite] = useState(false);
  const [dryRun, setDryRun] = useState(true);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<BatchDesignResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [job, setJob] = useState<JobView | null>(null);
  // The run this panel follows; aborting it cancels its design job, so closing the dialog saves nothing late.
  const runAbortRef = useRef<AbortController | null>(null);
  const runRef = useRef<HTMLDivElement>(null);
  const packHintId = useId();
  // A pack already designed and saved has nothing left to lose.
  const saved = result !== null && !result.dry_run;
  const unsaved = busy
    ? 'the prompt pack that is running'
    : saved
      ? null
      : file
        ? 'the prompt pack you loaded'
        : text.trim()
          ? 'the shared text you typed for the prompt pack'
          : null;

  useEffect(() => {
    onUnsaved(unsaved);
  }, [onUnsaved, unsaved]);

  useEffect(() => {
    setLanguage(config.default_language);
  }, [config.default_language]);

  useEffect(
    () => () => {
      runAbortRef.current?.abort();
      runAbortRef.current = null;
    },
    [],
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

  const stopRun = () => {
    runAbortRef.current?.abort();
    runAbortRef.current = null;
    setBusy(false);
    setJob(null);
  };

  /** Design every row that has its reference text as one job; report saved rows first, then failures in pack order. */
  const designRows = async (rows: PromptPackRow[], signal: AbortSignal, owns: () => boolean) => {
    const designed = rows.filter((row) => row.reference_text);
    const view =
      designed.length === 0
        ? null
        : await runJob(
            () =>
              submitJob('design', {
                rows: designed.map((row) => ({
                  voice_id: row.voice_id,
                  name: row.name,
                  instruct: row.instruct,
                  text: row.reference_text,
                  language: row.language,
                })),
                overwrite,
              }),
            {
              signal,
              onUpdate: (next) => {
                if (owns()) setJob(next);
              },
            },
          );
    const outcomes = rows.map((row) => {
      if (!row.reference_text || !view) return outcomeRow(row, 'error', NO_REFERENCE_TEXT);
      try {
        finishedStage(view, designed.indexOf(row));
        return outcomeRow(row, 'ok', 'Created');
      } catch (failure) {
        return outcomeRow(row, 'error', creationFailure(failure, 'Not designed.', 'Overwrite matches'));
      }
    });
    return [...outcomes.filter((row) => row.status === 'ok'), ...outcomes.filter((row) => row.status === 'error')];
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
    runAbortRef.current?.abort();
    const controller = new AbortController();
    runAbortRef.current = controller;
    const owns = () => runAbortRef.current === controller;
    setBusy(true);
    onError(null);
    try {
      const rows = await parsePromptPack({ file, language, text, overwrite });
      if (!owns()) return;
      if (dryRun) {
        setResult({ dry_run: true, rows: rows.map(previewRow) });
        return;
      }
      const outcome = await designRows(rows, controller.signal, owns);
      if (!owns()) return;
      setResult({ dry_run: false, rows: outcome });
      const createdRows = outcome.filter((row) => row.status === 'ok');
      if (createdRows.length > 0) {
        await onBatchCreated(createdRows[createdRows.length - 1]?.voice_id ?? null);
      }
    } catch (caught) {
      if (owns()) setError(caught instanceof Error ? caught.message : 'Unable to run the prompt pack.');
    } finally {
      if (owns()) stopRun();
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
          <JobNotice job={job} label="the prompt-pack run" onCancel={stopRun} />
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
