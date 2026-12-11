import { expect, type Locator, type Page, test } from '@playwright/test';

import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;

if (!baseUrl) {
  throw new Error('PLAYWRIGHT_BASE_URL is required.');
}

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

function packFile(name: string, lines: string[]) {
  return { name, mimeType: 'application/octet-stream', buffer: Buffer.from(`${lines.join('\n')}\n`, 'utf-8') };
}

const PILOT_ROW =
  '{"id":"harbour_pilot","instruct":"A harbour pilot talking a captain through the channel at dawn.","text":"Keep her on the red buoys until the bend.","language":"Italian"}';
const SAVED_ROW =
  '{"id":"noir_narrator","instruct":"A night porter telling a late guest where the lift is.","text":"The lift is past the stairs."}';

async function openBatch(page: Page): Promise<{ dialog: Locator; batch: Locator; status: Locator }> {
  await page.goto(baseUrl ?? '');
  await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByText('Prompt-pack batch design').click();
  const batch = dialog.locator('details');
  // The run's outcome; a running run's own notice (`.job-notice`) is a status too.
  return { dialog, batch, status: batch.locator('[role="status"]:not(.job-notice)') };
}

test('prompt-pack dry run previews each row beside the controls, then the real run creates', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  const { dialog, batch, status } = await openBatch(page);
  await dialog
    .getByLabel('Prompt pack')
    .setInputFiles(
      packFile('preview.jsonl', [
        PILOT_ROW,
        '{"id":"night_porter","instruct":"A night porter telling a late guest where the lift is."}',
      ]),
    );
  await expect(dialog.getByLabel('Dry run')).toBeChecked();
  await dialog.getByRole('button', { name: 'Preview prompt pack', exact: true }).click();

  await expect(status).toHaveText(
    'Previewed 2 voices; nothing was saved. 1 would be designed. 1 would fail without stopping the others: 1 has no reference text.',
  );
  const pilot = batch.getByRole('article').filter({ hasText: 'harbour_pilot' });
  await expect(pilot.getByText('A harbour pilot talking a captain through the channel at dawn.')).toBeVisible();
  await expect(pilot.getByText('Keep her on the red buoys until the bend.')).toBeVisible();
  await expect(pilot.getByText('Italian', { exact: true })).toBeVisible();
  const porter = batch.getByRole('article').filter({ hasText: 'night_porter' });
  await expect(porter.getByText('A night porter telling a late guest where the lift is.')).toBeVisible();
  await expect(porter.getByText('English', { exact: true })).toBeVisible();
  const missing = porter.getByText('Missing: add "text" to this row or fill Shared text.');
  await expect(missing).toBeVisible();

  await dialog.locator('.creation-main').hover();
  await page.mouse.wheel(0, -5000);
  await expect(dialog.getByRole('button', { name: 'Close', exact: true })).toBeInViewport();
  await expect(missing).not.toBeInViewport();
  await page.mouse.wheel(0, 5000);
  await expect(missing).toBeInViewport();

  await dialog
    .getByLabel('Prompt pack')
    .setInputFiles(
      packFile('pack.jsonl', [
        '{"id":"batch_voice","name":"Batch Voice","instruct":"Warm narrator with crisp diction and measured documentary pace.","text":"Hello from batch."}',
      ]),
    );
  await expect(batch.getByRole('article')).toHaveCount(0);
  await expect(status).toBeEmpty();

  await dialog.getByLabel('Dry run').uncheck();
  await dialog.getByRole('button', { name: 'Design and save voices', exact: true }).click();
  await expect(status).toHaveText('Designed and saved 1 voice to the library.');
  await expect(batch.getByRole('article').filter({ hasText: 'batch_voice' })).toBeVisible();
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(dialog).toHaveCount(0); // Designed and saved: nothing left to ask about.
  await expect(
    page.getByRole('list', { name: 'Saved voices' }).getByRole('button', { name: 'Select Batch Voice (batch_voice)' }),
  ).toBeVisible();
});

test('every batch input clears a shown outcome', async ({ page }) => {
  const { dialog, batch, status } = await openBatch(page);
  const pack = dialog.getByLabel('Prompt pack');
  await pack.setInputFiles(packFile('first.jsonl', [PILOT_ROW]));
  const changes: Array<[string, () => Promise<void>]> = [
    ['pack', () => pack.setInputFiles(packFile('second.jsonl', [PILOT_ROW]))],
    ['language', () => dialog.getByLabel('Language for rows without their own').selectOption('French')],
    ['shared text', () => dialog.getByLabel('Shared text').fill('Mind the gap.')],
    ['overwrite', () => dialog.getByLabel('Overwrite matches').check()],
    ['dry run', () => dialog.getByLabel('Dry run').uncheck()],
  ];
  for (const [name, change] of changes) {
    await dialog.getByRole('button', { name: 'Preview prompt pack', exact: true }).click();
    await expect(status, `preview before changing ${name}`).toContainText('Previewed 1 voice');
    await expect(batch.getByRole('article')).toHaveCount(1);
    await change();
    await expect(status, `outcome after changing ${name}`).toBeEmpty();
    await expect(batch.getByRole('article')).toHaveCount(0);
  }
  await expect(dialog.getByRole('button', { name: 'Design and save voices', exact: true })).toBeVisible();
});

test('the batch preview says which ids are saved already and what Overwrite matches would do', async ({ page }) => {
  const { dialog, batch, status } = await openBatch(page);
  await dialog.getByLabel('Prompt pack').setInputFiles(packFile('existing.jsonl', [PILOT_ROW, SAVED_ROW]));
  const saved = batch.getByRole('article').filter({ hasText: 'noir_narrator' });
  const pilot = batch.getByRole('article').filter({ hasText: 'harbour_pilot' });

  await dialog.getByRole('button', { name: 'Preview prompt pack', exact: true }).click();
  await expect(status).toHaveText(
    'Previewed 2 voices; nothing was saved. 1 would be designed. 1 would fail without stopping the others: 1 already exists.',
  );
  await expect(saved.locator('.batch-row-save')).toHaveText(
    'Already in the library: a real run fails this row. Tick "Overwrite matches" to replace it, or change its id.',
  );
  await expect(pilot.locator('.batch-row-save')).toHaveCount(0);

  await dialog.getByLabel('Overwrite matches').check();
  await dialog.getByRole('button', { name: 'Preview prompt pack', exact: true }).click();
  await expect(status).toHaveText(
    'Previewed 2 voices; nothing was saved. 2 would be designed, 1 of them replacing a saved voice.',
  );
  await expect(saved.locator('.batch-row-save')).toHaveText('Replaces the saved voice with this id.');

  await dialog.getByLabel('Overwrite matches').uncheck();
  await dialog.getByLabel('Prompt pack').setInputFiles(packFile('only-existing.jsonl', [SAVED_ROW]));
  await dialog.getByLabel('Dry run').uncheck();
  await dialog.getByRole('button', { name: 'Design and save voices', exact: true }).click();
  await expect(status).toHaveText('Designed nothing: 1 voice failed and nothing was saved.');
  await expect(saved).toHaveText(/Voice 'noir_narrator' already exists\. Tick "Overwrite matches" to replace it\.$/);
});

test('the batch controls name what they do', async ({ page }) => {
  const { dialog } = await openBatch(page);
  // Two language selects, and only the batch one says it applies to rows without their own.
  await expect(dialog.getByRole('combobox', { name: /^Language/ })).toHaveCount(2);
  await expect(dialog.getByRole('combobox', { name: /^Language for rows without their own/ })).toHaveCount(1);
  await expect(dialog.locator('details').getByText('which Shared text can supply')).toBeVisible();
  await expect(dialog.getByRole('button', { name: 'Preview prompt pack', exact: true })).toBeVisible();
  await dialog.getByLabel('Dry run').uncheck();
  await expect(dialog.getByRole('button', { name: 'Design and save voices', exact: true })).toBeVisible();
});

test('a prompt-pack error is shown beside the batch controls, not at the top of the dialog', async ({ page }) => {
  const { dialog, status } = await openBatch(page);
  await dialog.getByLabel('Prompt pack').setInputFiles(packFile('pack.txt', ['A ferry deckhand calling boarding.']));
  await dialog.getByRole('button', { name: 'Preview prompt pack', exact: true }).click();
  await expect(status).toContainText('A .txt prompt pack needs Shared text');
  await expect(status).toBeInViewport();
  await expect(dialog.getByRole('alert')).toBeEmpty();
});
