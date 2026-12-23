import { createHash } from 'node:crypto';
import { mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { gunzipSync } from 'node:zlib';

export const PACKAGE = '@esconsulting-io/bugspray-ui-review';
export const REGISTRY = 'https://npm.pkg.github.com';
export const FILES = ['probes/bugspray-probes.d.mts', 'probes/bugspray-probes.mjs', 'scripts/describe-ui-change.mjs'];
export const RELEASE = 'release.json';
export const VENDOR = fileURLToPath(new URL('../vendor/bugspray-ui-review/', import.meta.url));

const sha256 = bytes => `sha256-${createHash('sha256').update(bytes).digest('base64')}`;
const sha512 = bytes => `sha512-${createHash('sha512').update(bytes).digest('base64')}`;

function filesUnder(directory) {
  return readdirSync(directory, { recursive: true, withFileTypes: true })
    .filter(entry => entry.isFile())
    .map(entry => relative(directory, join(entry.parentPath, entry.name)).split('\\').join('/'))
    .sort();
}

export function vendoredProblems(directory = VENDOR) {
  let release;
  try {
    release = JSON.parse(readFileSync(join(directory, RELEASE), 'utf8'));
  } catch (error) {
    return [`${RELEASE} is missing or not JSON (${error.message}). Run pnpm bugspray-ui-review:sync <version>.`];
  }
  const problems = [];
  if (release.package !== PACKAGE) problems.push(`${RELEASE} names ${release.package}, not ${PACKAGE}.`);
  if (typeof release.version !== 'string' || !/^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/.test(release.version)) problems.push(`${RELEASE} has no release version.`);
  if (typeof release.integrity !== 'string' || !release.integrity.startsWith('sha512-')) problems.push(`${RELEASE} has no sha512 package integrity.`);
  const recorded = Object.keys(release.files ?? {}).sort();
  if (recorded.join('\n') !== FILES.join('\n')) problems.push(`${RELEASE} lists ${recorded.join(', ') || 'no files'}; expected ${FILES.join(', ')}.`);
  const present = filesUnder(directory).filter(file => file !== RELEASE);
  for (const file of present.filter(file => !FILES.includes(file))) problems.push(`${file} is not part of ${PACKAGE}. Remove it.`);
  for (const file of FILES) {
    if (!present.includes(file)) problems.push(`${file} is missing. Run pnpm bugspray-ui-review:sync ${release.version ?? '<version>'}.`);
    else if (release.files?.[file] !== sha256(readFileSync(join(directory, file)))) {
      problems.push(`${file} differs from ${PACKAGE}@${release.version}. Change it in Bugspray and sync a release; never edit it here.`);
    }
  }
  return problems;
}

export function packageFiles(tarball) {
  const archive = gunzipSync(tarball);
  const files = new Map();
  for (let offset = 0; offset + 512 <= archive.length;) {
    const header = archive.subarray(offset, offset + 512);
    if (header.every(byte => byte === 0)) break;
    const text = (start, length) => header.subarray(start, start + length).toString('utf8').replace(/\0.*$/s, '');
    const size = Number.parseInt(text(124, 12).trim() || '0', 8);
    const name = [text(345, 155), text(0, 100)].filter(Boolean).join('/');
    const type = text(156, 1);
    const body = offset + 512;
    if ((type === '0' || type === '') && name.startsWith('package/')) files.set(name.slice('package/'.length), archive.subarray(body, body + size));
    offset = body + Math.ceil(size / 512) * 512;
  }
  return files;
}

async function registry(url, token) {
  const response = await fetch(url, { headers: { authorization: `Bearer ${token}`, accept: 'application/json, application/octet-stream' } });
  if (!response.ok) throw new Error(`${url} answered ${response.status} ${response.statusText}. GH_PACKAGES_TOKEN needs read:packages for esconsulting-io.`);
  return response;
}

export async function sync(version, { token = process.env.GH_PACKAGES_TOKEN, directory = VENDOR } = {}) {
  if (!version) throw new Error('Usage: pnpm bugspray-ui-review:sync <version>');
  if (!token) throw new Error('Set GH_PACKAGES_TOKEN to a token with read:packages, for example GH_PACKAGES_TOKEN=$(gh auth token).');
  const metadata = await (await registry(`${REGISTRY}/${PACKAGE.replace('/', '%2f')}`, token)).json();
  const dist = metadata.versions?.[version]?.dist;
  if (!dist?.tarball || !dist.integrity?.startsWith('sha512-')) throw new Error(`${PACKAGE}@${version} is not published with a sha512 integrity.`);
  const tarball = Buffer.from(await (await registry(dist.tarball, token)).arrayBuffer());
  if (sha512(tarball) !== dist.integrity) throw new Error(`${PACKAGE}@${version} does not match its published integrity.`);
  const files = packageFiles(tarball);
  const missing = FILES.filter(file => !files.has(file));
  if (missing.length) throw new Error(`${PACKAGE}@${version} has no ${missing.join(', ')}.`);
  rmSync(directory, { recursive: true, force: true });
  for (const file of FILES) {
    mkdirSync(dirname(join(directory, file)), { recursive: true });
    writeFileSync(join(directory, file), files.get(file));
  }
  const release = { package: PACKAGE, version, integrity: dist.integrity, files: Object.fromEntries(FILES.map(file => [file, sha256(files.get(file))])) };
  writeFileSync(join(directory, RELEASE), `${JSON.stringify(release, null, 2)}\n`);
  return release;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const [command, version] = process.argv.slice(2);
  try {
    if (command === 'sync') {
      const release = await sync(version);
      console.log(`Vendored ${release.package}@${release.version} into vendor/bugspray-ui-review.`);
    } else if (command === 'check') {
      const problems = vendoredProblems();
      for (const problem of problems) console.error(problem);
      process.exitCode = problems.length ? 1 : 0;
    } else {
      throw new Error('Usage: node scripts/bugspray-ui-review.mjs sync <version> | check');
    }
  } catch (error) {
    console.error(error instanceof Error ? error.message : error);
    process.exitCode = 1;
  }
}
