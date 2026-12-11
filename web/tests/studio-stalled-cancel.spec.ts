import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { expect, test } from '@playwright/test';

import type { StudioJob } from './jobs';
import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
const screenshotDir = process.env.PLAYWRIGHT_SCREENSHOT_DIR;
const fixtureRoot = process.env.PLAYWRIGHT_FIXTURE_ROOT;
if (!baseUrl || !screenshotDir || !fixtureRoot) throw new Error('The browser fixture environment is required.');

// The "stalled" fixture's disk fills up as the engine starts its first speech, and stays full until this spec
// creates `disk-freed` in the fixture's folder; the paused queue then tries again within about 5 s.
const held = (count: number) =>
  `Voices stopped ${count} jobs you cancelled, but cannot save those cancels until it can save its work again. ` +
  'If the Studio restarts before then, it forgets those cancels and the jobs may run again; keep this page ' +
  'open and it cancels them again once the Studio answers.';

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

test('cancels made while the queue is paused are held and said so where they were made, then saved once the disk has room, and none of those jobs runs', async ({
  page,
}) => {
  await page.goto(baseUrl);
  const board = page.getByRole('region', { name: 'Audition Board', exact: true });
  await board.getByLabel('Audition text', { exact: true }).fill('Wait for room on the disk.');
  await board.getByRole('button', { name: 'Generate 3', exact: true }).click();
  const pause = page.locator('.queue-pause-banner');
  await expect(pause).toBeVisible({ timeout: 5000 });
  await page.getByLabel('Line', { exact: true }).fill('Never spoken.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  const deck = page.locator('.performance-deck .job-notice');
  await expect(deck).toHaveAttribute('data-wait-code', 'queue_stalled');

  // The first card's job was running when the disk filled; cancel the second, remove the third, and the deck's.
  const cards = board.locator('.audition-card');
  await cards
    .nth(1)
    .getByRole('button', { name: /^Cancel the preview of / })
    .click();
  await expect(cards.nth(1)).toHaveAttribute('data-generation', 'cancelled');
  await cards
    .nth(2)
    .getByRole('button', { name: /^Remove / })
    .click();
  await expect(cards).toHaveCount(2);
  await deck.getByRole('button', { name: 'Cancel preview', exact: true }).click();
  await expect(deck).toHaveCount(0);
  const notice = page.locator('.cancel-banner');
  await expect(notice).toHaveText(held(3));
  await expect(notice).toHaveAttribute('role', 'status');
  await page.screenshot({ path: path.join(screenshotDir, 'queue-cancel-while-paused.png'), fullPage: true });

  // The creation dialog covers the page's notices, so it says the same where its own Cancel was pressed.
  await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Name').fill('Never designed');
  await dialog.getByLabel('Voice design').fill('A ferry captain calling the last boat of the night.');
  await dialog.getByLabel('Reference text').fill('Last boat, last call.');
  await dialog.getByRole('button', { name: 'Create voice', exact: true }).click();
  await dialog.getByRole('button', { name: 'Cancel the voice design', exact: true }).click();
  await expect(dialog.locator('.cancel-banner')).toHaveText(held(4));
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await dialog.getByRole('button', { name: 'Close anyway', exact: true }).click(); // The description is still typed.
  await expect(dialog).toHaveCount(0);
  const paused = (await (await page.request.get(`${baseUrl}/api/service`)).json()) as {
    queue: { cancels_held: number; stalled: object | null };
  };
  expect(paused.queue.cancels_held).toBe(4);

  await writeFile(path.join(fixtureRoot, 'disk-freed'), '');
  await expect(notice).toHaveCount(0, { timeout: 20_000 });
  await expect(pause).toHaveCount(0);
  await expect(cards.first()).toHaveAttribute('data-generation', 'ready', { timeout: 10_000 });

  const jobs = (await (await page.request.get(`${baseUrl}/api/jobs`)).json()) as StudioJob[];
  const cancelled = jobs.filter((job) => job.state === 'cancelled');
  expect(jobs.map((job) => `${job.kind}:${job.state}`).sort()).toEqual([
    'design:cancelled',
    'preview:cancelled',
    'preview:cancelled',
    'preview:cancelled',
    'preview:done',
  ]);
  for (const job of cancelled) {
    expect(job.cancel_held).toBe(false);
    expect(job.stages.map((stage) => stage.state)).toEqual(['cancelled']); // Never ran, never produced a take.
  }
});
