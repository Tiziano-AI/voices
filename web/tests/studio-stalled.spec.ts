import path from 'node:path';
import { expect, test } from '@playwright/test';

import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
const screenshotDir = process.env.PLAYWRIGHT_SCREENSHOT_DIR;
if (!baseUrl || !screenshotDir) throw new Error('The browser fixture environment is required.');

// The "stalled" fixture's disk fills up as the engine starts its first speech: from then on no job can record its
// progress, so the queue pauses with that first job still running and the others waiting behind it.
const PAUSED =
  /^The queue is paused because Voices cannot save its work in .+\/jobs \(No space left on device\)\. Free some disk space or fix that folder, and it carries on by itself\.$/;
const PAUSED_JOB = 'Paused until Voices can save its work again.';

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

test('a queue that pauses while the page follows its jobs says why once, and pauses each of them at once', async ({
  page,
}) => {
  await page.goto(baseUrl);
  const board = page.getByRole('region', { name: 'Audition Board', exact: true });
  await board.getByLabel('Audition text', { exact: true }).fill('Wait for room on the disk.');
  await board.getByRole('button', { name: 'Generate 3', exact: true }).click();
  const cards = board.locator('.audition-card');
  await expect(cards.nth(2).getByRole('status')).toContainText(/^Waiting for [12] earlier jobs? to finish\./);

  // The pause records nothing, so no job's record changes: the page still hears of it well before a watch's 25 s.
  const banner = page.locator('.queue-pause-banner');
  await expect(banner).toHaveText(PAUSED, { timeout: 5000 });
  await expect(banner).toHaveCount(1);
  for (const index of [0, 1, 2]) {
    // The first job was running when the disk filled; it waits on the queue like the others now.
    await expect(cards.nth(index).locator('.job-notice strong')).toHaveText(PAUSED_JOB);
    await expect(cards.nth(index)).toHaveAttribute('data-status', 'waiting');
  }
  // A paused queue cannot save a cancel yet, but holds it, so Cancel is offered all the same.
  await expect(board.getByRole('button', { name: /^Cancel the preview of / })).toHaveCount(3);

  await page.getByLabel('Line', { exact: true }).fill('Speak once the disk has room.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  const deck = page.locator('.performance-deck .job-notice');
  await expect(deck).toHaveAttribute('data-wait-code', 'queue_stalled');
  await expect(deck.locator('strong')).toHaveText(`Preview: ${PAUSED_JOB}`);
  await expect(deck.getByRole('button', { name: 'Cancel preview', exact: true })).toBeVisible();
  await page.screenshot({ path: path.join(screenshotDir, 'story-job-stalled.png'), fullPage: true });

  const service = (await (await page.request.get(`${baseUrl}/api/service`)).json()) as {
    queue: { waiting: number; running: number; stalled: { text: string } | null };
  };
  expect(service.queue).toMatchObject({ waiting: 3, running: 1 });
  expect(service.queue.stalled?.text).toMatch(PAUSED);
});
