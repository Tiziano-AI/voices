import { useEffect, useRef, useState } from 'react';

import { designVoice } from '../../lib/api';
import { BatchDesignPanel } from './BatchDesignPanel';
import { type CreationPaneProps, cancelOperationToken } from './shared';

interface DesignPaneProps extends CreationPaneProps {
  onBatchCreated: (preferredVoiceId: string | null) => Promise<void>;
}

export function DesignPane({ config, onBatchCreated, onCreated, onError }: DesignPaneProps) {
  const [designName, setDesignName] = useState('');
  const [designVoiceId, setDesignVoiceId] = useState('');
  const [designInstruct, setDesignInstruct] = useState('');
  const [designText, setDesignText] = useState('');
  const [designLanguage, setDesignLanguage] = useState(config.default_language);
  const [designOverwrite, setDesignOverwrite] = useState(false);
  const [designBusy, setDesignBusy] = useState(false);
  const designRequestIdRef = useRef(0);
  const designAbortRef = useRef<AbortController | null>(null);
  const designOperationTokenRef = useRef<string | null>(null);

  useEffect(() => {
    setDesignLanguage(config.default_language);
  }, [config.default_language]);

  useEffect(
    () => () => {
      designRequestIdRef.current += 1;
      designAbortRef.current?.abort();
      if (designOperationTokenRef.current) {
        cancelOperationToken(designOperationTokenRef.current, onError);
        designOperationTokenRef.current = null;
      }
    },
    [onError],
  );

  const handleDesignSubmit = async () => {
    designRequestIdRef.current += 1;
    const requestId = designRequestIdRef.current;
    designAbortRef.current?.abort();
    if (designOperationTokenRef.current) {
      cancelOperationToken(designOperationTokenRef.current, onError);
    }
    const operationToken = globalThis.crypto.randomUUID();
    designOperationTokenRef.current = operationToken;
    const abortController = new AbortController();
    designAbortRef.current = abortController;
    setDesignBusy(true);
    onError(null);
    try {
      const detail = await designVoice({
        name: designName,
        voiceId: designVoiceId || null,
        instruct: designInstruct,
        text: designText,
        language: designLanguage,
        overwrite: designOverwrite,
        operationToken,
        signal: abortController.signal,
      });
      if (requestId !== designRequestIdRef.current) {
        return;
      }
      onCreated(detail);
    } catch (error) {
      if (abortController.signal.aborted) {
        return;
      }
      if (requestId !== designRequestIdRef.current) {
        return;
      }
      onError(error instanceof Error ? error.message : 'Unable to design the voice.');
    } finally {
      if (requestId === designRequestIdRef.current) {
        setDesignBusy(false);
      }
      if (designAbortRef.current === abortController) {
        designAbortRef.current = null;
      }
      if (designOperationTokenRef.current === operationToken) {
        designOperationTokenRef.current = null;
      }
    }
  };

  return (
    <section className="creation-body">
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

      <BatchDesignPanel config={config} onBatchCreated={onBatchCreated} onError={onError} />
    </section>
  );
}
