import { readFile } from 'node:fs/promises';
import { strFromU8, unzipSync } from 'fflate';
import { expect, test } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

test.use({ acceptDownloads: true });
test('a saved deck keeps the active slide in presentation mode and excludes notes from the audience view', async ({
  context,
  page,
}) => {
  const wire = sdkChatApi();
  const id = 'art_ae1234567890';
  const title = 'Onboarding pilot';
  const requestedFonts = new Set<string>();
  await page.route('**/brand-fonts?*', (route) => {
    for (const name of new URL(route.request().url()).searchParams.getAll('family')) requestedFonts.add(name);
    return route.fulfill({ json: [] });
  });
  const picture = {
    title: 'Pilot illustration',
    image_file_id: 'pilot',
    filename: 'pilot.png',
    content_type: 'image/png',
    width: 1,
    height: 1,
    model: 'fixture',
  };
  wire.artifacts.set('art_pilot_picture', {
    id: 'art_pilot_picture',
    conversation_id: savedChatId,
    artifact_type: 'generated_image',
    content: picture,
    state: { stream_status: 'complete' },
  });
  const fetch = wire.fetcher;
  let reads = 0;
  wire.fetcher = async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (!url.pathname.endsWith('/attachments/pilot/download')) return fetch(input, init);
    expect(url.searchParams.get('artifact_id')).toBe('art_pilot_picture');
    if (!reads++) return Response.json({ detail: 'Unavailable' }, { status: 503 });
    return new Response(
      Buffer.from(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jB9sAAAAASUVORK5CYII=',
        'base64',
      ),
      { headers: { 'Content-Type': 'image/png' } },
    );
  };
  const dataset = {
    columns: [{ name: 'month' }, { name: 'minutes', type_family: 'numeric' }],
    rows: [
      { month: 'January', minutes: 38 },
      { month: 'February', minutes: 35 },
      { month: 'March', minutes: 32 },
      { month: 'April', minutes: 18 },
    ],
    total_rows: 4,
    truncated: false,
  };
  const content = {
    snapshots: {
      art_pilot_picture: { type: 'generated_image', content: picture },
      art_pilot_chart: {
        type: 'chart',
        content: {
          title: 'Setup time in minutes',
          kind: 'bar',
          label_key: 'month',
          series: [{ key: 'minutes', label: 'Minutes' }],
          dataset,
        },
      },
      art_pilot_kpi: {
        type: 'kpi_card',
        content: { kpis: [{ title: 'April median', value: 18, unit: 'min' }] },
      },
      art_pilot_table: {
        type: 'table',
        content: {
          title: 'Monthly setup times',
          columns: [
            { key: 'month', label: 'Month' },
            { key: 'minutes', label: 'Median minutes', format: 'number' },
          ],
          dataset,
        },
      },
    },
    title,
    document: {
      design: { theme: 'studio', fontScheme: { heading: 'Missing Brand Font', body: 'Missing Brand Font' } },
      slides: [
        ['start', 'A shorter path to the first order →'],
        ['time', 'Customers finished setup sooner — 18 min'],
        ['trend', 'Median setup time fell by 14 minutes in April', 'art_pilot_chart', 'art_pilot_kpi'],
        ['detail', 'Median setup time by month', 'art_pilot_table'],
        ['image', 'The onboarding experience', 'art_pilot_picture'],
        ['next', 'Recruit a support team by Friday'],
      ].map(([id, text, ...refs]) => ({
        id,
        title: text,
        ...(id === 'next'
          ? { shapes: [{ x: 0.1, y: 0.8, width: 0.7, height: 0.1, text: [{ text: 'Pilot', fontFamily: 'Inline Font' }] }] }
          : {}),
        notes: id === 'time' ? 'The pilot included two teams. Check the sample size before expanding.' : '',
        ...(refs.length
          ? {
              blocks: refs.map((ref) => ({
                image: { src: 'artifact:' + ref, alt: id === 'image' ? 'Setup steps on a phone' : undefined },
              })),
            }
          : { layout: 'statement' }),
      })),
    },
  };
  wire.artifactTypes.set('deck', 'panel');
  wire.artifactViews.set('deck', { default_status: 'Ready' });
  wire.artifacts.set(id, {
    id,
    conversation_id: savedChatId,
    artifact_type: 'deck',
    content,
    preview: { title },
    state: { stream_status: 'complete' },
  });
  wire.messages.set(savedChatId, [
    { id: 'request', role: 'user', content: 'Turn the April onboarding pilot into a short presentation.' },
    {
      id: 'response',
      role: 'assistant',
      content: `<artifact-marker id="${id}" type="deck" title="${title}" stream_status="complete" />`,
    },
  ]);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await waitForChatComposer(page);
    const button = (name: string) => page.getByRole('button', { name, exact: true });
    await button('Open ' + title).click();
    const deck = page.getByRole('region', { name: 'Presentation slides' });
    const frame = deck.getByRole('img').first();
    await expect(button('Retry')).toBeVisible({ timeout: 15000 });
    await button('Retry').click();
    await expect(button('Download PowerPoint')).toBeEnabled();
    await expect(frame).toHaveAccessibleName(/A shorter path to the first order/);
    await button('Show slide 2').click();
    await expect(button('Show slide 2')).toHaveAttribute('aria-current', 'page');
    const width = await deck.evaluate((el) => el.clientWidth);
    await button('Expand artifact panel').click();
    await expect.poll(() => deck.evaluate((el) => el.clientWidth)).toBeGreaterThan(width);
    await expect(button('Present')).toBeVisible();
    await expect(page.getByLabel('Go to slide')).toBeVisible();
    await expect(deck.getByLabel('Go to slide')).toHaveCount(0);
    await button('Collapse artifact panel').click();
    await expect.poll(() => deck.evaluate((el) => el.clientWidth)).toBe(width);
    await button('Slide controls').click();
    await button('Zoom in').click();
    await expect(button('Reset zoom')).toHaveText('125%');
    await button('Reset zoom').click();
    if (await button('Show all slides').isHidden()) await button('Slide controls').click();
    await button('Show all slides').click();
    await expect(deck.getByRole('navigation')).toBeHidden();
    await expect(deck.getByRole('img').nth(1)).toBeVisible();
    await button('Single slide view').click();
    await expect(button('Show slide 2')).toHaveAttribute('aria-current', 'page');
    const jump = page.getByLabel('Go to slide');
    await jump.fill('1');
    await jump.press('Enter');
    await expect(button('Previous slide')).toBeDisabled();
    await button('Next slide').click();
    await page.keyboard.press('Escape');
    await expect(button('Slide controls')).toBeFocused();
    await deck.getByText('Speaker notes', { exact: true }).click();
    await expect(deck).toContainText('The pilot included');
    await expect(button('Present').locator('[data-app-icon="action.present"]')).toBeVisible();
    await button('Present').click();
    await expect(button('Exit')).toBeVisible();
    await expect(deck).not.toContainText('The pilot included');
    await expect(frame).toHaveAccessibleName(/18 min/);
    await expect
      .poll(() =>
        frame.evaluate((el) => Math.abs(el.clientWidth - Math.min(innerWidth, (innerHeight * 16) / 9))),
      )
      .toBeLessThan(2);
    await page.keyboard.press('PageDown');
    await expect(frame).toHaveAccessibleName(/Setup time in minutes/);
    await page.keyboard.press('PageUp');
    await expect(frame).toHaveAccessibleName(/18 min/);
    await page.keyboard.press('ArrowRight');
    await expect(frame).toHaveAccessibleName(/Setup time in minutes/);
    await expect(frame).toHaveAccessibleName(/April median/);
    await page.keyboard.press('ArrowRight');
    await expect(frame).toHaveAccessibleName(/January.*38.*April.*18/);
    await page.keyboard.press('ArrowRight');
    await expect(frame).toHaveAccessibleName(/Setup steps on a phone/);
    await page.keyboard.press('ArrowRight');
    await expect(frame).toHaveAccessibleName(/Recruit a support team/);
    await expect(button('Exit')).toBeHidden();
    await page.keyboard.press('Tab');
    await expect(button('Exit')).toBeFocused();
    await frame.hover();
    await button('Exit').click();
    await expect(button('Slide controls')).toContainText('6 / 6');
    await page.setViewportSize({ width: 375, height: 780 });
    await expect(button('Show slide 6')).toHaveAttribute('aria-current', 'page');
    const download = page.waitForEvent('download');
    await button('Download PowerPoint').click();
    const file = await download;
    expect(file.suggestedFilename()).toBe(title + '.pptx');
    const parts = unzipSync(await readFile(await file.path()));
    const theme = strFromU8(parts['ppt/theme/theme1.xml']);
    expect(requestedFonts.has('Inline Font')).toBe(true);
    expect(theme).not.toContain('Missing Brand Font');
    expect(theme).toContain('typeface="Inter"');
    expect(Object.keys(parts).some((name) => name.endsWith('.fntdata'))).toBe(true);
  } finally {
    await close();
  }
});
