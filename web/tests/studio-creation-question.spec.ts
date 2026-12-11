import { expect, type Locator, type Page, test } from '@playwright/test';

import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;
if (!baseUrl) {
  throw new Error('PLAYWRIGHT_BASE_URL is required.');
}

type Tab = 'Design' | 'Clone file' | 'Record live';

async function openOn(page: Page, tab: Tab) {
  await page.goto(baseUrl as string);
  await page.getByRole('main').getByRole('button', { name: tab, exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Build a new voice' });
  await expect(dialog).toBeVisible();
  return dialog;
}

const question = (dialog: Locator) => dialog.getByRole('alertdialog', { name: 'Close without saving?' });
const panel = (dialog: Locator, tab: Tab) => dialog.getByRole('tabpanel', { name: tab, exact: true });
const guidedScript = (dialog: Locator) => dialog.getByRole('textbox', { name: 'Guided script', exact: true });

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

// Each way of asking to close, in turn: the Close button, Escape and Back.
const asks = [
  (dialog: Locator) => dialog.getByRole('button', { name: 'Close', exact: true }).click(),
  (dialog: Locator) => dialog.page().keyboard.press('Escape'),
  (dialog: Locator) => dialog.page().evaluate(() => window.history.back()),
];

const drafts: Array<{ tab: Tab; field: string; type: (form: Locator) => Promise<void>; loss: string }> = [
  {
    tab: 'Design',
    field: 'Name',
    type: (form) => form.getByPlaceholder('What you will call it').fill('Harbor'),
    loss: 'the name you typed in Design',
  },
  {
    tab: 'Design',
    field: 'Name, reference text and voice id',
    type: async (form) => {
      await form.getByPlaceholder('What you will call it').fill('Harbor');
      await form.getByPlaceholder(/^A typical line/).fill('Pier four.');
      await form.getByPlaceholder('Auto from name').fill('harbor');
    },
    loss: 'the name, reference text and voice id you typed in Design',
  },
  {
    tab: 'Design',
    field: 'Voice design',
    type: async (form) => {
      await form.getByPlaceholder('What you will call it').fill('Harbor');
      await form.getByPlaceholder(/^Who is speaking/).fill('Warm, steady harbor guide.');
    },
    loss: 'the voice you were describing',
  },
  {
    tab: 'Clone file',
    field: 'Name',
    type: (form) => form.getByLabel('Name', { exact: true }).fill('Harbor'),
    loss: 'the name you typed in Clone file',
  },
  {
    tab: 'Clone file',
    field: 'Voice id',
    type: (form) => form.getByLabel('Voice id', { exact: true }).fill('harbor'),
    loss: 'the voice id you typed in Clone file',
  },
  {
    tab: 'Clone file',
    field: 'Transcript, with no audio chosen',
    type: (form) => form.getByPlaceholder('Leave blank to run local STT first.').fill('Hello there.'),
    loss: 'the transcript you typed in Clone file',
  },
  {
    tab: 'Record live',
    field: 'Name',
    type: (form) => form.getByLabel('Name', { exact: true }).fill('Harbor'),
    loss: 'the name you typed in Record live',
  },
  {
    tab: 'Record live',
    field: 'Voice id',
    type: (form) => form.getByLabel('Voice id', { exact: true }).fill('harbor'),
    loss: 'the voice id you typed in Record live',
  },
  {
    tab: 'Record live',
    field: 'a custom guided script',
    type: async (form) => {
      await form.getByLabel('Custom', { exact: true }).check();
      await guidedScript(form).fill('A line of my own, read slowly.');
    },
    loss: 'the guided script you typed in Record live',
  },
  {
    tab: 'Design',
    field: 'Shared text',
    type: async (form) => {
      await form.getByText('Prompt-pack batch design').click();
      await form.getByPlaceholder('For rows without their own text').fill('A shared line.');
    },
    loss: 'the shared text you typed for the prompt pack',
  },
];

drafts.forEach(({ tab, field, type, loss }, index) => {
  test(`${field} typed on ${tab} asks before closing and says what it would lose`, async ({ page }) => {
    const dialog = await openOn(page, tab);
    await type(panel(dialog, tab));
    await asks[index % asks.length](dialog);
    await expect(question(dialog).locator('p')).toHaveText(`Closing now loses ${loss}.`);
    await question(dialog).getByRole('button', { name: 'Close anyway', exact: true }).click();
    await expect(dialog).toHaveCount(0);
  });
});

test("ticking Custom without changing the language's own script loses nothing", async ({ page }) => {
  const dialog = await openOn(page, 'Record live');
  await dialog.getByLabel('Custom', { exact: true }).check();
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(dialog).toHaveCount(0);
});

test('ticking Custom and then changing the language, with nothing typed, closes at once', async ({ page }) => {
  const dialog = await openOn(page, 'Record live');
  await dialog.getByLabel('Custom', { exact: true }).check();
  await dialog.getByLabel('Language').selectOption('Italian');
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(dialog).toHaveCount(0);
});

test('an untouched custom script follows the language', async ({ page }) => {
  const { guided_scripts: scripts } = (await (await page.request.get(`${baseUrl}/api/ui-config`)).json()) as {
    guided_scripts: Record<string, string>;
  };
  const dialog = await openOn(page, 'Record live');
  await dialog.getByLabel('Custom', { exact: true }).check();
  await dialog.getByLabel('Language').selectOption('Italian');
  await expect(guidedScript(dialog)).toHaveValue(scripts.Italian ?? 'missing Italian script');
});

test('an edited custom script stays when the language changes, and closing asks', async ({ page }) => {
  const dialog = await openOn(page, 'Record live');
  await dialog.getByLabel('Custom', { exact: true }).check();
  await guidedScript(dialog).fill('A line of my own, read slowly.');
  await dialog.getByLabel('Language').selectOption('Italian');
  await expect(guidedScript(dialog)).toHaveValue('A line of my own, read slowly.');
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(question(dialog).locator('p')).toHaveText(
    'Closing now loses the guided script you typed in Record live.',
  );
});

test('drafts on several tabs are each named', async ({ page }) => {
  const dialog = await openOn(page, 'Design');
  await dialog.getByPlaceholder('What you will call it').fill('Harbor Guide');
  await dialog.getByRole('tab', { name: 'Clone file', exact: true }).click();
  await panel(dialog, 'Clone file').getByPlaceholder('Leave blank to run local STT first.').fill('Hello there.');
  await dialog.getByRole('tab', { name: 'Record live', exact: true }).click();
  await panel(dialog, 'Record live').getByLabel('Name', { exact: true }).fill('Harbor');
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(question(dialog).locator('p')).toHaveText(
    'Closing now loses the name you typed in Design, the transcript you typed in Clone file and the name you typed in Record live.',
  );
});

test('the question shows its title and is named by it', async ({ page }) => {
  const dialog = await openOn(page, 'Design');
  await dialog.getByPlaceholder('What you will call it').fill('Harbor Guide');
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  const title = question(dialog).getByRole('heading', { name: 'Close without saving?', exact: true });
  await expect(title).toBeVisible();
  expect(await question(dialog).getAttribute('aria-labelledby')).toBe(await title.getAttribute('id'));
});

test('the question keeps saying what would be lost while it shows', async ({ page }) => {
  const dialog = await openOn(page, 'Record live');
  await dialog.getByLabel('Capture mode').selectOption('free');
  await dialog.getByRole('button', { name: 'Start recording', exact: true }).click();
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(question(dialog).locator('p')).toHaveText('Closing now loses the take you are recording.');
  await dialog.getByRole('button', { name: 'Stop', exact: true }).click();
  await expect(question(dialog).locator('p')).toHaveText('Closing now loses the take you recorded.');
  await expect(dialog.getByRole('button', { name: 'Save recording', exact: true })).toBeVisible();
  await expect(question(dialog).locator('p')).toHaveText('Closing now loses the take you recorded.');
});

test('once nothing would be lost the question goes and the dialog stays', async ({ page }) => {
  const dialog = await openOn(page, 'Clone file');
  const transcript = dialog.getByPlaceholder('Leave blank to run local STT first.');
  await transcript.fill('Hello there.');
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(question(dialog)).toBeVisible();
  await transcript.fill('');
  await expect(question(dialog)).toHaveCount(0);
  await expect(dialog).toBeVisible();
});

test('dismissing the question gives focus back to the field the person was typing in', async ({ page }) => {
  const dialog = await openOn(page, 'Design');
  const name = dialog.getByPlaceholder('What you will call it');
  await name.click();
  await page.keyboard.type('Harbor');
  const keep = question(dialog).getByRole('button', { name: 'Keep editing', exact: true });

  await page.keyboard.press('Escape');
  await expect(keep).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(name).toBeFocused();
  await page.keyboard.type(' Guide');
  await expect(name).toHaveValue('Harbor Guide');

  await page.evaluate(() => window.history.back());
  await expect(keep).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(name).toBeFocused();
  await page.keyboard.type(' Two');
  await expect(name).toHaveValue('Harbor Guide Two');
});

test('clicking Keep editing gives focus back to the field the person was typing in', async ({ page }) => {
  const dialog = await openOn(page, 'Clone file');
  const transcript = dialog.getByPlaceholder('Leave blank to run local STT first.');
  await transcript.click();
  await page.keyboard.type('Hello');
  await page.keyboard.press('Escape');
  await question(dialog).getByRole('button', { name: 'Keep editing', exact: true }).click();
  await expect(question(dialog)).toHaveCount(0);
  await expect(transcript).toBeFocused();
  await page.keyboard.type(' there.');
  await expect(transcript).toHaveValue('Hello there.');
});

test('closing gives focus back to the button that opened the dialog', async ({ page }) => {
  await page.goto(baseUrl);
  const opener = page.getByRole('main').getByRole('button', { name: 'Clone file', exact: true });
  await opener.focus();
  await page.keyboard.press('Enter');
  const dialog = page.getByRole('dialog', { name: 'Build a new voice' });
  await dialog.getByLabel('Name', { exact: true }).fill('Harbor');
  await page.evaluate(() => window.history.back());
  await question(dialog).getByRole('button', { name: 'Close anyway', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expect(opener).toBeFocused();
});

for (const tab of ['Clone file', 'Record live'] as const) {
  test(`opening on ${tab} puts focus on its tab`, async ({ page }) => {
    const dialog = await openOn(page, tab);
    const chosen = dialog.getByRole('tab', { name: tab, exact: true });
    await expect(chosen).toBeFocused();
    await expect(chosen).toHaveAttribute('aria-selected', 'true');
  });
}

test('the three ways are tabs, each with its panel, and the arrow keys move between them', async ({ page }) => {
  const dialog = await openOn(page, 'Design');
  await expect(dialog.getByRole('tablist').getByRole('tab')).toHaveText(['Design', 'Clone file', 'Record live']);
  const tab = (name: Tab) => dialog.getByRole('tab', { name, exact: true });
  const shows = async (name: Tab) => {
    await expect(tab(name)).toBeFocused();
    await expect(tab(name)).toHaveAttribute('aria-selected', 'true');
    await expect(dialog.getByRole('tab', { selected: true })).toHaveCount(1);
    await expect(panel(dialog, name)).toBeVisible();
    expect(await tab(name).getAttribute('aria-controls')).toBe(await panel(dialog, name).getAttribute('id'));
  };
  await shows('Design');
  await page.keyboard.press('ArrowDown');
  await shows('Clone file');
  await expect(dialog.getByRole('heading', { name: 'Clone from an existing recording' })).toBeVisible();
  await page.keyboard.press('End');
  await shows('Record live');
  await page.keyboard.press('ArrowRight');
  await shows('Design');
  await page.keyboard.press('ArrowLeft');
  await shows('Record live');
  await page.keyboard.press('Home');
  await shows('Design');
  // Only the chosen tab is a Tab stop; the next one is in the form.
  await page.keyboard.press('Tab');
  await expect(dialog.getByRole('tab').and(page.locator(':focus'))).toHaveCount(0);
});

test('clicking the tab already shown keeps a playing take playing', async ({ page }) => {
  const dialog = await openOn(page, 'Record live');
  await dialog.getByLabel('Capture mode').selectOption('free');
  await dialog.getByRole('button', { name: 'Start recording', exact: true }).click();
  await dialog.getByRole('button', { name: 'Stop', exact: true }).click();
  await dialog.getByRole('button', { name: 'Play take', exact: true }).click();
  const player = page.locator('[data-audio-status]');
  await expect(player).toHaveAttribute('data-audio-status', 'playing');
  await dialog.getByRole('tab', { name: 'Record live', exact: true }).click();
  await page.waitForTimeout(200);
  await expect(player).toHaveAttribute('data-audio-status', 'playing');
  await dialog.getByRole('tab', { name: 'Design', exact: true }).click();
  await expect(player).toHaveAttribute('data-audio-status', 'idle');
});
