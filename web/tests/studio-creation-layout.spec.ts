import path from 'node:path';
import { expect, type Locator, type Page, test } from '@playwright/test';

import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
const screenshotDir = process.env.PLAYWRIGHT_SCREENSHOT_DIR;
if (!baseUrl || !screenshotDir) {
  throw new Error('PLAYWRIGHT_BASE_URL and PLAYWRIGHT_SCREENSHOT_DIR are required.');
}

type Tab = 'Design' | 'Clone file' | 'Record live';
const PHONE = { width: 390, height: 844 };

async function openOn(page: Page, tab: Tab) {
  await page.goto(baseUrl as string);
  await page.getByRole('main').getByRole('button', { name: tab, exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Build a new voice' });
  await expect(dialog).toBeVisible();
  return dialog;
}

/** Controls shorter than a finger needs, or sticking out sideways, in what the dialog shows now. */
function misfits(dialog: Locator) {
  return dialog.evaluate((element) => {
    const edge = element.getBoundingClientRect();
    const found: string[] = [];
    const controls = element.querySelectorAll<HTMLElement>(
      'button, select, input:not([type="checkbox"], [type="radio"]), summary, label.checkbox-row, a',
    );
    for (const control of controls) {
      const box = control.getBoundingClientRect();
      if (box.width === 0 && box.height === 0) continue;
      const name = `${control.tagName.toLowerCase()} "${(control.textContent ?? '').trim().slice(0, 24)}"`;
      if (box.height < 44) found.push(`${name} is ${box.height}px tall`);
      if (box.left < edge.left - 0.5 || box.right > edge.right + 0.5) found.push(`${name} sticks out`);
    }
    for (const scroller of [element, ...element.querySelectorAll<HTMLElement>('.creation-rail, .creation-main')]) {
      if (scroller.scrollWidth > scroller.clientWidth + 1) found.push(`${scroller.className} scrolls sideways`);
    }
    return found;
  });
}

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

test('on a phone every control in the dialog is at least 44 px tall and nothing sticks out', async ({ page }) => {
  await page.setViewportSize(PHONE);
  const dialog = await openOn(page, 'Design');
  // A summary shows its disclosure triangle only while it is a list item.
  const summary = dialog.locator('summary').first();
  expect(await summary.evaluate((element) => getComputedStyle(element).display)).toBe('list-item');
  await summary.click();
  expect(await misfits(dialog)).toEqual([]);
  await page.screenshot({ path: path.join(screenshotDir, 'creation-phone.png') });
  for (const tab of ['Clone file', 'Record live'] as const) {
    await dialog.getByRole('tab', { name: tab, exact: true }).click();
    expect(await misfits(dialog), tab).toEqual([]);
  }

  await dialog.getByRole('tabpanel').getByLabel('Name', { exact: true }).fill('Harbor Guide');
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  const guard = dialog.getByRole('alertdialog');
  await expect(guard).toBeInViewport();
  expect(await misfits(dialog)).toEqual([]);
  await page.screenshot({ path: path.join(screenshotDir, 'creation-phone-guard.png') });
});

for (const viewport of [{ width: 1280, height: 820 }, PHONE]) {
  test(`at ${viewport.width}x${viewport.height} the question moves nothing under it, so Stop stays in reach`, async ({
    page,
  }) => {
    await page.setViewportSize(viewport);
    const dialog = await openOn(page, 'Record live');
    await dialog.getByLabel('Capture mode').selectOption('free');
    await dialog.getByRole('button', { name: 'Start recording', exact: true }).click();
    const stop = dialog.getByRole('button', { name: 'Stop', exact: true });
    await stop.scrollIntoViewIfNeeded();
    await expect(stop).toBeInViewport({ ratio: 1 });
    const before = await stop.boundingBox();
    await page.keyboard.press('Escape');
    await expect(dialog.getByRole('alertdialog')).toBeInViewport();
    await expect(stop).toBeInViewport({ ratio: 1 });
    expect((await stop.boundingBox())?.y).toBeCloseTo(before?.y ?? Number.NaN, 0);
    await page.screenshot({ path: path.join(screenshotDir, `creation-question-${viewport.width}.png`) });
    await stop.click();
    await expect(dialog.getByRole('alertdialog')).toContainText('Closing now loses the take you recorded.');
  });
}

test('on a phone Close stays in reach however far the form scrolls, beside the title', async ({ page }) => {
  await page.setViewportSize(PHONE);
  const dialog = await openOn(page, 'Design');
  await dialog.getByText('Prompt-pack batch design').click();
  await dialog.locator('.creation-main').evaluate((element) => {
    element.scrollTop = element.scrollHeight;
  });
  const close = dialog.getByRole('button', { name: 'Close', exact: true });
  await expect(close).toBeInViewport({ ratio: 1 });
  const [closeBox, titleBox] = await Promise.all([
    close.boundingBox(),
    dialog.getByRole('heading', { name: 'Build a new voice' }).boundingBox(),
  ]);
  if (!closeBox || !titleBox) throw new Error('Close and the title must have visible geometry.');
  expect(titleBox.x + titleBox.width).toBeLessThanOrEqual(closeBox.x);
  expect(Math.abs(closeBox.y + closeBox.height / 2 - (titleBox.y + titleBox.height / 2))).toBeLessThan(6);
  await page.screenshot({ path: path.join(screenshotDir, 'creation-phone-scrolled.png') });
  await close.click();
  await expect(dialog).toHaveCount(0);
});

test('on a phone the three tabs make an even row', async ({ page }) => {
  await page.setViewportSize(PHONE);
  const dialog = await openOn(page, 'Design');
  const boxes = await dialog.getByRole('tab').evaluateAll((tabs) => tabs.map((tab) => tab.getBoundingClientRect()));
  expect(boxes).toHaveLength(3);
  for (const box of boxes) {
    expect(box.top).toBeCloseTo(boxes[0].top, 0);
    expect(box.height).toBeCloseTo(boxes[0].height, 0);
  }
});

test('ticks and the file button take the palette, and a disabled select looks disabled', async ({ page }) => {
  const dialog = await openOn(page, 'Clone file');
  const look = await dialog.evaluate((element) => {
    const probe = document.createElement('span');
    probe.style.color = 'var(--accent)';
    probe.style.backgroundColor = 'var(--panel-2)';
    element.append(probe);
    const palette = getComputedStyle(probe);
    const file = getComputedStyle(element.querySelector('input[type="file"]') as Element, '::file-selector-button');
    const tick = getComputedStyle(element.querySelector('input[type="checkbox"]') as Element);
    const seen = {
      accent: palette.color,
      panel: palette.backgroundColor,
      tick: tick.accentColor,
      fileButton: file.backgroundColor,
      fileText: file.color,
    };
    probe.remove();
    return seen;
  });
  expect(look.tick).toBe(look.accent);
  expect(look.fileButton).toBe(look.panel);
  expect(look.fileText).toBe(await dialog.evaluate((element) => getComputedStyle(element).color));

  await dialog.getByRole('tab', { name: 'Record live', exact: true }).click();
  const language = dialog.getByRole('tabpanel', { name: 'Record live' }).getByRole('combobox').first();
  const opacity = () => language.evaluate((element) => Number(getComputedStyle(element).opacity));
  expect(await opacity()).toBe(1);
  await dialog.getByRole('button', { name: 'Start recording', exact: true }).click();
  await expect(language).toBeDisabled();
  expect(await opacity()).toBeLessThan(0.6);
});
