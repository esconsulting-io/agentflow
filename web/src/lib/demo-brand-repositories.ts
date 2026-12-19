import {
  BrandSessionError,
  BrandWriteError,
  brandAssetFields,
  type BrandAssets,
  type BrandAssetsRepository,
} from './brand-assets.ts';
import {
  brandProfileDefault,
  brandProfileSchema,
  parseBrandProfileValues,
  type BrandProfileValues,
} from './brand-profile-schema.ts';
import {
  BrandProfileWriteError,
  type BrandProfileDocument,
  type BrandProfileRepository,
} from './brand-profile.ts';

function generatedProfileFor(website: string): BrandProfileValues {
  let host = 'Atlas';
  try {
    const parsed = new URL(website);
    const label = parsed.hostname.replace(/^www\./, '').split('.')[0] ?? 'Atlas';
    host = label ? label[0]!.toUpperCase() + label.slice(1) : 'Atlas';
  } catch {
    host = 'Atlas';
  }
  const base = parseBrandProfileValues(brandProfileDefault(brandProfileSchema));
  return parseBrandProfileValues({
    ...base,
    company_name: host,
    overview: `${host} delivers clear, reliable customer workflows and operational guidance.`,
    colors: [
      { role: 'key', name: 'Primary Blue', hex: '#1d4ed8', description: 'Primary interactive actions' },
      { role: 'base', name: 'Canvas Neutral', hex: '#f9fafb', description: 'Page background surface' },
    ],
    color_usage_rules: ['Reserve primary blue for primary actions and active states.'],
    typography: [
      { role: 'primary', family: 'Inter', weights: ['400', '500', '600'], casing: 'normal' },
    ],
    company_links: [
      { label: 'Website', url: website },
    ],
  });
}

export function createDemoBrandRepositories(contextKey: string): {
  assets: BrandAssetsRepository;
  profile: BrandProfileRepository;
} {
  let assetsAlive = true;
  let profileAlive = true;
  let versionCounter = 0;

  let assetsState: BrandAssets = {
    website_url: 'https://atlas.example.com',
    favicon_url: null,
    logo_url: null,
    icon_url: null,
  };

  let updatedAt = '2026-11-20T14:30:00Z';
  const defaultValues = parseBrandProfileValues(brandProfileDefault(brandProfileSchema));
  let profileValues: BrandProfileValues = generatedProfileFor(assetsState.website_url!);

  function nextTimestamp(): string {
    const candidate = new Date(Date.now() + ++versionCounter).toISOString();
    return candidate === updatedAt ? new Date(Date.now() + ++versionCounter + 1000).toISOString() : candidate;
  }

  const profileDocument = (): BrandProfileDocument => ({
    values: structuredClone(profileValues),
    version: updatedAt,
    website: assetsState.website_url,
    websiteKnown: true,
  });

  const assets: BrandAssetsRepository = {
    key: `demo-brand-assets:${contextKey}`,
    async read(signal) {
      if (!assetsAlive) throw new BrandSessionError();
      signal.throwIfAborted();
      return { ...assetsState };
    },
    async write(before, after, signal) {
      if (!assetsAlive) throw new BrandSessionError();
      signal.throwIfAborted();
      if (brandAssetFields.some(field => before[field] !== assetsState[field])) {
        throw new BrandWriteError('conflict', { ...assetsState });
      }
      assetsState = { ...after };
      return { ...assetsState };
    },
    retire() {
      assetsAlive = false;
    },
  };

  const profile: BrandProfileRepository = {
    key: `demo-brand-profile:${contextKey}`,
    async read(signal) {
      if (!profileAlive) throw new BrandSessionError();
      signal.throwIfAborted();
      return profileDocument();
    },
    async save(before, after, signal) {
      if (!profileAlive) throw new BrandSessionError();
      signal.throwIfAborted();
      if (before.version !== updatedAt) throw new BrandProfileWriteError('conflict', profileDocument());
      try {
        profileValues = parseBrandProfileValues(after);
      } catch {
        throw new BrandProfileWriteError('rejected');
      }
      updatedAt = nextTimestamp();
      return profileDocument();
    },
    async replace(kind, before, signal) {
      if (!profileAlive) throw new BrandSessionError();
      signal.throwIfAborted();
      if (before.version !== updatedAt) throw new BrandProfileWriteError('conflict', profileDocument());
      if (kind === 'regenerate') {
        if (!assetsState.website_url) throw new BrandProfileWriteError('rejected');
        profileValues = generatedProfileFor(assetsState.website_url);
      } else {
        profileValues = structuredClone(defaultValues);
      }
      updatedAt = nextTimestamp();
      return profileDocument();
    },
    retire() {
      profileAlive = false;
    },
  };

  return { assets, profile };
}
