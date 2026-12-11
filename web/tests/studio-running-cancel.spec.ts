import path from 'node:path';
import { expect, type Page, type Route, test } from '@playwright/test';

import { endedJob, type PreviewJobRequest, type StudioJob, stage, submittedRequest } from './jobs';
import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
const screenshotDir = process.env.PLAYWRIGHT_SCREENSHOT_DIR;
if (!baseUrl || !screenshotDir) throw new Error('The browser fixture environment is required.');

// The Studio answers every submission with a job already running (or saving), and nothing it follows changes, so
// each notice stays on screen until the person cancels it.
const MAC_RUNNING =
  'If you cancel, the step under way still finishes, because its speech model cannot be stopped midway; ' +
  'then it is thrown away and nothing after it runs.';
const SPARK_RUNNING =
  'If you cancel, the DGX Spark stops its speech model at once and keeps nothing of the step under way.';
const SAVING = 'If you cancel, this save still finishes and is kept; nothing after it runs.';

function underWay(job: StudioJob, state: 'running' | 'publishing'): StudioJob {
  return {
    ...job,
    state,
    revision: 3,
    stages: job.stages.map((item, index) => (index === 0 ? { ...item, state } : item)),
  };
}

/** Answer each submission of `kind` with a job in `state`, never let a watch answer, and record every cancel. */
async function holdUnderWay(page: Page, kind: 'preview' | 'design' | 'render', state: 'running' | 'publishing') {
  const submitted = new Set<string>();
  const cancels: string[] = [];
  await page.route(`**/api/jobs/${kind}`, async (route: Route) => {
    const count = kind === 'preview' ? submittedRequest<PreviewJobRequest>(route.request()).voice_ids.length : 1;
    const pending = Array.from({ length: count }, (_voice, index) => stage(index, { state: 'pending' }));
    const job = underWay(endedJob(kind, pending), state);
    submitted.add(job.id);
    await route.fulfill({ status: 202, json: job });
  });
  await page.route(
    (url) => url.pathname === '/api/jobs' && url.searchParams.has('watch'),
    () => undefined,
  );
  await page.route('**/api/jobs/*/cancel', async (route) => {
    const id = new URL(route.request().url()).pathname.split('/')[3] ?? '';
    if (!submitted.has(id)) return route.fallback(); // Another kind's job.
    cancels.push(id);
    await route.fulfill({
      json: { ...endedJob(kind, [stage(0, { state: 'cancelled' })], id), cancel_requested: true },
    });
  });
  return cancels;
}

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

test('a running preview and running board cards keep Cancel and say the Mac finishes the take under way first', async ({
  page,
}) => {
  const cancels = await holdUnderWay(page, 'preview', 'running');
  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('Speak while the deck runs.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  const deck = page.locator('.performance-deck .job-notice');
  await expect(deck).toHaveAttribute('data-under-way', 'running');
  await expect(deck.locator('strong')).toHaveText('Preview: Running.');
  await expect(deck.locator('.job-notice-cancel')).toHaveText(MAC_RUNNING);

  const board = page.getByRole('region', { name: 'Audition Board', exact: true });
  await board.getByLabel('Audition text', { exact: true }).fill('Every card runs at once here.');
  await board.getByRole('button', { name: 'Generate 3', exact: true }).click();
  const card = board.locator('.audition-card').first();
  await expect(card.locator('.job-notice strong')).toHaveText('Running.');
  await expect(card.locator('.job-notice-cancel')).toHaveText('Cancel lets this take finish, then throws it away.');
  await page.screenshot({ path: path.join(screenshotDir, 'running-cancel.png'), fullPage: true });

  await deck.getByRole('button', { name: 'Cancel preview', exact: true }).click();
  await expect(deck).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Play preview', exact: true })).toBeEnabled();
  await card.getByRole('button', { name: /^Cancel the preview of / }).click();
  await expect(card).toHaveAttribute('data-generation', 'cancelled');
  await expect.poll(() => cancels.length).toBe(2);
});

test('on a DGX Spark a running design says Cancel stops it at once, and a render export being saved says the save finishes', async ({
  page,
}) => {
  const config = (await (await page.request.get(`${baseUrl}/api/ui-config`)).json()) as Record<string, unknown>;
  await page.route('**/api/ui-config', (route) => route.fulfill({ json: { ...config, home: 'spark' } }));
  const designCancels = await holdUnderWay(page, 'design', 'running');
  const renderCancels = await holdUnderWay(page, 'render', 'publishing');
  await page.goto(baseUrl);

  await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Name').fill('Harbour pilot');
  await dialog.getByLabel('Voice design').fill('A harbour pilot talking a captain through the channel at dawn.');
  await dialog.getByLabel('Reference text').fill('Keep her on the red buoys until the bend.');
  await dialog.getByRole('button', { name: 'Create voice', exact: true }).click();
  const designing = dialog.locator('.job-notice');
  await expect(designing.locator('strong')).toHaveText('Running.');
  await expect(designing.locator('.job-notice-cancel')).toHaveText(SPARK_RUNNING);
  await page.screenshot({ path: path.join(screenshotDir, 'running-cancel-spark.png'), fullPage: true });
  await designing.getByRole('button', { name: 'Cancel the voice design', exact: true }).click();
  await expect(designing).toHaveCount(0);
  await expect(dialog.getByRole('button', { name: 'Create voice', exact: true })).toBeEnabled();
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await dialog.getByRole('button', { name: 'Close anyway', exact: true }).click(); // The description is still typed.

  await page.getByLabel('Line', { exact: true }).fill('Save this line as a clip.');
  await page.getByRole('button', { name: 'Render export', exact: true }).click();
  const saving = page.locator('.performance-deck .job-notice');
  await expect(saving).toHaveAttribute('data-under-way', 'publishing');
  await expect(saving.locator('strong')).toHaveText('Render export: Saving.');
  await expect(saving.locator('.job-notice-cancel')).toHaveText(SAVING);
  await saving.getByRole('button', { name: 'Cancel render export', exact: true }).click();
  await expect(saving).toHaveCount(0);
  expect([designCancels.length, renderCancels.length]).toEqual([1, 1]);
});
