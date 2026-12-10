import path from 'node:path';
import { expect, test } from '@playwright/test';

import { STUDIO_CONNECTION_LOST_MESSAGE } from '../src/lib/api';
import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
const screenshotDir = process.env.PLAYWRIGHT_SCREENSHOT_DIR;
if (!baseUrl || !screenshotDir) throw new Error('The browser fixture environment is required.');

// The "slow" fixture's engine takes about a second per call, so later jobs visibly wait for earlier ones.

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

test('a job waiting its turn says why and for how long, and Cancel ends it before it runs', async ({ page }) => {
  await page.goto(baseUrl);
  const board = page.getByRole('region', { name: 'Audition Board', exact: true });
  await board.getByLabel('Audition text', { exact: true }).fill('Queue these takes one after another.');
  await board.getByRole('button', { name: 'Generate 3', exact: true }).click();
  const cards = board.locator('.audition-card');
  const last = cards.nth(2);
  await expect(last).toHaveAttribute('data-status', 'waiting');
  await expect(last.getByRole('status')).toContainText(/Waiting for [12] earlier jobs? to finish\./);
  await expect(last.getByRole('status')).toContainText(/Waited \d+ s so far\./);

  await page.getByLabel('Line', { exact: true }).fill('Speak once the board is done.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  const notice = page.locator('.performance-deck .job-notice');
  await expect(notice).toContainText(/^Preview: Waiting for [1-3] earlier jobs? to finish\./);
  await expect(notice).toContainText(/Waited \d+ s so far\./);
  await expect(page.getByRole('button', { name: 'Generating…', exact: true }).first()).toBeDisabled();
  await page.screenshot({ path: path.join(screenshotDir, 'story-job-waiting.png'), fullPage: true });

  const cancelled = page.waitForResponse((response) => response.url().endsWith('/cancel'));
  await notice.getByRole('button', { name: 'Cancel preview', exact: true }).click();
  expect((await (await cancelled).json()).state).toBe('cancelled');
  await expect(notice).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Play preview', exact: true })).toBeEnabled();

  await last.getByRole('button', { name: /^Cancel the preview of / }).click();
  await expect(last).toHaveAttribute('data-generation', 'failed');
  await expect(last.getByText('Cancelled before it was generated.', { exact: true })).toBeVisible();
  await expect(board.locator('.audition-card[data-generation="ready"]')).toHaveCount(2);
  await expect(last.getByRole('button', { name: 'Retry', exact: true })).toBeEnabled();
  await expect(page.getByRole('button', { name: 'Replay preview', exact: true })).toHaveCount(0);
  await page.screenshot({ path: path.join(screenshotDir, 'story-job-cancelled.png'), fullPage: true });

  const jobs = (await (await page.request.get(`${baseUrl}/api/jobs`)).json()) as Array<{ kind: string; state: string }>;
  expect(jobs.map((job) => `${job.kind}:${job.state}`).sort()).toEqual([
    'preview:cancelled',
    'preview:cancelled',
    'preview:done',
    'preview:done',
  ]);
});

test('a lost Studio connection is shown while jobs are followed, and following resumes', async ({ page }) => {
  const watching = (url: URL) => url.pathname === '/api/jobs' && url.searchParams.has('watch');
  await page.route(watching, (route) => route.abort('failed'));
  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('Finish while the page cannot see you.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  const banner = page.locator('.connection-banner');
  await expect(banner).toHaveText(
    `${STUDIO_CONNECTION_LOST_MESSAGE} Queued and running work carries on once it is back.`,
  );
  await page.screenshot({ path: path.join(screenshotDir, 'story-job-connection-lost.png'), fullPage: true });

  await page.unroute(watching);
  await expect(page.getByRole('button', { name: 'Replay preview', exact: true })).toBeVisible();
  await expect(banner).toHaveCount(0);
});

test('a design refused for a saved id names the way out on this form', async ({ page }) => {
  await page.goto(baseUrl);
  await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Name').fill('Noir again');
  await dialog.getByLabel('Voice id').fill('noir_narrator');
  await dialog.getByLabel('Voice design').fill('A night porter telling a late guest where the lift is.');
  await dialog.getByLabel('Reference text').fill('The lift is past the stairs.');
  await dialog.getByRole('button', { name: 'Create voice', exact: true }).click();
  await expect(dialog.getByRole('alert')).toHaveText(
    /^Voice 'noir_narrator' already exists\. Tick "Overwrite existing voice" to replace it\.$/,
  );
  await expect(dialog.getByRole('button', { name: 'Create voice', exact: true })).toBeEnabled();
  await page.screenshot({ path: path.join(screenshotDir, 'story-job-refused.png'), fullPage: true });
});
