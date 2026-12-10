import { expect, type Page, test } from '@playwright/test';

import type { PreviewClip, VoiceSummary } from '../src/lib/types';
import { fulfillPreview, jobOutcome, type PreviewJobRequest, previewOutcome, submittedRequest } from './jobs';
import { installStudioBrowserMocks, playedAudioUrls } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
if (!baseUrl) throw new Error('PLAYWRIGHT_BASE_URL is required.');

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

async function prepareCompare(page: Page): Promise<void> {
  await page.goto(baseUrl);
  await page.getByLabel('Line').fill('Keep the performances that I compared.');
  await page.getByRole('button', { name: 'Add Test Voice (noir_narrator) to compare' }).click();
  await page.getByRole('button', { name: 'Add Test Voice (radio_spark) to compare' }).click();
}

test('compare pins each observed effective language even without a shared language override', async ({ page }) => {
  const voices = (await (await page.request.get(`${baseUrl}/api/voices`)).json()) as VoiceSummary[];
  const observed = voices.map((voice) => ({
    ...voice,
    language: voice.id === 'radio_spark' ? 'Italian' : 'English',
  }));
  await page.route('**/api/voices', (route) => route.fulfill({ json: observed }));
  // This boundary test observes the submitted preconditions without running synthesis.
  await page.route('**/api/jobs/preview', (route) => fulfillPreview(route));
  await prepareCompare(page);
  const requested = page.waitForRequest('**/api/jobs/preview');
  await page.getByRole('button', { name: /Compare 2/ }).click();
  const payload = submittedRequest<PreviewJobRequest>(await requested);
  expect(payload.voice_ids).toEqual(['noir_narrator', 'radio_spark']);
  expect(payload.language).toBeNull();
  expect(payload.expected_languages).toEqual({ noir_narrator: 'English', radio_spark: 'Italian' });
});

function exportPath(clip: PreviewClip): string {
  return `/api/jobs/${clip.job_id}/stages/${clip.stage}/export`;
}

test('saving a preview exports its take and downloads its exact WAV', async ({ page }) => {
  const renders: string[] = [];
  page.on('request', (request) => {
    if (new URL(request.url()).pathname === '/api/jobs/render') renders.push(request.url());
  });
  await page.goto(baseUrl);
  await page.getByLabel('Line').fill('This is the performance to keep.');
  const generated = page.waitForResponse('**/api/jobs/preview');
  await page.getByRole('button', { name: 'Play preview' }).click();
  const clip = await previewOutcome(page.request, baseUrl, await generated);
  const auditioned = await (await page.request.get(`${baseUrl}${clip.audio_url}`)).body();
  const exported = page.waitForResponse(`**${exportPath(clip)}`);
  await page.getByRole('button', { name: 'Save preview' }).click();
  expect((await exported).status()).toBe(200);
  const download = page.getByRole('link', { name: 'Download WAV' });
  await expect(download).toBeVisible();
  const href = await download.getAttribute('href');
  expect(await (await page.request.get(`${baseUrl}${href}`)).body()).toEqual(auditioned);
  expect(renders).toEqual([]);
});

test('a direct render completed after edits remains an explicitly original artifact', async ({ page }) => {
  let release = () => {};
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route('**/api/jobs/render', async (route) => {
    await gate;
    await route.continue();
  });
  await page.goto(baseUrl);
  await page.getByLabel('Line').fill('The original directly rendered line.');
  const requested = page.waitForRequest('**/api/jobs/render');
  await page.getByRole('button', { name: 'Render export' }).click();
  const originalVoice = submittedRequest<{ voice_id: string }>(await requested).voice_id;
  await page.getByLabel('Line').fill('Edited before the original export completed.');
  const nextVoice = originalVoice === 'matteo' ? 'radio_spark' : 'matteo';
  await page.getByRole('button', { name: `Select Test Voice (${nextVoice})`, exact: true }).click();
  release();
  const output = page.locator('.output-panel').first();
  await expect(output.getByRole('link', { name: 'Download WAV' })).toBeVisible();
  await expect(output.getByText('Original clip', { exact: true })).toBeVisible();
  await expect(output.getByText('The original directly rendered line.')).toBeVisible();
  await expect(output.getByText('Original clip · Voice is not in the current selection.')).toBeVisible();
  await expect(output.getByText('Current clip', { exact: true })).toHaveCount(0);
});

test('a preview export completed after edits retains its original performance and links', async ({ page }) => {
  let release = () => {};
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route('**/api/jobs/*/stages/*/export', async (route) => {
    await gate;
    await route.continue();
  });
  await page.goto(baseUrl);
  await page.getByLabel('Line').fill('The original preview line.');
  await page.getByRole('button', { name: 'Play preview' }).click();
  await expect(page.getByRole('button', { name: 'Save preview' })).toBeEnabled();
  const requested = page.waitForRequest('**/api/jobs/*/stages/*/export');
  await page.getByRole('button', { name: 'Save preview' }).click();
  await requested;
  await page.getByLabel('Line').fill('Edited during the preview export.');
  release();
  const output = page.locator('.output-panel').first();
  await expect(output.getByRole('link', { name: 'Download WAV' })).toBeVisible();
  await expect(output.getByText('The original preview line.')).toBeVisible();
  await expect(output.getByText('Original clip · Audition text changed.')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Save original clip', exact: true })).toBeEnabled();
});

test('saving a board winner promotes that occurrence, never a render', async ({ page }) => {
  const exported: string[] = [];
  const renders: string[] = [];
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname;
    if (path === '/api/jobs/render') renders.push(path);
    if (path.endsWith('/export')) exported.push(path);
  });
  await page.goto(baseUrl);
  await page.getByLabel('Audition text').fill('Keep this board winner.');
  await page.getByRole('button', { name: /Generate 3/ }).click();
  await expect(page.locator('.audition-card[data-status="ready"]')).toHaveCount(3);
  const winner = page.locator('.audition-card').first();
  await winner.getByRole('button', { name: 'Play' }).click();
  const played = await playedAudioUrls(page);
  await winner.getByRole('button', { name: 'Save clip' }).click();
  const wav = winner.getByRole('link', { name: 'WAV', exact: true });
  await expect(wav).toBeVisible();
  expect(exported).toHaveLength(1);
  const take = exported[0].replace(/\/export$/, '/audio');
  expect(played.some((url) => url.endsWith(take))).toBe(true);
  expect(await (await page.request.get(`${baseUrl}${await wav.getAttribute('href')}`)).body()).toEqual(
    await (await page.request.get(`${baseUrl}${take}`)).body(),
  );
  expect(renders).toEqual([]);
});

test('a take the Studio no longer keeps reports the failure without synthesizing again', async ({ page }) => {
  const renders: string[] = [];
  page.on('request', (request) => {
    if (new URL(request.url()).pathname === '/api/jobs/render') renders.push(request.url());
  });
  await page.route('**/api/jobs/*/stages/*/export', async (route) => {
    await route.fulfill({
      status: 404,
      contentType: 'application/json',
      body: JSON.stringify({ error_code: 'JobNotFoundError', detail: 'This preview is no longer kept.' }),
    });
  });
  await page.goto(baseUrl);
  await page.getByLabel('Line').fill('Do not substitute a new performance.');
  await page.getByRole('button', { name: 'Play preview' }).click();
  await page.getByRole('button', { name: 'Save preview' }).click();
  await expect(page.getByText('This preview is no longer kept.')).toBeVisible();
  await expect(page.getByRole('link', { name: 'Download WAV' })).toHaveCount(0);
  expect(renders).toEqual([]);
});

test('compare saves keep successful downloads through partial failure and retry', async ({ page }) => {
  await prepareCompare(page);
  const compared = page.waitForResponse('**/api/jobs/preview');
  await page.getByRole('button', { name: /Compare 2/ }).click();
  const clips = (await jobOutcome(page.request, baseUrl, await compared)).stages.map((item) => item.clip);
  if (!clips[0] || !clips[1]) throw new Error('Both compared takes must exist.');
  const [first, second] = [clips[0], clips[1]];
  await expect(page.locator('.compare-lane').getByRole('button', { name: 'Play' })).toHaveCount(2);
  let failFirst = true;
  const exportPaths: string[] = [];
  const renders: string[] = [];
  page.on('request', (request) => {
    if (new URL(request.url()).pathname === '/api/jobs/render') renders.push(request.url());
  });
  await page.route('**/api/jobs/*/stages/*/export', async (route) => {
    const path = new URL(route.request().url()).pathname;
    exportPaths.push(path);
    if (failFirst && path === exportPath(first)) {
      await route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ error_code: 'PreviewStorageError', detail: 'Synthetic export failure.' }),
      });
    } else {
      await route.continue();
    }
  });
  await page.getByRole('button', { name: 'Save compared clips' }).click();
  await expect(page.getByText('1 compared clip(s) could not be saved. Synthetic export failure.')).toBeVisible();
  const downloads = page.locator('.compare-lane').getByRole('link', { name: 'WAV', exact: true });
  await expect(downloads).toHaveCount(1);
  const retainedHref = await downloads.first().getAttribute('href');
  failFirst = false;
  await page.getByLabel('Line').fill('Edited after the original partial export.');
  await page.getByRole('button', { name: 'Save original compared clips' }).click();
  await expect(downloads).toHaveCount(2);
  expect(await downloads.evaluateAll((links) => links.map((link) => link.getAttribute('href')))).toContain(
    retainedHref,
  );
  expect(exportPaths).toEqual([exportPath(first), exportPath(second), exportPath(first), exportPath(second)]);
  expect(renders).toEqual([]);
});
