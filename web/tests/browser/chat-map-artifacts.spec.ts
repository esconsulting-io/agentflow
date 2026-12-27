import { readFile } from 'node:fs/promises';
import { expect, test, type Page } from '@playwright/test';
import type { LayeredMapContent } from '@es-agentflow/acorn-ui-elements';
import catalog from '@es-agentflow/acorn-ui-agentflow/map-geography-manifest.json' with { type: 'json' };
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat } from './chat-live-fixture';

test.use({ acceptDownloads: true });

const countyDataset = { dataset_id: 'us-census-boundary-2025-5m', version: '2025-5m' };
const countyPath = '/map-geography/v1/geometry/us-census-county/25.geojson.gz.bin';
const regionalMap: LayeredMapContent = {
  schema_version: 2,
  title: 'Boston service coverage',
  subtitle: 'A service visit is counted when its receipt is signed.',
  datasets: {
    counties: { rows: [{ id: 'us:county:2025:25025', visits: 24 }] },
    offices: { rows: [{ id: 'boston', name: 'Boston office', lat: 42.36, lng: -71.06 }] },
  },
  geography_snapshot: {
    region_index_sha256: catalog.generation.region_index_sha256,
    geometry_assets_sha256: catalog.generation.geometry_asset_manifest_sha256,
    datasets: [countyDataset],
  },
  layers: [
    { kind: 'regions', id: 'counties', label: 'Counties', dataset: 'counties', region_key: 'id',
      value_key: 'visits', color: { kind: 'sequential' }, measure: { label: 'Visits' },
      boundary: { ...countyDataset, level: 'county', parent: { ...countyDataset, id: 'us:state:2025:25' } } },
    { kind: 'points', id: 'offices', label: 'Offices', dataset: 'offices', id_key: 'id',
      label_key: 'name', lat_key: 'lat', lng_key: 'lng', color: { kind: 'constant' } },
  ],
};

function fixture(items: readonly { title: string; content: unknown; stream?: string }[]) {
  const wire = sdkChatApi();
  const markers = items.map(({ title, content, stream = 'complete' }, index) => {
    const id = 'saved-map-' + index;
    wire.artifacts.set(id, {
      id, conversation_id: savedChatId, artifact_type: 'map', content, state: { stream_status: stream },
    });
    return '<artifact-marker id="' + id + '" type="map" title="' + title + '" stream_status="complete" />';
  });
  wire.messages.set(savedChatId, [
    { id: 'request', role: 'user', content: 'Show regional service coverage.' },
    { id: 'response', role: 'assistant', content: markers.join('\n') },
  ]);
  return wire;
}

function opener(page: Page, title: string) {
  return page.getByRole('button', { name: 'Open ' + title, exact: true });
}

const mapActions = (page: Page) => page.locator('acorn-panel[data-acorn-chat-artifact] > [slot="actions"]');
const mapViewer = (page: Page) => page.locator('[data-acorn-map-artifact]');

async function closeArtifact(page: Page, title: string, failed = false) {
  await page.getByRole('button', { name: 'Close artifact', exact: true }).press('Enter');
  if (failed) await expect(opener(page, title)).toBeDisabled();
  else await expect(opener(page, title)).toBeFocused();
}

test('saved maps use their versioned geography and export the visible features', async ({ context, page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const wire = fixture([{ title: regionalMap.title!, content: regionalMap }]);
  const geometryRequests: string[] = [];
  const errors: string[] = [];
  page.on('request', request => {
    const { pathname } = new URL(request.url());
    if (pathname.startsWith('/map-geography/v1/geometry/')) geometryRequests.push(pathname);
  });
  page.on('pageerror', error => errors.push(error.message));
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await opener(page, regionalMap.title!).press('Enter');
    const map = mapViewer(page);
    await expect(map.getByRole('link', { name: 'Natural Earth' })).toBeVisible();
    await expect(map.getByRole('group', { name: 'Map navigation' })).toBeVisible();
    const locationPicker = map.getByRole('region', { name: 'Supplied locations' });
    await expect(locationPicker).toBeVisible();
    const counties = map.getByRole('button', { name: 'Counties', exact: true });
    await counties.press('Enter');
    await expect(map.getByRole('option', { name: 'Suffolk County', exact: true })).toBeVisible();
    await map.getByRole('listbox').press('Escape');
    await expect(counties).toBeFocused();

    const filters = map.getByRole('button', { name: 'Map filters' });
    await filters.press('Enter');
    await map.getByRole('checkbox', { name: 'Offices' }).press('Space');
    await map.getByRole('checkbox', { name: 'Offices' }).press('Escape');
    await expect(filters).toBeFocused();
    await expect(locationPicker).toBeHidden();

    const pending = page.waitForEvent('download');
    await mapActions(page).getByRole('button', { name: 'Download map' }).press('Enter');
    await mapActions(page).getByRole('menuitem', { name: 'Map features (GeoJSON)' }).click();
    const download = await pending;
    expect(download.suggestedFilename()).toBe('map-features.geojson');
    const exported = JSON.parse(await readFile(await download.path(), 'utf8'));
    expect(exported.type).toBe('FeatureCollection');
    expect(JSON.stringify(exported.features)).toContain('us:county:2025:25025');
    expect(JSON.stringify(exported.features)).not.toContain('us:county:2025:36103');
    const imagePending = page.waitForEvent('download');
    await mapActions(page).getByRole('button', { name: 'Download map' }).press('Enter');
    await mapActions(page).getByRole('menuitem', { name: 'Map image (PNG)' }).click();
    const image = await imagePending;
    expect((await readFile(await image.path())).subarray(0, 8)).toEqual(Buffer.from('89504e470d0a1a0a', 'hex'));
    expect(geometryRequests).toEqual([countyPath]);
    expect(wire.calls.some(call => call.path === '/api/v1/artifacts/types')).toBe(false);
    expect(errors).toEqual([]);
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(391);
    await closeArtifact(page, regionalMap.title!);
  } finally { await close(); }
});

test('saved maps retain their place list and report incomplete, failed, and mismatched snapshots', async ({ context, page }) => {
  const wire = fixture([
    { title: 'Dispatch sites', content: {locations:[{ name: 'Boston dispatch', address: 'Boston, MA' }]} },
    { title: 'Saving coverage', content: regionalMap, stream: 'pending' },
    { title: 'Failed coverage', content: regionalMap, stream: 'error' },
    { title: 'Unmatched catalog', content: { ...regionalMap, title: 'Unmatched catalog', geography_snapshot: {
      ...regionalMap.geography_snapshot, region_index_sha256: 'different-snapshot',
    } } },
  ]);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await opener(page, 'Dispatch sites').press('Enter');
    await expect(page.locator('acorn-place-list').getByText('Boston dispatch', { exact: true })).toBeVisible();
    await expect(page.locator('acorn-place-list')).toContainText('Boston, MA');
    await closeArtifact(page, 'Dispatch sites');

    await opener(page, 'Saving coverage').press('Enter');
    await expect(page.getByRole('status', { name: 'Loading artifact' }).locator('acorn-skeleton').last()).toBeVisible();
    await expect(mapViewer(page)).toHaveCount(0);
    await closeArtifact(page, 'Saving coverage');

    await opener(page, 'Failed coverage').press('Enter');
    await expect(page.getByRole('alert').filter({ hasText: 'Generation failed.' })).toBeVisible();
    await expect(mapViewer(page)).toHaveCount(0);
    await closeArtifact(page, 'Failed coverage', true);

    await opener(page, 'Unmatched catalog').press('Enter');
    const map = mapViewer(page);
    await expect(map.getByText('Map layers could not be prepared.', { exact: true })).toBeVisible();
    await expect(map.getByRole('button', { name: 'Retry map' })).toBeVisible();
    await mapActions(page).getByRole('button', { name: 'Download map' }).press('Enter');
    await expect(mapActions(page).getByRole('menuitem', { name: 'Map image (PNG)' })).toBeDisabled();
    await page.keyboard.press('Escape');
    await closeArtifact(page, 'Unmatched catalog');
  } finally { await close(); }
});

test('saved maps switch detailed basemaps and recover to the bundled overview', async ({ context, page }) => {
  const wire = fixture([{ title: regionalMap.title!, content: regionalMap }]);
  const styles: string[] = [];
  await context.route('https://tiles.openfreemap.org/styles/*', async route => {
    const { pathname } = new URL(route.request().url());
    styles.push(pathname);
    if (pathname.endsWith('/liberty')) return route.abort();
    await route.fulfill({
      json: { version: 8, sources: {}, layers: [{ id: 'background', type: 'background' }] },
      headers: { 'Access-Control-Allow-Origin': '*' },
    });
  });
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await opener(page, regionalMap.title!).press('Enter');
    const map = mapViewer(page);
    await expect(map.getByRole('link', { name: 'Natural Earth' })).toBeVisible();
    const trigger = map.getByRole('button', { name: 'Map filters' });
    async function chooseBasemap(name: string) {
      if (await trigger.getAttribute('aria-expanded') !== 'true') await trigger.press('Enter');
      await map.getByRole('combobox', { name: 'Map view', exact: true }).click();
      await map.getByRole('option', { name, exact: true }).click();
      if (await trigger.getAttribute('aria-expanded') === 'true') await trigger.click();
    }
    await chooseBasemap('Light');
    await expect(map.getByRole('link', { name: 'OpenMapTiles', exact: true })).toBeVisible();
    await expect(map.getByRole('link', { name: '© OpenStreetMap contributors', exact: true })).toBeVisible();
    await chooseBasemap('Streets');
    await expect(map.getByText('Map could not be displayed. Choose World overview or retry.', { exact: true })).toBeVisible();
    await chooseBasemap('World overview');
    await expect(map.getByRole('link', { name: 'Natural Earth' })).toBeVisible();
    await expect(map.getByRole('region', { name: 'Supplied locations' })).toBeVisible();
    expect(styles).toEqual(['/styles/positron', '/styles/liberty']);
  } finally { await close(); }
});
