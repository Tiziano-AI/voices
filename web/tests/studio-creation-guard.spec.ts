import { expect, type Page, test } from '@playwright/test';

import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
const screenshotDir = process.env.PLAYWRIGHT_SCREENSHOT_DIR;

if (!baseUrl || !screenshotDir) {
  throw new Error('PLAYWRIGHT_BASE_URL and PLAYWRIGHT_SCREENSHOT_DIR are required.');
}

const LOSS = 'Closing now loses the voice you were describing.';

async function openDesign(page: Page) {
  await page.goto(baseUrl as string);
  await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Build a new voice' });
  await expect(dialog).toBeVisible();
  return dialog;
}

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

test('Close and Escape ask before discarding a typed draft, and keep it when told to', async ({ page }) => {
  const dialog = await openDesign(page);
  const name = dialog.getByLabel('Name', { exact: true });
  await name.fill('Harbor Guide');

  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  const guard = dialog.getByRole('alertdialog', { name: 'Close without saving?' });
  await expect(guard).toContainText(LOSS);
  const keep = guard.getByRole('button', { name: 'Keep editing', exact: true });
  await expect(keep).toBeFocused();
  await keep.click();
  await expect(guard).toHaveCount(0);
  await expect(name).toHaveValue('Harbor Guide');

  await page.keyboard.press('Escape');
  await expect(guard).toContainText(LOSS);
  await page.keyboard.press('Escape'); // A second Escape means "keep editing", never "discard".
  await expect(guard).toHaveCount(0);
  await expect(dialog).toBeVisible();
  await expect(name).toHaveValue('Harbor Guide');

  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await guard.getByRole('button', { name: 'Close anyway', exact: true }).click();
  await expect(dialog).toHaveCount(0);
});

test('Escape, however often, never closes a dialog that holds a draft', async ({ page }) => {
  const dialog = await openDesign(page);
  const name = dialog.getByLabel('Name', { exact: true });
  await name.fill('Harbor Guide');
  const guard = dialog.getByRole('alertdialog', { name: 'Close without saving?' });
  // A browser stops letting a page refuse its own close request after the first Escape; six go past that.
  for (let press = 1; press <= 6; press += 1) {
    await page.keyboard.press('Escape');
    await expect(guard).toHaveCount(press % 2);
    expect(await dialog.evaluate((element: HTMLDialogElement) => element.open)).toBe(true);
  }
  await expect(name).toHaveValue('Harbor Guide');
});

test('a close the browser forces through asks when there is a draft, and leaves a working page', async ({ page }) => {
  // What a close request the page may not refuse does (a repeated Android Back): `cancel`, then `close`.
  const forceClose = (element: HTMLDialogElement) => {
    element.dispatchEvent(new Event('cancel', { cancelable: false }));
    element.close();
  };
  const dialog = await openDesign(page);
  const name = dialog.getByLabel('Name', { exact: true });
  await name.fill('Harbor Guide');
  const guard = dialog.getByRole('alertdialog', { name: 'Close without saving?' });
  const keep = guard.getByRole('button', { name: 'Keep editing', exact: true });
  for (let round = 0; round < 2; round += 1) {
    await dialog.evaluate(forceClose);
    await expect(guard).toContainText(LOSS);
    await expect(keep).toBeFocused();
    expect(await dialog.evaluate((element: HTMLDialogElement) => element.open)).toBe(true);
    await expect(name).toHaveValue('Harbor Guide');
  }
  await guard.getByRole('button', { name: 'Close anyway', exact: true }).click();
  await expect(dialog).toHaveCount(0);

  // With nothing to lose the forced close is simply a close, and the page's buttons open the dialog again.
  await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
  await expect(dialog.getByLabel('Name', { exact: true })).toHaveValue('');
  await dialog.evaluate(forceClose);
  await expect(dialog).toHaveCount(0);
  await page.getByRole('main').getByRole('button', { name: 'Clone file', exact: true }).click();
  await expect(dialog.getByRole('heading', { name: 'Clone from an existing recording' })).toBeVisible();
});

test('an untouched dialog closes at once', async ({ page }) => {
  const dialog = await openDesign(page);
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(dialog).toHaveCount(0);
});

test('looking at another tab keeps the draft', async ({ page }) => {
  const dialog = await openDesign(page);
  // By placeholder: a label's text includes what its field holds, so the label stops matching once filled.
  const design = dialog.getByPlaceholder(/^Who is speaking/);
  await design.fill('Warm, steady harbor guide.');
  await dialog.getByRole('tab', { name: 'Clone file', exact: true }).click();
  await expect(dialog.getByRole('heading', { name: 'Clone from an existing recording' })).toBeVisible();
  await expect(design).toBeAttached();
  await expect(design).toBeHidden();
  await dialog.getByRole('tab', { name: 'Design', exact: true }).click();
  await expect(design).toBeVisible();
  await expect(design).toHaveValue('Warm, steady harbor guide.');
});

test('Back closes the dialog and stays in the Studio, and asks first when there is a draft', async ({ page }) => {
  const dialog = await openDesign(page);
  const url = page.url();
  await page.evaluate(() => window.history.back());
  await expect(dialog).toHaveCount(0);
  expect(page.url()).toBe(url);
  await expect(page.getByRole('main')).toBeVisible();

  await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
  await dialog.getByLabel('Name', { exact: true }).fill('Harbor Guide');
  await page.evaluate(() => window.history.back());
  await expect(dialog.getByRole('alertdialog')).toContainText(LOSS);
  await expect(dialog.getByLabel('Name', { exact: true })).toHaveValue('Harbor Guide');
  expect(page.url()).toBe(url);

  // Still one Back away from closing, however often it was refused.
  await dialog.getByRole('alertdialog').getByRole('button', { name: 'Close anyway', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(page.url()).toBe(url);
  await expect(page.getByRole('main')).toBeVisible();
});

const layerDepth = (page: Page) =>
  page.evaluate(() => (window.history.state as { voicesLayers?: number } | null)?.voicesLayers ?? 0);

test('after a reload with the dialog open, one Back still closes the next dialog', async ({ page }) => {
  const dialog = await openDesign(page);
  const url = page.url();
  await expect.poll(() => layerDepth(page)).toBe(1);
  await page.reload(); // The reloaded page sits on the old dialog's history entry.
  await expect(page.getByRole('main')).toBeVisible();
  await expect(dialog).toHaveCount(0);
  await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
  await expect(dialog).toBeVisible();
  await page.evaluate(() => window.history.back());
  await expect(dialog).toHaveCount(0);
  expect(page.url()).toBe(url);
  await expect(page.getByRole('main')).toBeVisible();
});

test('Forward onto a closed dialog opens nothing, and one Back still closes the next dialog', async ({ page }) => {
  const dialog = await openDesign(page);
  const url = page.url();
  await expect.poll(() => layerDepth(page)).toBe(1);
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expect.poll(() => layerDepth(page)).toBe(0);
  await page.evaluate(() => window.history.forward());
  await page.waitForTimeout(150); // Long enough for the step forward to land and be undone.
  await expect.poll(() => layerDepth(page)).toBe(0);
  await expect(dialog).toHaveCount(0);

  await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
  await dialog.getByLabel('Name', { exact: true }).fill('Harbor Guide');
  await page.evaluate(() => window.history.back());
  await expect(dialog.getByRole('alertdialog')).toContainText(LOSS);
  await dialog.getByRole('alertdialog').getByRole('button', { name: 'Close anyway', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(page.url()).toBe(url);
  await expect(page.getByRole('main')).toBeVisible();
});

/** Counts the history entries the page adds and the moves through history it hears, from the first load on. */
async function watchHistory(page: Page) {
  await page.addInitScript(() => {
    const seen = { pushes: 0, pops: 0 };
    Object.assign(window, { __history: seen });
    const push = History.prototype.pushState;
    History.prototype.pushState = function (...args: Parameters<History['pushState']>) {
      seen.pushes += 1;
      return push.apply(this, args);
    };
    window.addEventListener('popstate', () => {
      seen.pops += 1;
    });
  });
}

const seenHistory = (page: Page) =>
  page.evaluate(() => ({
    ...(window as unknown as { __history: { pushes: number; pops: number } }).__history,
    length: window.history.length,
  }));

/** Presses Back once and waits for it to land and for the layers to settle on the entry of `depth`. */
async function pressBack(page: Page, depth: number) {
  const { pops } = await seenHistory(page);
  await page.evaluate(() => window.history.back());
  await expect.poll(async () => (await seenHistory(page)).pops).toBeGreaterThan(pops);
  await expect.poll(() => layerDepth(page)).toBe(depth);
}

test('Back pressed again and again with a draft keeps asking, stays in the Studio and adds no entry', async ({
  page,
}) => {
  // A refused Back that adds its entry again lets Chrome's own Back button skip the Studio's entries next time.
  await watchHistory(page);
  const dialog = await openDesign(page);
  const url = page.url();
  const name = dialog.getByPlaceholder('What you will call it');
  await name.fill('Harbor Guide');
  await expect.poll(() => layerDepth(page)).toBe(1);
  const before = await seenHistory(page);
  const guard = dialog.getByRole('alertdialog', { name: 'Close without saving?' });
  for (let press = 1; press <= 3; press += 1) {
    await pressBack(page, 1);
    await expect(guard).toContainText(LOSS);
    const after = await seenHistory(page);
    expect({ pushes: after.pushes, length: after.length }).toEqual({ pushes: before.pushes, length: before.length });
    expect(page.url()).toBe(url);
  }
  await expect(name).toHaveValue('Harbor Guide');
  await guard.getByRole('button', { name: 'Close anyway', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expect.poll(() => layerDepth(page)).toBe(0);
});

test('a Back pressed while the dialog steps back onto its entry still asks and keeps the entry', async ({ page }) => {
  const dialog = await openDesign(page);
  await dialog.getByPlaceholder('What you will call it').fill('Harbor Guide');
  await expect.poll(() => layerDepth(page)).toBe(1);
  // The second Back comes while the step forward after the first one's refusal is under way.
  await page.evaluate(async () => {
    window.history.back();
    await new Promise((resolve) => window.addEventListener('popstate', resolve, { once: true }));
    await new Promise((resolve) => setTimeout(resolve, 1));
    window.history.back();
  });
  await expect(dialog.getByRole('alertdialog')).toContainText(LOSS);
  await expect.poll(() => layerDepth(page)).toBe(1);
  await page.waitForTimeout(300); // Any further move through history would have landed by now.
  expect(await layerDepth(page)).toBe(1);
  await expect(dialog).toBeVisible();
});

test('a step the browser drops is taken again, so the dialog never stays open on the page entry', async ({ page }) => {
  await watchHistory(page);
  const dialog = await openDesign(page);
  await dialog.getByPlaceholder('What you will call it').fill('Harbor Guide');
  await expect.poll(() => layerDepth(page)).toBe(1);
  // As WebKit does when the person's own Back comes in the same instant: the page's step never happens.
  await page.evaluate(() => {
    const go = History.prototype.go;
    let dropped = false;
    History.prototype.go = function (delta?: number) {
      if (!dropped) {
        dropped = true;
        return;
      }
      go.call(this, delta);
    };
  });
  await pressBack(page, 0);
  await expect(dialog.getByRole('alertdialog')).toContainText(LOSS);
  await expect.poll(() => layerDepth(page), { timeout: 3000 }).toBe(1);
  await dialog.getByRole('alertdialog').getByRole('button', { name: 'Keep editing', exact: true }).click();
  await pressBack(page, 1);
  await expect(dialog.getByRole('alertdialog')).toContainText(LOSS);
  await expect(dialog).toBeVisible();
});

test('a dialog whose Back answer fails stays open on its own entry, and Back still reaches it', async ({ page }) => {
  await watchHistory(page);
  await page.goto(baseUrl);
  // Playing a reference makes the page's player; closing the dialog stops it, which here fails.
  await page
    .getByRole('button', { name: /^Listen to / })
    .first()
    .click();
  await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Build a new voice' });
  await expect(dialog).toBeVisible();
  await expect.poll(() => layerDepth(page)).toBe(1);
  const failing = (fail: boolean) =>
    page.evaluate((on) => {
      const media = HTMLMediaElement.prototype as HTMLMediaElement & { realPause?: () => void };
      media.realPause ??= media.pause;
      media.pause = on
        ? () => {
            throw new Error('Synthetic player failure.');
          }
        : media.realPause;
    }, fail);
  await failing(true);
  await pressBack(page, 1);
  await expect(dialog).toBeVisible();
  await failing(false);
  await pressBack(page, 0);
  await expect(dialog).toHaveCount(0);
  await expect(page.getByRole('main')).toBeVisible();
});

test('a dialog that hands over to the Details drawer leaves Back closing the drawer', async ({ page }) => {
  const dialog = await openDesign(page);
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await page.getByRole('button', { name: 'Details', exact: true }).click();
  const drawer = page.locator('.inspector-shell');
  await expect(drawer).toHaveClass(/is-open/);
  await expect.poll(() => layerDepth(page)).toBe(1);
  await page.evaluate(() => window.history.back());
  await expect(drawer).not.toHaveClass(/is-open/);
  await expect(page.getByRole('main')).toBeVisible();
  await expect.poll(() => layerDepth(page)).toBe(0);
});

test('Back closes the Details drawer', async ({ page }) => {
  await page.goto(baseUrl);
  await page.getByRole('button', { name: 'Details', exact: true }).click();
  const drawer = page.locator('.inspector-shell');
  await expect(drawer).toHaveClass(/is-open/);
  await page.evaluate(() => window.history.back());
  await expect(drawer).not.toHaveClass(/is-open/);
  await expect(page.getByRole('main')).toBeVisible();
});

test('a lost connection is said inside the open dialog, and the design still finishes', async ({ page }) => {
  const watching = (url: URL) => url.pathname === '/api/jobs' && url.searchParams.has('watch');
  const dialog = await openDesign(page);
  await dialog.getByLabel('Name', { exact: true }).fill('Tunnel Guide');
  await dialog.getByLabel('Voice design').fill('Calm guide for a long tunnel.');
  await dialog.getByLabel('Reference text').fill('Keep your lights on until the far portal.');
  await page.route(watching, (route) =>
    route.fulfill({ status: 502, contentType: 'text/html', body: '<html><body><h1>502</h1></body></html>' }),
  );
  await dialog.getByRole('button', { name: 'Create voice', exact: true }).click();
  const banner = page.locator('.connection-banner');
  await expect(banner).toHaveCount(1);
  await expect(dialog.locator('.connection-banner')).toContainText('Studio connection lost.');
  await page.unroute(watching);
  await expect(page.getByRole('main').getByRole('heading', { name: 'Tunnel Guide', exact: true })).toBeVisible();
  await expect(banner).toHaveCount(0);
});
