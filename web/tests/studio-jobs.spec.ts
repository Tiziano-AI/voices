import path from 'node:path';
import { expect, test } from '@playwright/test';

import { endedJob, fulfillJob, type PreviewJobRequest, type StudioJob, stage, submittedRequest } from './jobs';
import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
const screenshotDir = process.env.PLAYWRIGHT_SCREENSHOT_DIR;
if (!baseUrl || !screenshotDir) throw new Error('The browser fixture environment is required.');

// The "slow" fixture's engine takes about a second per call, so later jobs visibly wait for earlier ones.

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

test('a job waiting its turn says why, and Cancel ends it before it runs as cancelled, not failed', async ({
  page,
}) => {
  await page.goto(baseUrl);
  const board = page.getByRole('region', { name: 'Audition Board', exact: true });
  await board.getByLabel('Audition text', { exact: true }).fill('Queue these takes one after another.');
  await board.getByRole('button', { name: 'Generate 3', exact: true }).click();
  const cards = board.locator('.audition-card');
  const last = cards.nth(2);
  await expect(last).toHaveAttribute('data-status', 'waiting');
  await expect(last.getByRole('status')).toContainText(/Waiting for [12] earlier jobs? to finish\./);
  await expect(last.getByRole('status')).not.toContainText('Waited'); // Its first seconds of waiting say nothing.

  await page.getByLabel('Line', { exact: true }).fill('Speak once the board is done.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  const notice = page.locator('.performance-deck .job-notice');
  await expect(notice).toContainText(/^Preview: Waiting for [1-3] earlier jobs? to finish\./);
  await expect(notice).not.toContainText('Waited');
  await expect(page.getByRole('button', { name: 'Generating…', exact: true }).first()).toBeDisabled();
  await page.screenshot({ path: path.join(screenshotDir, 'story-job-waiting.png'), fullPage: true });

  const cancelled = page.waitForResponse((response) => response.url().endsWith('/cancel'));
  await notice.getByRole('button', { name: 'Cancel preview', exact: true }).click();
  expect((await (await cancelled).json()).state).toBe('cancelled');
  await expect(notice).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Play preview', exact: true })).toBeEnabled();

  await last.getByRole('button', { name: /^Cancel the preview of / }).click();
  await expect(last).toHaveAttribute('data-generation', 'cancelled');
  await expect(last).toHaveAttribute('data-status', 'cancelled');
  await expect(last.locator('.candidate-meta')).toContainText('Cancelled');
  await expect(last.locator('.candidate-meta')).not.toContainText('Failed');
  await expect(last.getByText('Cancelled before it was generated.', { exact: true })).toBeVisible();
  await expect(board.locator('.audition-card[data-generation="ready"]')).toHaveCount(2);
  await expect(board.locator('.board-progress')).toHaveText(
    '2 ready. 0 pending. 0 failed. 1 cancelled. 0 unattempted.',
  );
  await expect(last.getByRole('button', { name: 'Retry', exact: true })).toBeEnabled();
  await expect(page.getByRole('button', { name: 'Replay preview', exact: true })).toHaveCount(0);
  await page.screenshot({ path: path.join(screenshotDir, 'story-job-cancelled.png'), fullPage: true });

  await last.getByRole('button', { name: 'Retry', exact: true }).click();
  await expect(last).toHaveAttribute('data-generation', 'ready');
  await expect(board.locator('.board-progress')).toHaveText('3 ready. 0 pending. 0 failed. 0 unattempted.');

  const jobs = (await (await page.request.get(`${baseUrl}/api/jobs`)).json()) as Array<{ kind: string; state: string }>;
  expect(jobs.map((job) => `${job.kind}:${job.state}`).sort()).toEqual([
    'preview:cancelled',
    'preview:cancelled',
    'preview:done',
    'preview:done',
    'preview:done',
  ]);
});

test('a wait says how long it has lasted only once that is a few seconds', async ({ page }) => {
  // The Studio reports the deck's preview as waiting for 12 s and each board card for 1 s; nothing moves on.
  const observedAt = Date.parse('2026-12-10T12:00:00Z');
  const queued = (request: PreviewJobRequest, waitedSeconds: number): StudioJob => ({
    ...endedJob('preview', [stage(0, { state: 'pending' })]),
    state: 'queued',
    revision: 1,
    reason: {
      code: 'behind_job',
      text: 'Waiting for the jobs submitted before it.',
      holder: null,
      since: new Date(observedAt - waitedSeconds * 1000).toISOString(),
    },
    ahead: request.voice_ids.length,
    observed_at: new Date(observedAt).toISOString(),
  });
  await page.route('**/api/jobs/preview', async (route) => {
    const request = submittedRequest<PreviewJobRequest>(route.request());
    await fulfillJob(route, queued(request, request.text.startsWith('Deck') ? 12 : 1));
  });
  await page.route(
    (url) => url.pathname === '/api/jobs' && url.searchParams.has('watch'),
    () => undefined, // The watch stays open: these jobs never change.
  );

  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('Deck line that waits.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  const deck = page.locator('.performance-deck .job-notice');
  await expect(deck).toContainText('Preview: Waiting for 1 earlier job to finish. Waited 12 s so far.');

  const board = page.getByRole('region', { name: 'Audition Board', exact: true });
  await board.getByLabel('Audition text', { exact: true }).fill('Board line that waits.');
  await board.getByRole('button', { name: 'Generate 3', exact: true }).click();
  const card = board.locator('.audition-card').first().getByRole('status');
  await expect(card).toHaveText(/^Waiting for 1 earlier job to finish\.\s*Cancel$/);
  await page.screenshot({ path: path.join(screenshotDir, 'story-job-waited.png'), fullPage: true });
  await expect(card).toContainText(/Waited [5-9] s so far\./, { timeout: 10_000 });
});

test('a lost Studio connection is shown while jobs are followed, and following resumes', async ({ page }) => {
  const watching = (url: URL) => url.pathname === '/api/jobs' && url.searchParams.has('watch');
  await page.route(watching, (route) => route.abort('failed'));
  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('Finish while the page cannot see you.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  const banner = page.locator('.connection-banner');
  await expect(banner).toHaveText(
    'Studio connection lost. Run "voices ui" in Terminal again and leave it running. ' +
      'Queued and running work carries on once it is back.',
  );
  await page.screenshot({ path: path.join(screenshotDir, 'story-job-connection-lost.png'), fullPage: true });

  await page.unroute(watching);
  await expect(page.getByRole('button', { name: 'Replay preview', exact: true })).toBeVisible();
  await expect(banner).toHaveCount(0);
});

test('on a DGX Spark a lost Studio names the service command, not "voices ui"', async ({ page }) => {
  const config = (await (await page.request.get(`${baseUrl}/api/ui-config`)).json()) as Record<string, unknown>;
  await page.route('**/api/ui-config', (route) => route.fulfill({ json: { ...config, home: 'spark' } }));
  const watching = (url: URL) => url.pathname === '/api/jobs' && url.searchParams.has('watch');
  await page.route(watching, (route) => route.abort('failed'));
  await page.goto(baseUrl);
  await page.getByLabel('Line', { exact: true }).fill('Finish while the service is away.');
  await page.getByRole('button', { name: 'Play preview', exact: true }).click();
  await expect(page.locator('.connection-banner')).toHaveText(
    'Studio connection lost. If it does not come back by itself, run "voices service start" on the DGX Spark. ' +
      'Queued and running work carries on once it is back.',
  );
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

// The restarting Studio is out of reach: the connection fails, or a proxy in front of it answers for it.
for (const lost of ['fails', "gets a proxy's 502"] as const) {
  test(`a cancel the Studio held is sent again once a restarted Studio has forgotten it (the watch ${lost})`, async ({
    page,
  }) => {
    // The Studio answers the deck's preview as queued, holds its cancel (it cannot save it), then restarts: the
    // watch loses it once, and the restarted Studio shows the job queued again, at the very revision the page holds.
    const job = { ...endedJob('preview', [stage(0, { state: 'pending' })]), state: 'queued' as const, ahead: 1 };
    const waiting = { code: 'behind_job', text: 'Waiting.', holder: null, since: job.observed_at };
    const queued: StudioJob = { ...job, revision: 1, reason: waiting };
    const held: StudioJob = { ...job, state: 'cancelled', revision: 2, cancel_requested: true, cancel_held: true };
    const forgotten: StudioJob = { ...queued, revision: 2, reason: { ...waiting, code: 'service_restarted' } };
    const recorded: StudioJob = { ...held, revision: 3, cancel_held: false };
    const cancels: string[] = [];
    const watches: URL[] = [];
    await page.route('**/api/jobs/preview', (route) => fulfillJob(route, queued));
    await page.route(`**/api/jobs/${job.id}/cancel`, async (route) => {
      cancels.push(route.request().method());
      await route.fulfill({ json: cancels.length === 1 ? held : recorded });
    });
    await page.route(
      (url) => url.pathname === '/api/jobs' && url.searchParams.has('watch'),
      async (route) => {
        const url = new URL(route.request().url());
        if (url.searchParams.get('watch') !== `${job.id}:2`) return; // Following the queued job: nothing changes.
        watches.push(url);
        // The Studio restarts; then the page asks at once; later asks wait while the cancel is sent again.
        if (watches.length === 1 && lost === 'fails') await route.abort('failed');
        else if (watches.length === 1)
          await route.fulfill({ status: 502, contentType: 'text/html', body: '<h1>502</h1>' });
        else if (watches.length === 2) await route.fulfill({ json: [forgotten] });
      },
    );

    await page.goto(baseUrl);
    await page.getByLabel('Line', { exact: true }).fill('Cancel me before the restart.');
    await page.getByRole('button', { name: 'Play preview', exact: true }).click();
    const deck = page.locator('.performance-deck .job-notice');
    await deck.getByRole('button', { name: 'Cancel preview', exact: true }).click();
    const notice = page.locator('.cancel-banner');
    await expect(notice).toHaveText(
      'Voices stopped a job you cancelled, but cannot save that cancel until it can save its work again. If the ' +
        'Studio restarts before then, it forgets the cancel and the job may run again; keep this page open and it ' +
        'cancels that job again once the Studio answers.',
    );

    await expect(notice).toHaveCount(0);
    expect(cancels).toEqual(['POST', 'POST']);
    expect(watches.slice(0, 2).map((url) => url.searchParams.get('wait'))).toEqual(['25', '0']);
    expect(watches.every((url) => !url.searchParams.has('stalled'))).toBe(true);
  });
}
