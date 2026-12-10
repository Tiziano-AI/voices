import path from 'node:path';
import { expect, type Route, test } from '@playwright/test';

import { endedJob, fulfillJob, type StudioJob, stage } from './jobs';
import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
const screenshotDir = process.env.PLAYWRIGHT_SCREENSHOT_DIR;
if (!baseUrl || !screenshotDir) throw new Error('The browser fixture environment is required.');

// Behind the DGX Spark's public hostname, a proxy answers while the Studio restarts: an error page of its own, not
// the Studio's `{error_code, detail}`. The page must take that as a lost connection and keep following, never as
// the Studio refusing. Its access proxy answers for the Studio too once a sign-in expires: a redirect to its sign-in
// page, or that page itself where JSON was expected. The page says to sign in again and keeps following. Only the
// Studio's own refusal ends it. The "slow" fixture's engine takes about a second per call.

const SPARK_LOST =
  'Studio connection lost. If it does not come back by itself, run "voices service start" on the DGX Spark. ' +
  'Queued and running work carries on once it is back.';
const MAC_LOST = 'Studio connection lost. Run "voices ui" in Terminal again and leave it running.';
const SIGN_IN = 'Your sign-in to this Studio has expired. Reload this page and sign in again.';
const watching = (url: URL) => url.pathname === '/api/jobs' && url.searchParams.has('watch');
// Cloudflare's own answers when the origin, or the tunnel to it, does not answer it properly.
const CLOUDFLARE = [520, 521, 522, 523, 524, 525, 526, 527, 528, 529, 530];

function proxyAnswer(route: Route, status: number) {
  return route.fulfill({ status, contentType: 'text/html', body: `<html><body><h1>${status}</h1></body></html>` });
}

/** An access proxy whose session expired: a redirect to its sign-in page, or that page where JSON was expected. */
function signInAnswer(route: Route, how: 'redirect' | 'page' | 401) {
  if (how === 'redirect') {
    return route.fulfill({ status: 302, headers: { location: 'https://team.example.com/cdn-cgi/access/login' } });
  }
  return route.fulfill({
    status: how === 'page' ? 200 : how,
    contentType: 'text/html',
    body: '<html><body><form><button>Sign in</button></form></body></html>',
  });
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
    const status = [530, 502, 522, 504, 503][answered.length % 5] ?? 502;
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

test("every answer Cloudflare gives for an origin it cannot reach is a lost connection, never the Studio's refusal", async ({
  page,
}) => {
  const answers = [...CLOUDFLARE];
  await page.route('**/api/jobs/preview', async (route) => {
    const status = answers.shift();
    if (status) await proxyAnswer(route, status);
    else await route.continue();
  });
  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('Ask until the tunnel is back.');
  const play = page.getByRole('button', { name: 'Play preview', exact: true });
  const message = page.locator('.performance-deck .edge-message');
  for (const _status of CLOUDFLARE) {
    await play.click();
    await expect(message).toHaveText(MAC_LOST);
  }
  await play.click();
  await expect(page.getByRole('button', { name: 'Replay preview', exact: true })).toBeVisible();
  await expect(message).toBeEmpty();
});

test('an expired sign-in says to sign in again, keeps following, and the job ends once it is renewed', async ({
  page,
}) => {
  const asked: string[] = [];
  await page.route(watching, (route) => {
    const how = (['redirect', 'page', 401] as const)[asked.length % 3] ?? 'redirect';
    asked.push(String(how));
    return signInAnswer(route, how);
  });
  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('Finish while the sign-in is renewed.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  const banner = page.locator('.connection-banner');
  await expect(banner).toHaveText(`${SIGN_IN} Queued and running work carries on in the Studio meanwhile.`);
  await expect.poll(() => asked.length, { timeout: 10_000 }).toBeGreaterThanOrEqual(3);
  await expect(banner).toHaveText(`${SIGN_IN} Queued and running work carries on in the Studio meanwhile.`);
  await expect(page.locator('.performance-deck .edge-message')).toBeEmpty(); // Nothing failed.
  await page.screenshot({ path: path.join(screenshotDir, 'gateway-sign-in.png'), fullPage: true });

  await page.unroute(watching);
  await expect(page.getByRole('button', { name: 'Replay preview', exact: true })).toBeVisible();
  await expect(banner).toHaveCount(0);
});

test('a submission an expired sign-in stops says to sign in again rather than that the Studio refused', async ({
  page,
}) => {
  const answers: Array<'redirect' | 'page' | 401> = ['redirect', 'page', 401];
  await page.route('**/api/jobs/preview', async (route) => {
    const how = answers.shift();
    if (how) await signInAnswer(route, how);
    else await route.continue();
  });
  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('Sign in, then ask again.');
  const play = page.getByRole('button', { name: 'Play preview', exact: true });
  const message = page.locator('.performance-deck .edge-message');
  for (let tries = 0; tries < 3; tries += 1) {
    await play.click();
    await expect(message).toHaveText(SIGN_IN);
  }
  await play.click();
  await expect(page.getByRole('button', { name: 'Replay preview', exact: true })).toBeVisible();
});

test("the Studio's own refusal while following ends it once, and is never asked again", async ({ page }) => {
  const refused = 'Studio data is not served to other sites.';
  let asked = 0;
  await page.route(watching, (route) => {
    asked += 1;
    return route.fulfill({ status: 403, json: { error_code: 'RequestNotAdmitted', detail: refused } });
  });
  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('Refused by the Studio itself.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  await expect(page.locator('.performance-deck .edge-message')).toHaveText(refused);
  await expect(page.locator('.connection-banner')).toHaveCount(0);
  await page.waitForTimeout(2_500); // Longer than the first two retries would wait.
  expect(asked).toBe(1);
});
