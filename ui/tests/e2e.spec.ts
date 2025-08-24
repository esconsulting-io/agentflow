import { test, expect } from '@playwright/test';

const KB_NAME = `kb-e2e-${Date.now()}`;

async function uploadSampleFiles(page) {
  // ensure we’re on preview
  await page.goto('/preview');
  // attach a local sample file from repo root tests/fixtures if available, else a small inline file
  const input = await page.getByTestId('file-input');
  await input.setInputFiles([
    'tests/fixtures/sample1.txt',
    'tests/fixtures/sample2.md',
    'tests/fixtures/sample3.json',
    'tests/fixtures/sample4.txt',
  ]);
}

test('preview -> save KB -> explore -> open chunk drawer -> export', async ({ page }) => {
  // Guard banner visible when VITE_API_BASE missing would block; we assume it is set via webServer env
  await page.goto('/preview');

  // Upload a sample file and set params
  await uploadSampleFiles(page);
  await page.locator('input[placeholder="chunk_size"]').fill('300');
  await page.locator('input[placeholder="chunk_overlap"]').fill('50');
  await page.getByText('Enable LLM enrichment').locator('input[type=checkbox]').check();

  // Run preview
  await page.getByRole('button', { name: 'Preview' }).click();
  await expect(page.locator('table')).toBeVisible({ timeout: 20_000 });
  await expect(page.locator('thead th').first()).toBeVisible();

  // Save KB form
  await page.locator('input[placeholder="KB name"]').fill(KB_NAME);
  await page.locator('input[placeholder="KB description"]').fill('E2E KB');
  await page.locator('input[placeholder="group"]').fill('Knowledge Bases');
  await page.locator('input[placeholder="search_type"]').fill('semantic');
  await page.locator('input[placeholder="top_k"]').fill('3');
  await page.locator('input[placeholder="similarity_threshold"]').fill('0.5');
  await page.locator('input[placeholder="vector_db_type"]').fill('faiss');
  await page.getByText('Enable Multi-Vector').locator('input[type=checkbox]').uncheck();

  // Save
  page.once('dialog', d => d.accept());
  await page.getByRole('button', { name: 'Save KB' }).click();

  // Explore KB
  await page.goto('/explore');
  await page.locator('input[placeholder="KB ID or name"]').fill(KB_NAME);
  await page.getByRole('button', { name: 'Load' }).click();
  await expect(page.locator('table')).toBeVisible({ timeout: 30_000 });

  // Toggle a column and export
  await page.getByText('Export CSV').click();
  await page.getByText('Export JSON').click();

  // Open drawer by clicking first row
  const firstRow = page.locator('tbody tr').first();
  await firstRow.click();
  await expect(page.getByText('Chunk Details')).toBeVisible();
  await expect(page.getByText('Content:')).toBeVisible();
});
