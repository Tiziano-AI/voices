import path from 'node:path';
import { expect, test } from '@playwright/test';

import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
const screenshotDir = process.env.PLAYWRIGHT_SCREENSHOT_DIR;
const fixtureRoot = process.env.PLAYWRIGHT_FIXTURE_ROOT;
if (!baseUrl || !screenshotDir || !fixtureRoot) throw new Error('The browser fixture environment is required.');

// The "faults" fixture's disk is full from the start, so the Studio can save no new job, and its job folder keeps
// one job whose record cannot be read.
const jobs = path.join(fixtureRoot, 'jobs');
const unreadable = path.join(jobs, '0123456789abcdef0123456789abcdef');
const REFUSED =
  `Voices cannot save its work in ${jobs} (No space left on device), so nothing changed. ` +
  'Free some disk space or fix that folder, then try again.';

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

test('a job record Voices cannot read is named, folder and all, while the Studio stays usable', async ({ page }) => {
  await page.goto(baseUrl);
  const problems = page.locator('.job-problems-banner');
  await expect(problems).toHaveAttribute('role', 'status');
  await expect(problems.getByRole('listitem')).toHaveText(
    `Voices cannot read the job kept in ${unreadable} (its job.json is not a whole job record), so it did not ` +
      'resume that job. Look at that folder, then remove it. Other work carries on.',
  );
  await expect(page.getByLabel('Line', { exact: true })).toBeEditable();
  await page.screenshot({ path: path.join(screenshotDir, 'queue-unreadable-record.png'), fullPage: true });
});

test('new work the Studio cannot save is refused where it was asked for, in words saying what to do', async ({
  page,
}) => {
  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('There is no room for this line.');
  const submitted = page.waitForResponse((response) => response.url().endsWith('/api/jobs/preview'));
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  const answer = await submitted;
  expect(answer.status()).toBe(503);
  expect(await answer.json()).toEqual({ error_code: 'JobStoreUnwritableError', detail: REFUSED });
  await expect(page.locator('.performance-deck .edge-message')).toHaveText(REFUSED);
  await expect(page.getByRole('button', { name: 'Play preview', exact: true })).toBeEnabled();

  const board = page.getByRole('region', { name: 'Audition Board', exact: true });
  await board.getByLabel('Audition text', { exact: true }).fill('No room for these takes either.');
  await board.getByRole('button', { name: 'Generate 3', exact: true }).click();
  const refused = board.locator('.audition-card[data-status="error"]');
  await expect(refused).toHaveCount(3);
  for (const index of [0, 1, 2]) await expect(refused.nth(index).locator('.candidate-error')).toHaveText(REFUSED);
  await expect(board.locator('.edge-message')).toHaveText(REFUSED); // In full: a card shows only its start.
  await page.screenshot({ path: path.join(screenshotDir, 'queue-refused-submit.png'), fullPage: true });

  const kept = (await (await page.request.get(`${baseUrl}/api/jobs`)).json()) as unknown[];
  expect(kept).toEqual([]);
});
