import { useEffect, useRef, useState } from 'react';

import { fetchVoiceDetail } from '../../lib/api';
import { finishedStage, runJob, submitJob } from '../../lib/jobs';
import type { JobView } from '../../lib/types';
import { JobNotice } from '../JobNotice';
import { BatchDesignPanel } from './BatchDesignPanel';
import { type CreationPaneProps, creationFailure, typedLoss } from './shared';

interface DesignPaneProps extends CreationPaneProps {
  /** Changes when the dialog keeps a voice this form saved: the form starts afresh, the prompt-pack panel keeps its work. */
  formKey: number;
  onBatchCreated: (preferredVoiceId: string | null) => Promise<void>;
  /** Says what closing would lose from the prompt-pack panel, as `onUnsaved` does for the rest of this form. */
  onBatchUnsaved: (losing: string | null) => void;
}

export function DesignPane({ formKey, onBatchCreated, onBatchUnsaved, ...form }: DesignPaneProps) {
  return (
    <section className="creation-body">
      <DesignForm key={formKey} {...form} />
      <BatchDesignPanel
        config={form.config}
        onBatchCreated={onBatchCreated}
        onError={form.onError}
        onUnsaved={onBatchUnsaved}
      />
    </section>
  );
}

/** The single voice's fields, its Create button and its job. */
function DesignForm({ config, onCreated, onError, onUnsaved }: CreationPaneProps) {
  const [designName, setDesignName] = useState('');
  const [designVoiceId, setDesignVoiceId] = useState('');
  const [designInstruct, setDesignInstruct] = useState('');
  const [designText, setDesignText] = useState('');
  const [designLanguage, setDesignLanguage] = useState(config.default_language);
  const [designOverwrite, setDesignOverwrite] = useState(false);
  const [designBusy, setDesignBusy] = useState(false);
  const [designJob, setDesignJob] = useState<JobView | null>(null);
  // The design job this form follows; aborting it cancels the job, so closing the form saves nothing late.
  const designRunRef = useRef<AbortController | null>(null);
  // Once the voice itself is described, that is what closing loses; before that, the fields typed so far.
  const unsaved = designBusy
    ? 'the voice design that is running'
    : designInstruct.trim() !== ''
      ? 'the voice you were describing'
      : typedLoss('Design', [
          ['name', designName],
          ['reference text', designText],
          ['voice id', designVoiceId],
        ]);

  useEffect(() => {
    onUnsaved(unsaved);
  }, [onUnsaved, unsaved]);

  useEffect(() => {
    setDesignLanguage(config.default_language);
  }, [config.default_language]);

  useEffect(
    () => () => {
      designRunRef.current?.abort();
      designRunRef.current = null;
    },
    [],
  );

  const stopDesign = () => {
    designRunRef.current?.abort();
    designRunRef.current = null;
    setDesignBusy(false);
    setDesignJob(null);
  };

  const handleDesignSubmit = async () => {
    designRunRef.current?.abort();
    const controller = new AbortController();
    designRunRef.current = controller;
    const owns = () => designRunRef.current === controller;
    setDesignBusy(true);
    onError(null);
    const row = {
      voice_id: designVoiceId.trim() || null,
      name: designName.trim() || null,
      instruct: designInstruct,
      text: designText,
      language: designLanguage,
    };
    try {
      const view = await runJob(() => submitJob('design', { rows: [row], overwrite: designOverwrite }), {
        signal: controller.signal,
        onUpdate: (next) => {
          if (owns()) setDesignJob(next);
        },
      });
      const voiceId = finishedStage(view).voice_id;
      if (!voiceId) throw new Error('The voice was designed, but the Studio did not say its id.');
      const detail = await fetchVoiceDetail(voiceId);
      if (owns()) onCreated(detail);
    } catch (error) {
      if (owns()) onError(creationFailure(error, 'Unable to design the voice.', 'Overwrite existing voice'));
    } finally {
      if (owns()) stopDesign();
    }
  };

  return (
    <>
      <label>
        <span>Name</span>
        <input
          value={designName}
          onChange={(event) => setDesignName(event.target.value)}
          placeholder="What you will call it"
        />
      </label>
      <label>
        <span>Voice design</span>
        <textarea
          value={designInstruct}
          onChange={(event) => setDesignInstruct(event.target.value)}
          placeholder="Who is speaking, to whom, on what occasion. Then how they speak there. Write it in English, whatever language the voice speaks."
          rows={4}
        />
      </label>
      <label>
        <span>Reference text</span>
        <textarea
          value={designText}
          onChange={(event) => setDesignText(event.target.value)}
          placeholder="A typical line of the real text. Later lines keep how this one is said."
          rows={4}
        />
      </label>
      <div className="form-grid-two">
        <label>
          <span>Language</span>
          <select value={designLanguage} onChange={(event) => setDesignLanguage(event.target.value)}>
            {config.supported_languages.map((language) => (
              <option key={language} value={language}>
                {language}
              </option>
            ))}
          </select>
        </label>
        <label>
          <span>Voice id</span>
          <input
            value={designVoiceId}
            onChange={(event) => setDesignVoiceId(event.target.value)}
            placeholder="Auto from name"
          />
        </label>
      </div>
      <label className="checkbox-row">
        <input
          type="checkbox"
          checked={designOverwrite}
          onChange={(event) => setDesignOverwrite(event.target.checked)}
        />
        <span>Overwrite existing voice</span>
      </label>
      <div className="primary-action-row">
        <button type="button" className="primary-button" onClick={handleDesignSubmit} disabled={designBusy}>
          {designBusy ? 'Creating…' : 'Create voice'}
        </button>
      </div>
      <JobNotice job={designJob} label="the voice design" onCancel={stopDesign} />
    </>
  );
}
