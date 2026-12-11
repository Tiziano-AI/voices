import { expect, type Page, test } from '@playwright/test';
import { installStudioBrowserMocks } from './support';

const baseUrl = process.env.PLAYWRIGHT_BASE_URL;

if (!baseUrl) {
  throw new Error('PLAYWRIGHT_BASE_URL is required.');
}

test.beforeEach(async ({ page }) => {
  await installStudioBrowserMocks(page);
});

/** The state of the newest design job: closing the dialog must have cancelled it on the Studio. */
async function newestDesignState(page: Page): Promise<string | undefined> {
  const jobs = (await (await page.request.get(`${baseUrl}/api/jobs`)).json()) as Array<{ kind: string; state: string }>;
  return jobs.filter((job) => job.kind === 'design').at(-1)?.state;
}

for (const how of ['Close', 'Escape'] as const) {
  test(`closing an in-flight design request with ${how} prevents late persistence`, async ({ page }) => {
    const voiceId = `closed_by_${how.toLowerCase()}`;
    await page.goto(baseUrl);
    await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
    const dialog = page.getByRole('dialog');
    await dialog.getByLabel('Name').fill('Closed Voice');
    await dialog.getByLabel('Voice id').fill(voiceId);
    await dialog.getByLabel('Voice design').fill('Warm narrator with crisp diction and measured documentary pace.');
    await dialog.getByLabel('Reference text').fill('Every signal matters when the room goes quiet.');
    await dialog.getByRole('button', { name: 'Create voice', exact: true }).click();
    await expect(dialog.getByRole('button', { name: 'Creating…', exact: true })).toBeVisible();
    if (how === 'Close') {
      await dialog.getByRole('button', { name: 'Close', exact: true }).click();
    } else {
      await page.keyboard.press('Escape');
    }
    await expect(dialog.getByRole('alertdialog')).toContainText('Closing now loses the voice design that is running.');
    await dialog.getByRole('button', { name: 'Close anyway', exact: true }).click();
    await expect(dialog).toHaveCount(0);
    await expect.poll(() => newestDesignState(page)).toBe('cancelled');
    await page.waitForTimeout(1400);

    const voices = await page.request.get(`${baseUrl}/api/voices`);
    const payload = (await voices.json()) as Array<{ id: string }>;

    expect(payload.map((voice) => voice.id)).not.toContain(voiceId);
  });
}

test('closing during a real prompt-pack run leaves no late rows and no new voices', async ({ page }) => {
  const ids = ['closed_batch_one', 'closed_batch_two'];
  const pack = ids.map((id) =>
    JSON.stringify({ id, instruct: 'A night porter at the desk.', text: 'Lift on the left.' }),
  );
  await page.goto(baseUrl);
  const savedVoices = page.getByRole('list', { name: 'Saved voices' }).getByRole('button', { name: /^Select / });
  await expect(savedVoices).not.toHaveCount(0);
  const before = await savedVoices.count();
  await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
  let dialog = page.getByRole('dialog');
  await dialog.getByText('Prompt-pack batch design').click();
  await dialog.getByLabel('Prompt pack').setInputFiles({
    name: 'pack.jsonl',
    mimeType: 'application/octet-stream',
    buffer: Buffer.from(`${pack.join('\n')}\n`, 'utf-8'),
  });
  await dialog.getByLabel('Dry run').uncheck();
  await dialog.getByRole('button', { name: 'Design and save voices', exact: true }).click();
  await expect(dialog.getByRole('button', { name: 'Designing…', exact: true })).toBeVisible();
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(dialog.getByRole('alertdialog')).toContainText('Closing now loses the prompt pack that is running.');
  await dialog.getByRole('button', { name: 'Close anyway', exact: true }).click();
  await expect(dialog).toHaveCount(0);
  await expect.poll(() => newestDesignState(page)).toBe('cancelled');
  await page.waitForTimeout(2600);

  const voices = (await (await page.request.get(`${baseUrl}/api/voices`)).json()) as Array<{ id: string }>;
  expect(voices.filter((voice) => ids.includes(voice.id))).toEqual([]);
  await expect(savedVoices).toHaveCount(before);
  await page.getByRole('main').getByRole('button', { name: 'Design', exact: true }).click();
  dialog = page.getByRole('dialog');
  await dialog.getByText('Prompt-pack batch design').click();
  await expect(dialog.locator('details').getByRole('status')).toBeEmpty();
  await expect(dialog.locator('details').getByRole('article')).toHaveCount(0);
});
