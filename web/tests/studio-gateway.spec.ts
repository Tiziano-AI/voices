import path from 'node:path';
import { expect, type Route, test } from '@playwright/test';

import { endedJob, fulfillJob, type StudioJob, stage } from './jobs';
import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
const screenshotDir = process.env.PLAYWRIGHT_SCREENSHOT_DIR;
if (!baseUrl || !screenshotDir) throw new Error('The browser fixture environment is required.');

// Behind the DGX Spark's public hostname, a proxy answers while the Studio restarts: an error page of its own, not
// the Studio's `{error_code, detail}`. The page must take that as a lost connection and keep following, never as
// the Studio refusing. The "slow" fixture's engine takes about a second per call.

const SPARK_LOST =
  'Studio connection lost. If it does not come back by itself, run "voices service start" on the DGX Spark. ' +
  'Queued and running work carries on once it is back.';
const MAC_LOST = 'Studio connection lost. Run "voices ui" in Terminal again and leave it running.';
const watching = (url: URL) => url.pathname === '/api/jobs' && url.searchParams.has('watch');

function proxyAnswer(route: Route, status: 502 | 503 | 504) {
  return route.fulfill({ status, contentType: 'text/html', body: `<html><body><h1>${status}</h1></body></html>` });
}

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

test('a proxy answering for a restarting Spark service is a lost connection, and following resumes', async ({
  page,
}) => {
  const config = (await (await page.request.get(`${baseUrl}/api/ui-config`)).json()) as Record<string, unknown>;
  await page.route('**/api/ui-config', (route) => route.fulfill({ json: { ...config, home: 'spark' } }));
  const answered: number[] = [];
  await page.route(watching, (route) => {
    const status = ([502, 504, 503] as const)[answered.length % 3] ?? 502;
    answered.push(status);
    return proxyAnswer(route, status);
  });
  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('Finish while the service restarts.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  const banner = page.locator('.connection-banner');
  await expect(banner).toHaveText(SPARK_LOST);
  await expect.poll(() => answered.length, { timeout: 10_000 }).toBeGreaterThanOrEqual(3);
  await expect(page.locator('.performance-deck .edge-message')).toBeEmpty(); // Nothing failed.
  await expect(page.getByRole('button', { name: 'Generating…', exact: true }).first()).toBeDisabled();
  // The page last heard the job was next in line: it may be running by now, and it can still be cancelled.
  const notice = page.locator('.performance-deck .job-notice');
  await expect(notice.locator('strong')).toHaveText('Preview: Starting.');
  await expect(notice.getByRole('button', { name: 'Cancel preview', exact: true })).toBeEnabled();
  await page.screenshot({ path: path.join(screenshotDir, 'gateway-reconnect.png'), fullPage: true });

  await page.unroute(watching);
  await expect(page.getByRole('button', { name: 'Replay preview', exact: true })).toBeVisible();
  await expect(banner).toHaveCount(0);
});

test('a cancel a proxy answered for is sent again until the Studio records it', async ({ page }) => {
  const job = endedJob('preview', [stage(0, { state: 'pending' })]);
  const waiting = { code: 'behind_job', text: 'Waiting.', holder: null, since: job.observed_at };
  const queued: StudioJob = { ...job, state: 'queued', revision: 1, ahead: 1, reason: waiting };
  const cancelled: StudioJob = { ...endedJob('preview', [stage(0, { state: 'cancelled' })], job.id) };
  const cancels: number[] = [];
  await page.route('**/api/jobs/preview', (route) => fulfillJob(route, queued));
  await page.route(watching, () => undefined); // The job never changes on its own.
  await page.route(`**/api/jobs/${job.id}/cancel`, async (route) => {
    cancels.push(cancels.length);
    if (cancels.length === 1) await proxyAnswer(route, 503);
    else await route.fulfill({ json: { ...cancelled, revision: 4, cancel_requested: true } });
  });
  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('Cancel me while the proxy answers.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  await page
    .locator('.performance-deck .job-notice')
    .getByRole('button', { name: 'Cancel preview', exact: true })
    .click();
  const notice = page.locator('.cancel-banner');
  await expect(notice).toHaveText(
    'This page could not reach the Studio to cancel a job. It keeps trying; until the Studio answers, that work ' +
      'may still run.',
  );
  await expect(notice).toHaveCount(0);
  expect(cancels).toEqual([0, 1]);
});

test("a proxy's error page on a submission says the Studio is out of reach; the Studio's own 503 says why", async ({
  page,
}) => {
  const refused = 'Voices cannot save new work: the disk that holds its jobs is full.';
  const answers: Array<(route: Route) => Promise<void>> = [
    (route) => proxyAnswer(route, 503),
    (route) => route.fulfill({ status: 503, json: { error_code: 'JobStoreUnwritableError', detail: refused } }),
  ];
  await page.route('**/api/jobs/preview', async (route) => {
    const answer = answers.shift();
    if (answer) await answer(route);
    else await route.continue();
  });
  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('Ask three times.');
  const play = page.getByRole('button', { name: 'Play preview', exact: true });
  const message = page.locator('.performance-deck .edge-message');
  await play.click();
  await expect(message).toHaveText(MAC_LOST);
  await play.click();
  await expect(message).toHaveText(refused);
  await play.click();
  await expect(page.getByRole('button', { name: 'Replay preview', exact: true })).toBeVisible();
  await expect(message).toBeEmpty();
});
