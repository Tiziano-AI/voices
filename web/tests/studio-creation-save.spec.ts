import path from 'node:path';
import { expect, type Locator, type Page, test } from '@playwright/test';

import { fakeAudioFilePayload, installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
const screenshotDir = process.env.PLAYWRIGHT_SCREENSHOT_DIR;
if (!baseUrl || !screenshotDir) {
  throw new Error('PLAYWRIGHT_BASE_URL and PLAYWRIGHT_SCREENSHOT_DIR are required.');
}

type Tab = 'Design' | 'Clone file' | 'Record live';

async function openOn(page: Page, tab: Tab) {
  await page.goto(baseUrl as string);
  await page.getByRole('main').getByRole('button', { name: tab, exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Build a new voice' });
  await expect(dialog).toBeVisible();
  return dialog;
}

// Hidden too: a tab's panel keeps its form while another tab is shown.
const panel = (dialog: Locator, tab: Tab) =>
  dialog.getByRole('tabpanel', { name: tab, exact: true, includeHidden: true });
const confirmation = (dialog: Locator) => dialog.locator('.creation-saved');
// The library behind the dialog: the voice it shows as chosen.
const selectedVoice = (page: Page) => page.locator('.voice-row.is-selected .voice-row-title');

/** Reviews a file on the Clone file tab under `name` and saves it. */
async function saveClone(dialog: Locator, name: string) {
  await dialog.getByRole('tab', { name: 'Clone file', exact: true }).click();
  const form = panel(dialog, 'Clone file');
  await form.getByLabel('Audio file').setInputFiles(fakeAudioFilePayload('source.wav'));
  await form.getByLabel('Name', { exact: true }).fill(name);
  await form.getByRole('button', { name: 'Review transcript', exact: true }).click();
  await form.getByRole('button', { name: 'Save clone', exact: true }).click();
}

/** Fills the single-voice design form, ready for Create voice. */
async function describe(dialog: Locator, name: string) {
  const form = panel(dialog, 'Design');
  await form.getByPlaceholder('What you will call it').fill(name);
  await form.getByPlaceholder(/^Who is speaking/).fill('Calm ferry announcer, unhurried and warm.');
  await form.getByPlaceholder(/^A typical line/).fill('The ferry to the island leaves from pier four.');
}

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

for (const [label, viewport] of [
  ['desktop', { width: 1440, height: 900 }],
  ['phone', { width: 390, height: 844 }],
] as const) {
  test(`on ${label}, saving a clone keeps the drafts on the other tabs and says what is still here`, async ({
    page,
    browserName,
  }) => {
    await page.setViewportSize(viewport);
    const dialog = await openOn(page, 'Design');
    const description = panel(dialog, 'Design').getByPlaceholder(/^Who is speaking/);
    await description.fill('Warm, steady harbor guide.');
    await dialog.getByRole('tab', { name: 'Record live', exact: true }).click();
    const recordName = panel(dialog, 'Record live').getByLabel('Name', { exact: true });
    await recordName.fill('Harbor');

    await saveClone(dialog, 'Ferry Guide');

    await expect(confirmation(dialog)).toHaveText(
      'Saved "Ferry Guide". Still here: the voice you were describing and the name you typed in Record live.',
    );
    await expect(confirmation(dialog)).toHaveAttribute('role', 'status');
    await expect(confirmation(dialog)).toBeInViewport();
    await expect(dialog.getByRole('tab', { name: 'Clone file', exact: true })).toHaveAttribute('aria-selected', 'true');
    // The saved form starts afresh, so it no longer counts as unsaved; the other drafts are as they were.
    const clone = panel(dialog, 'Clone file');
    await expect(clone.getByLabel('Audio file')).toHaveValue('');
    await expect(clone.getByLabel('Name', { exact: true })).toHaveValue('');
    await expect(clone.getByRole('button', { name: 'Save clone', exact: true })).toHaveCount(0);
    await expect(description).toHaveValue('Warm, steady harbor guide.');
    await expect(recordName).toHaveValue('Harbor');
    await expect(selectedVoice(page)).toHaveText('Ferry Guide');
    await page.screenshot({ path: path.join(screenshotDir, `creation-saved-${label}-${browserName}.png`) });

    await dialog.getByRole('button', { name: 'Close', exact: true }).click();
    await expect(dialog.getByRole('alertdialog').locator('p')).toHaveText(
      'Closing now loses the voice you were describing and the name you typed in Record live.',
    );
  });
}

test('saving a recording keeps the Clone file draft and starts Record live afresh', async ({ page }) => {
  const dialog = await openOn(page, 'Clone file');
  const transcript = panel(dialog, 'Clone file').getByPlaceholder('Leave blank to run local STT first.');
  await transcript.fill('Hello there.');
  await dialog.getByRole('tab', { name: 'Record live', exact: true }).click();
  const record = panel(dialog, 'Record live');
  await record.getByLabel('Name', { exact: true }).fill('Deck Voice');
  await record.getByLabel('Capture mode').selectOption('free');
  await record.getByRole('button', { name: 'Start recording', exact: true }).click();
  await record.getByRole('button', { name: 'Stop', exact: true }).click();
  await record.getByRole('button', { name: 'Save recording', exact: true }).click();

  await expect(confirmation(dialog)).toHaveText(
    'Saved "Deck Voice". Still here: the transcript you typed in Clone file.',
  );
  await expect(record.getByRole('button', { name: 'Start recording', exact: true })).toBeEnabled();
  await expect(record.getByLabel('Name', { exact: true })).toHaveValue('');
  await expect(transcript).toHaveValue('Hello there.');
  await expect(selectedVoice(page)).toHaveText('Deck Voice');
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(dialog.getByRole('alertdialog').locator('p')).toHaveText(
    'Closing now loses the transcript you typed in Clone file.',
  );
});

test('with nothing else unsaved, saving a clone closes the dialog and shows the voice', async ({ page }) => {
  const dialog = await openOn(page, 'Clone file');
  await saveClone(dialog, 'Ferry Guide');
  await expect(dialog).toHaveCount(0);
  await expect(selectedVoice(page)).toHaveText('Ferry Guide');
});

test('a voice designed beside a loaded prompt pack keeps the pack and clears the design form', async ({ page }) => {
  const dialog = await openOn(page, 'Design');
  const form = panel(dialog, 'Design');
  await form.getByText('Prompt-pack batch design').click();
  const shared = form.getByPlaceholder('For rows without their own text');
  await shared.fill('A shared line.');
  await describe(dialog, 'Pier Voice');
  await form.getByRole('button', { name: 'Create voice', exact: true }).click();

  await expect(confirmation(dialog)).toHaveText(
    'Saved "Pier Voice". Still here: the shared text you typed for the prompt pack.',
  );
  await expect(form.getByPlaceholder('What you will call it')).toHaveValue('');
  await expect(form.getByPlaceholder(/^Who is speaking/)).toHaveValue('');
  await expect(shared).toHaveValue('A shared line.');
  await expect(selectedVoice(page)).toHaveText('Pier Voice');
  // The Create button went with the form; focus stays in the dialog, on its tab.
  await expect(dialog.getByRole('tab', { name: 'Design', exact: true })).toBeFocused();

  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(dialog.getByRole('alertdialog').locator('p')).toHaveText(
    'Closing now loses the shared text you typed for the prompt pack.',
  );
});

test('a design that finishes while another tab is being typed in keeps the dialog and the typing', async ({ page }) => {
  let release: () => void = () => {};
  const released = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route('**/api/jobs/design', async (route) => {
    await released;
    await route.continue();
  });
  const dialog = await openOn(page, 'Design');
  await describe(dialog, 'Harbor Voice');
  await panel(dialog, 'Design').getByRole('button', { name: 'Create voice', exact: true }).click();
  await dialog.getByRole('tab', { name: 'Clone file', exact: true }).click();
  const transcript = panel(dialog, 'Clone file').getByPlaceholder('Leave blank to run local STT first.');
  await transcript.click();
  await page.keyboard.type('Hello');

  release();
  await expect(confirmation(dialog)).toHaveText(
    'Saved "Harbor Voice". Still here: the transcript you typed in Clone file.',
  );
  await expect(dialog.getByRole('tab', { name: 'Clone file', exact: true })).toHaveAttribute('aria-selected', 'true');
  await expect(transcript).toBeFocused();
  await page.keyboard.type(' there.');
  await expect(transcript).toHaveValue('Hello there.');
  await expect(panel(dialog, 'Design').getByPlaceholder('What you will call it')).toHaveValue('');
  await expect(selectedVoice(page)).toHaveText('Harbor Voice');

  // Moving on to another tab retires the word that a voice was saved.
  await dialog.getByRole('tab', { name: 'Design', exact: true }).click();
  await expect(confirmation(dialog)).toHaveCount(0);
});

test('on a phone, a design saved behind a scrolled form marks its tab and leaves the field being typed in where it is', async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 664 });
  let release: () => void = () => {};
  const released = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route('**/api/jobs/design', async (route) => {
    await released;
    await route.continue();
  });
  const dialog = await openOn(page, 'Design');
  await describe(dialog, 'Harbor Voice');
  await panel(dialog, 'Design').getByRole('button', { name: 'Create voice', exact: true }).click();
  await dialog.getByRole('tab', { name: 'Clone file', exact: true }).click();
  const transcript = panel(dialog, 'Clone file').getByPlaceholder('Leave blank to run local STT first.');
  await transcript.click();
  await transcript.evaluate((field) => field.scrollIntoView({ block: 'start' }));
  await page.keyboard.type('Hello');
  const before = (await transcript.boundingBox())?.y;

  release();
  const designTab = dialog.getByRole('tab', { name: 'Design', exact: true });
  await expect(designTab.locator('.creation-tab-saved')).toBeVisible();
  await expect(confirmation(dialog)).toHaveText(
    'Saved "Harbor Voice". Still here: the transcript you typed in Clone file.',
  );
  expect(Math.abs(((await transcript.boundingBox())?.y ?? 0) - (before ?? 0))).toBeLessThan(1);
  await expect(confirmation(dialog)).not.toBeInViewport();
  await page.keyboard.type(' there.');
  await expect(transcript).toHaveValue('Hello there.');

  await designTab.click();
  await expect(designTab.locator('.creation-tab-saved')).toHaveCount(0);
});
