import type { MapBoundary, MapBoundaryReference, MapGeographyAdapter, MapRegionGeometry } from '@es-agentflow/acorn-ui-elements';
import catalog from './chat-map-geography-manifest.json' with { type: 'json' };

interface Region extends MapBoundaryReference {
  level: MapBoundary['level'];
  name: string;
  parent_dataset_id?: string;
  parent_version?: string;
  parent_id?: string | null;
  geometry_path?: string;
}

interface GeometryCollection {
  features: readonly {
    geometry: MapRegionGeometry;
    properties: { region_id?: string; country?: string };
  }[];
}

const root = '/map-geography/v1/';
const indexHash = catalog.generation.region_index_sha256;
const assetsHash = catalog.generation.geometry_asset_manifest_sha256;
const landHash = '9e0729ee253ca7d7a5c4ae9395fb1902264c5377c52e224d13dd85010e2835d9';
let index: readonly Region[] | undefined;
let assets: ReadonlyMap<string, string> | undefined;
let land: readonly MapRegionGeometry[] | undefined;

async function readAsset<T>(path: string, expectedHash: string, signal: AbortSignal): Promise<T> {
  const response = await fetch(path + '?v=' + expectedHash, {
    credentials: 'omit', redirect: 'error', signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
  });
  if (!response.ok) throw new Error('Map geography could not be loaded.');
  const bytes = await response.arrayBuffer();
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
  const hash = Array.from(digest, byte => byte.toString(16).padStart(2, '0')).join('');
  signal.throwIfAborted();
  if (hash !== expectedHash) throw new Error('Map geography does not match the installed catalog.');
  if (!path.endsWith('.bin')) return JSON.parse(new TextDecoder().decode(bytes)) as T;
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'), { signal });
  return await new Response(stream).json() as T;
}

function referenceKey({ dataset_id, version, id }: MapBoundaryReference): string {
  return JSON.stringify([dataset_id, version, id]);
}

function belongsTo(region: Region, parentKey: string, records: ReadonlyMap<string, Region>): boolean {
  const visited = new Set<string>();
  let current = region;
  while (current.parent_id) {
    const key = JSON.stringify([current.parent_dataset_id, current.parent_version, current.parent_id]);
    if (key === parentKey) return true;
    const ancestor = records.get(key);
    if (!ancestor || visited.has(key)) throw new Error('Map geography has an invalid parent reference.');
    visited.add(key);
    current = ancestor;
  }
  return false;
}

const geometryAssetCache = new Map<string, GeometryCollection>();
const maxGeometryAssets = 64;

async function readGeometryAsset(path: string, hash: string, signal: AbortSignal): Promise<GeometryCollection> {
  signal.throwIfAborted();
  const key = `${path}:${hash}`;
  const cached = geometryAssetCache.get(key);
  if (cached) {
    geometryAssetCache.delete(key);
    geometryAssetCache.set(key, cached);
    return cached;
  }
  const value = await readAsset<GeometryCollection>(path, hash, signal);
  geometryAssetCache.delete(key);
  geometryAssetCache.set(key, value);
  while (geometryAssetCache.size > maxGeometryAssets) {
    const oldest = geometryAssetCache.keys().next().value;
    if (oldest === undefined) break;
    geometryAssetCache.delete(oldest);
  }
  return value;
}

const regions: NonNullable<MapGeographyAdapter['regions']> = async (boundary, snapshot, signal) => {
  signal.throwIfAborted();
  if (snapshot.region_index_sha256 !== indexHash || snapshot.geometry_assets_sha256 !== assetsHash ||
      !snapshot.datasets.some(dataset => dataset.dataset_id === boundary.dataset_id && dataset.version === boundary.version)) {
    throw new Error('This map requires a different geography catalog.');
  }
  const dataset = catalog.datasets.find(entry => entry.id === boundary.dataset_id && entry.version === boundary.version);
  if (!dataset?.levels.includes(boundary.level)) throw new Error('This map boundary level is unavailable.');

  const records = index ??= await readAsset<Region[]>(root + catalog.region_index, indexHash, signal);
  const parentKey = boundary.parent && referenceKey(boundary.parent);
  const byReference = new Map(parentKey ? records.map(region => [referenceKey(region), region]) : []);
  const selected = records.filter(region => region.dataset_id === dataset.id && region.version === dataset.version &&
    region.level === boundary.level && (!parentKey || belongsTo(region, parentKey, byReference)));
  if (!selected.length) throw new Error('This geography has no boundaries in the selected area.');

  const names = new Map(selected.map(region => [region.id, region.name]));
  const geometries = new Map<string, MapRegionGeometry>();
  function collect({ features }: GeometryCollection) {
    for (const { geometry, properties } of features) {
      const id = properties.region_id ?? properties.country;
      if (id && names.has(id)) geometries.set(id, geometry);
    }
  }

  if (dataset.geometry_sha256) {
    collect(await readGeometryAsset(root + 'natural-earth-countries.json', dataset.geometry_sha256, signal));
  } else {
    const metadata = assets ??= new Map(
      (await readAsset<{ path: string; sha256: string }[]>(root + catalog.files.geometry_assets, assetsHash, signal))
        .map(({ path, sha256 }) => [path, sha256]),
    );
    const paths = [...new Set(selected.map(region => region.geometry_path))];
    for (let start = 0; start < paths.length; start += 4) {
      signal.throwIfAborted();
      const batch = await Promise.all(paths.slice(start, start + 4).map(path => {
        const hash = path && metadata.get(path);
        if (!path || !hash) throw new Error('A map boundary asset is missing from the catalog.');
        return readGeometryAsset(path + '.bin', hash, signal);
      }));
      batch.forEach(collect);
    }
  }
  signal.throwIfAborted();
  return selected.flatMap(({ id, name }) => {
    const geometry = geometries.get(id);
    return geometry ? [{ id, name, geometry }] : [];
  });
};

export const chatMapGeography: MapGeographyAdapter = {
  async overview(signal) {
    signal.throwIfAborted();
    land ??= (await readAsset<GeometryCollection>(root + 'natural-earth-land.json', landHash, signal))
      .features.map(feature => feature.geometry);
    return { land, attribution: [{ label: 'Natural Earth', href: 'https://www.naturalearthdata.com/' }] };
  },
  detailBasemap(basemap, signal) {
    signal.throwIfAborted();
    const style = basemap === 'streets' ? 'liberty' : 'positron';
    return {
      style: 'https://tiles.openfreemap.org/styles/' + style,
      attribution: [
        { label: 'OpenMapTiles', href: 'https://openmaptiles.org/' },
        { label: '© OpenStreetMap contributors', href: 'https://www.openstreetmap.org/copyright' },
      ],
    };
  },
  regions,
};
