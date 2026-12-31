import { schemas, validate } from '@openpresentation/opf';
import { gallery } from '@openpresentation/gallery';
import { resolvePresentation, toPng } from '@openpresentation/opf-render';
import { loadFonts } from '@openpresentation/opf-render/fonts-node';
import { readFileSync } from 'node:fs';

const { document, start, topic, pictures, faces = [] } = JSON.parse(readFileSync(0, 'utf8'));
const catalogs = [gallery];

async function reference(name) {
  const manuals = [
    'chart-options',
    'chart-table-data',
    'content-payloads',
    'diagrams',
    'rich-text',
    'shapes',
    'smartart',
    'dynamic-composition',
    'content-item-design-overrides',
  ];
  const [manual, section] = name.split(':');
  if (manuals.includes(manual)) {
    const { getDoc } = await import('@openpresentation/opf/docs');
    const sections = getDoc(manual).markdown.split(/\n(?=##+ )/);
    if (section === undefined)
      return { sections: Object.fromEntries(sections.map((s, i) => [manual + ':' + i, s.split('\n')[0]])) };
    return sections[Number(section)] ? { markdown: sections[Number(section)] } : { error: 'Unknown section' };
  }
  const { $defs, ...root } = schemas.presentation;
  if (name === 'index')
    return {
      manuals,
      topics: [
        'presentation',
        ...Object.keys($defs),
        ...Object.keys(schemas).filter((key) => key !== 'presentation'),
      ],
    };
  if (name === 'presentation') return { schema: root };
  for (const collection of [$defs, schemas]) {
    if (Object.hasOwn(collection, name)) return { schema: collection[name] };
  }
  return { error: 'Unknown OPF topic. Request topic index for exact names.' };
}

function audit({ geometry, index }) {
  const { items, width, height } = geometry;
  const warnings = [];
  for (const [i, { path, box: a, text }] of items.entries()) {
    if (!a) continue;
    if (text?.overflow) warnings.push(path + ' text overflow');
    if (a.x < -1 || a.y < -1 || a.x + a.width > width + 1 || a.y + a.height > height + 1)
      warnings.push(path + ' outside slide');
    for (const other of items.slice(0, i)) {
      const b = other.box;
      if (!b || !text || !other.text) continue;
      if (
        Math.min(a.x + a.width, b.x + b.width) - Math.max(a.x, b.x) > 1 &&
        Math.min(a.y + a.height, b.y + b.height) - Math.max(a.y, b.y) > 1
      )
        warnings.push(path + ' overlaps ' + other.path);
    }
  }
  return warnings.map((message) => ({ slide: index + 1, message }));
}

async function run() {
  if (topic) return reference(topic);
  const result = validate(document, { catalogs });
  if (!result.valid)
    return {
      error: result.findings
        .filter((f) => f.severity === 'error')
        .slice(0, 4)
        .map((f) => f.path + ' ' + f.message)
        .join(' | '),
    };
  if (!start) return {};
  const resolved = JSON.parse(JSON.stringify(document), (key, value) =>
    key === 'src' && Object.hasOwn(pictures, value) ? pictures[value] : value,
  );
  const fonts = await loadFonts({
    faces: faces.map((face) => ({ ...face, data: Buffer.from(face.data, 'base64') })),
    pack: 'office',
    scripts: 'auto',
    presentation: resolved,
    renderOptions: { catalogs },
    substitutionPolicy: 'visual',
    fallbackFamily: 'Inter',
  });
  await fonts.ensure(resolved, { catalogs });
  const images = [];
  const end = Math.min(start + 3, resolved.slides.length);
  const pages = resolvePresentation(resolved, { catalogs, fonts }).slides.slice(start - 1, end);
  for (let page = start; page <= end; page++) {
    const bytes = await toPng(resolved, page, { catalogs, fonts, scale: 0.75 });
    images.push(Buffer.from(bytes).toString('base64'));
  }
  return {
    images,
    checks: [
      ...pages.flatMap(audit),
      ...result.findings.map(({ path, message }) => ({ path, message })),
    ].slice(0, 40),
    font_substitutions: Object.fromEntries(
      fonts.substitutions.map(({ requestedFamily, resolvedFamily }) => [requestedFamily, resolvedFamily]),
    ),
  };
}
console.log(JSON.stringify(await run()));
