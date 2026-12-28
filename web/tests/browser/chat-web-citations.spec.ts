import { expect, test, type Request } from '@playwright/test';
import { sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat } from './chat-live-fixture';

const icon = {
  contentType: 'image/svg+xml',
  body: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><circle cx="8" cy="8" r="7" fill="#17579d"/><circle cx="8" cy="8" r="3" fill="#fff"/></svg>',
};

test('assistant web citations render inline while streaming and after history reload', async ({ page, context }, info) => {
  const forecastUrl = 'https://forecast.weather.gov/MapClick.php?lat=42.36&lon=-71.07';
  const stationUrl = 'https://www.wunderground.com/weather/us/ma/boston';
  const faviconUrl = 'https://forecast.weather.gov/favicon.ico?variant=brand&size=16';
  const stationFaviconUrl = 'https://www.google.com/s2/favicons?domain=wunderground.com&sz=16';
  const unavailableFallback = 'https://www.google.com/s2/favicons?domain=example.org&sz=16';
  const brokenFaviconUrl = 'https://weather.example.com/missing.ico';
  await context.route(faviconUrl, route => route.fulfill(icon));
  await context.route(stationFaviconUrl, route => route.fulfill(icon));
  await context.route(unavailableFallback, route => route.fulfill({ status: 404 }));
  await context.route(brokenFaviconUrl, route => route.fulfill({ status: 404 }));
  const prose = '> ## Regional outlook\n\n- Boston is **cool and sunny**.';
  const partial = String.raw`${prose} \<cite type="web" url="[https://forecast.weather.gov](`;
  const rest = String.raw`https://forecast.weather.gov/MapClick.php?lat=42.36\&lon=-71.07)" title="Boston &amp; vicinity" description="# Today&#10;&#10;Mostly sunny&#10;&#10;## Tonight&#10;&#10;Partly cloudy" favicon="https://forecast.weather.gov/favicon.ico?variant=brand&amp;size=16">\</cite> The station reports **50°F**. <cite type="web" url="${stationUrl}" title="Boston, MA Weather Conditions" id="&#32;" source_name="&nbsp;" />`;
  const otherSources = `\n\nSee also <cite type="web" url="https://weather.example.com/boston" icon_url="${brokenFaviconUrl}" /> and <cite type="web" url="https://example.org/weather" favicon="data:image/png;base64,AA" />.`;
  const code = '\n\n`<cite type="web" url="https://example.com/sample" />`';
  const invalid = '\n\n<gadget>Raw HTML</gadget> <cite type="web" url="data:text/plain,example" />';
  const remaining = rest + otherSources + code + invalid;
  const answer = partial + remaining;
  const root = { call_id: 'root-call', root_call_id: 'root-call' };
  const wire = sdkChatApi();
  wire.answer(answer);
  wire.events([
    { ...root, seq: 1, type: 'start', content: { name: 'MainAgent', role: 'agent', input: 'How’s the weather in Boston?' } },
    { ...root, seq: 2, type: 'delta', content: partial, metadata: { content_type: 'text' } },
    { ...root, seq: 3, type: 'delta', content: remaining, metadata: { content_type: 'text' } },
    { ...root, seq: 4, type: 'end', content: { role: 'agent', result: answer } },
  ]);
  wire.hold();
  const { close } = await connectLiveChat(context, page, wire);

  const forecast = page.getByRole('link', { name: 'forecast.weather.gov (new tab)', exact: true });
  const station = page.getByRole('link', { name: 'wunderground.com (new tab)', exact: true });
  const missingIcon = page.getByRole('link', { name: 'weather.example.com (new tab)', exact: true });
  const invalidIcon = page.getByRole('link', { name: 'example.org (new tab)', exact: true });
  const line = page.locator('acorn-markdown li').filter({ has: forecast });
  const assertCitations = async () => {
    await expect(forecast).toBeVisible();
    await expect(forecast).toHaveAttribute('href', forecastUrl);
    await expect(forecast).toHaveAttribute('target', '_blank');
    await expect(station).toHaveAttribute('href', stationUrl);
    await expect(forecast.locator('img')).toHaveAttribute('src', faviconUrl);
    await expect(forecast.locator('img')).toBeVisible();
    await expect(forecast.locator('svg')).toBeHidden();
    await expect(station.locator('img')).toHaveAttribute('src', stationFaviconUrl);
    await expect(station.locator('img')).toBeVisible();
    await expect(station.locator('svg')).toBeHidden();
    await expect(missingIcon.locator('img')).toHaveAttribute('src', brokenFaviconUrl);
    await expect.poll(() => missingIcon.locator('img').evaluate((image: HTMLImageElement) => image.complete)).toBe(true);
    await expect(missingIcon.locator('img')).toBeHidden();
    await expect(missingIcon.locator('svg')).toBeVisible();
    await expect(invalidIcon.locator('img')).toHaveAttribute('src', unavailableFallback);
    await expect.poll(() => invalidIcon.locator('img').evaluate((image: HTMLImageElement) => image.complete)).toBe(true);
    await expect(invalidIcon.locator('img')).toBeHidden();
    await expect(invalidIcon.locator('svg')).toBeVisible();
    await expect(line).toContainText('The station reports 50°F.');
    await expect(line.getByRole('link')).toHaveCount(2);
    await expect(line).not.toContainText('<cite');
  };
  const assertForecastPreview = async () => {
    await expect(page.getByRole('heading', { name: 'Regional outlook', level: 2, exact: true })).toBeVisible();
    await forecast.focus();
    await expect(forecast).toBeFocused();
    await expect(forecast).toHaveCSS('text-decoration-line', 'underline');
    await expect(forecast).toHaveCSS('text-decoration-style', 'solid');
    const card = page.getByRole('region', { name: 'Source preview', exact: true });
    const excerpt = card.getByRole('region', { name: 'Source preview text' });
    await expect(card.getByRole('heading', { name: 'Boston & vicinity', level: 3, exact: true })).toHaveCSS('font-size', '13px');
    await expect(excerpt.getByRole('heading', { name: 'Today', level: 4, exact: true })).toHaveCSS('font-size', '14px');
    await expect(excerpt.getByText('Mostly sunny', { exact: true })).toBeVisible();
    await expect(excerpt.getByRole('heading', { name: 'Tonight', level: 5, exact: true })).toHaveCSS('font-size', '12px');
    await forecast.press('Escape');
    await expect(forecast).toBeFocused();
    await expect(card).toBeHidden();
  };

  try {
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill('How’s the weather in Boston?');
    await editor.press('Enter');
    await wire.streamStarted;
    wire.advance();
    const streamingLine = page.locator('acorn-markdown li').filter({ hasText: 'Boston is cool and sunny.' });
    await expect(streamingLine).toBeVisible();
    await expect(streamingLine).not.toContainText('<cite');
    await expect(forecast).toHaveCount(0);
    wire.advance();
    await assertCitations();
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeVisible();
    await assertForecastPreview();
    wire.advance();
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeHidden();
    await assertForecastPreview();

    await page.reload();
    await assertCitations();
    await assertForecastPreview();
    await page.evaluate(() => document.fonts.ready);
    await expect(forecast).toHaveCSS('font-size', await line.evaluate(el => getComputedStyle(el).fontSize));
    const baselineOffset = await forecast.evaluate(link => {
      const chip = link.closest('acorn-source-citation')!;
      const label = link.querySelector('[data-acorn-resource-reference-label]')!;
      const baselineMarker = () => {
        const marker = document.createElement('span');
        marker.style.cssText = 'display:inline-block;width:0;height:0;vertical-align:baseline;';
        return marker;
      };
      const proseBaseline = baselineMarker();
      const citationBaseline = baselineMarker();
      chip.before(proseBaseline);
      label.append(citationBaseline);
      const offset = citationBaseline.getBoundingClientRect().top - proseBaseline.getBoundingClientRect().top;
      proseBaseline.remove();
      citationBaseline.remove();
      return offset;
    });
    expect(baselineOffset).toBeCloseTo(0, 1);
    await expect(page.locator('code').filter({ hasText: '<cite type="web" url="https://example.com/sample" />' })).toBeVisible();
    await expect(page.getByText('<gadget>Raw HTML</gadget>', { exact: false })).toBeVisible();
    await expect(page.locator('a[href^="data:"]')).toHaveCount(0);
    await page.screenshot({ path: info.outputPath('chat-citations.png') });

    await page.setViewportSize({ width: 390, height: 844 });
    await assertCitations();
    await editor.focus();
    await assertForecastPreview();
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
    await page.screenshot({ path: info.outputPath('chat-citations-narrow.png') });
  } finally {
    await close();
  }
});

test('citation icons skip local destinations and use a valid alternate icon', async ({ page, context }) => {
  const nasaIcon = 'https://assets.nasa.gov/favicon.ico?variant=brand';
  const esaIcon = 'https://www.google.com/s2/favicons?domain=esa.int&sz=16';
  const iconRequests: Request[] = [];
  await context.route(url => url.protocol === 'https:' && ['/favicon.ico', '/s2/favicons'].includes(url.pathname), route => {
    iconRequests.push(route.request());
    return route.fulfill(icon);
  });
  const answer = [
    `<cite type="web" url="https://www.nasa.gov/mission/artemis-ii/" favicon="data:image/png;base64,AA" icon_url="${nasaIcon}" />`,
    '<cite type="web" url="https://intranet.internal/runbook" />',
    '<cite type="web" url="https://127.0.0.1/runbook" />',
    '<cite type="web" url="https://www.esa.int/" favicon="https://127.0.0.1/favicon.ico?variant=brand" />',
  ].join(' ');
  const root = { call_id: 'root-call', root_call_id: 'root-call' };
  const wire = sdkChatApi();
  wire.answer(answer);
  wire.events([
    { ...root, seq: 1, type: 'start', content: { name: 'MainAgent', role: 'agent', input: 'Show the sources.' } },
    { ...root, seq: 2, type: 'delta', content: answer, metadata: { content_type: 'text' } },
    { ...root, seq: 3, type: 'end', content: { role: 'agent', result: answer } },
  ]);
  const { close } = await connectLiveChat(context, page, wire);

  try {
    await page.getByRole('textbox', { name: 'Message', exact: true }).fill('Show the sources.');
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    const citations = page.locator('acorn-source-citation[data-acorn-inline-citation] a[data-acorn-source-trigger]');
    await expect(citations).toHaveCount(4);
    await expect.poll(() => citations.evaluateAll(links => links.map(link => link.querySelector('img')?.getAttribute('src') ?? null)))
      .toEqual([nasaIcon, null, null, esaIcon]);
    await expect.poll(() => new Set(iconRequests.map(request => request.url()))).toEqual(new Set([nasaIcon, esaIcon]));
    await expect(citations.nth(0).locator('img')).toBeVisible();
    await expect(citations.nth(1).locator('svg')).toBeVisible();
    await expect(citations.nth(2).locator('svg')).toBeVisible();
    await expect(citations.nth(3).locator('img')).toBeVisible();
    const referrers = await Promise.all(iconRequests.map(request => request.headerValue('referer')));
    expect(referrers.filter(referrer => referrer !== null)).toEqual([]);
  } finally {
    await close();
  }
});
