import { schemas, validate } from '@openpresentation/opf';
import { gallery } from '@openpresentation/gallery';
import { resolvePresentation, toPng } from '@openpresentation/opf-render';
import { loadFonts } from '@openpresentation/opf-render/fonts-node';
import { readFileSync } from 'node:fs';

const { template, document, start, topic, view, pictures, faces = [] } = JSON.parse(readFileSync(0, 'utf8'));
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
  const names = name.split(',').map((key) => key.trim());
  if (names.length > 6) return { error: 'Request up to six OPF definitions at once.' };
  const definitions = {};
  for (const key of names) {
    const [type, field, ...extra] = key.split('.');
    const schema = type === 'presentation' ? root : [$defs, schemas].find((group) => Object.hasOwn(group, type))?.[type];
    if (!schema || extra.length || (field !== undefined && !Object.hasOwn(schema.properties ?? {}, field)))
      return { error: 'Unknown OPF definition ' + key + '. Request topic index for exact names.' };
    definitions[key] = field === undefined ? schema : schema.properties[field];
  }
  return names.length === 1 ? { schema: definitions[names[0]] } : { schemas: definitions };
}

function audit({ geometry, index }) {
  const { width, height } = geometry;
  const items = [
    ...geometry.items,
    ...(geometry.overlayShapes ?? []).filter((item) => item.text && !item.payload.hidden),
  ];
  const warnings = [];
  const diagnostics = new Map(geometry.diagnostics.map(({ path, message }) => [path, message]));
  for (const [i, { path, box: a, text }] of items.entries()) {
    if (!a) continue;
    const splitWord = text?.lines.some((line, i) => {
      if (!/\p{Script=Latin}$/u.test(line) || !/^\p{Script=Latin}/u.test(text.lines[i + 1] ?? '')) return false;
      const last = text.richLines?.[i].fragments.at(-1);
      const next = text.richLines?.[i + 1].fragments[0];
      return last && next
        ? last.runIndex === next.runIndex && last.end === next.start
        : text.sourceLines?.[i].boundary === 'soft';
    });
    if (splitWord) warnings.push(path + ' wraps inside a word');
    if (text?.overflow) {
      const lines = text.lines.length;
      const needed = Math.ceil(text.height ?? lines * text.lineHeight);
      diagnostics.set(
        path + '.text',
        `text overflow: ${lines} lines (${needed}px high before padding) in a ${Math.round(a.width)}×${Math.round(a.height)}px box`,
      );
    }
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
  for (const [path, message] of diagnostics) warnings.push(path + ' ' + message);
  return warnings.map((message) => ({ slide: index + 1, message }));
}

async function overview(doc, options) {
  const { default: sharp } = await import('sharp');
  const tiles = [];
  const columns = Math.min(doc.slides.length, Math.ceil(Math.sqrt(doc.slides.length)));
  const w = Math.min(480, Math.floor(1920 / columns));
  const h = Math.round((w * options.height) / options.width);
  for (let i = 0; i < doc.slides.length; i++) {
    const png = await toPng(doc, i + 1, { ...options.render, scale: w / options.width });
    tiles.push({
      input: Buffer.from(png),
      left: (i % columns) * (w + 6),
      top: Math.floor(i / columns) * (h + 6),
    });
  }
  return sharp({
    create: {
      width: columns * (w + 6),
      height: Math.ceil(tiles.length / columns) * (h + 6),
      channels: 3,
      background: '#D5D8DD',
    },
  })
    .composite(tiles)
    .png()
    .toBuffer();
}

async function importTemplate() {
  const { fromPptx } = await import('@openpresentation/opf-pptx');
  const doc = await fromPptx(Buffer.from(template, 'base64'), { catalogs });
  const artwork = {};
  function clean(key, value) {
    if (['notes', 'extensions', 'link', 'alt', 'description'].includes(key)) return undefined;
    if (Array.isArray(value)) return value.filter((v) => !v?.hidden);
    if (key === 'src') {
      const linked = value.startsWith('asset:');
      const src = linked ? doc.assets?.[value.slice(6)]?.src : value;
      if (!/^data:image\/(png|jpeg);base64,/.test(src))
        throw Error('Unsupported template image');
      const id = linked ? value : 'inline:' + Object.keys(artwork).length;
      artwork[id] = src.split(',')[1];
      return id;
    }
    return value;
  }
  const visible = doc.slides.filter((s) => !s.hidden).map((s, i) => ({ ...s, id: 'page-' + (i + 1) }));
  const output = JSON.parse(
    JSON.stringify({ slides: visible, design: doc.design, catalogs: doc.catalogs }, clean),
  );
  return { ...output, artwork };
}

async function render(document, start, view) {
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
    faces: faces.map((face) => ({
      ...face,
      license: 'tenant-editable',
      data: Buffer.from(face.data, 'base64'),
    })),
    pack: 'office',
    scripts: 'auto',
    presentation: resolved,
    renderOptions: { catalogs },
    substitutionPolicy: 'visual',
    fallbackFamily: 'Inter',
  });
  await fonts.ensure(resolved, { catalogs });
  const images = [];
  const end = view === 'overview' ? resolved.slides.length : Math.min(start + 3, resolved.slides.length);
  const pages = resolvePresentation(resolved, { catalogs, fonts }).slides.slice(start - 1, end);
  const measured = new Set(pages.flatMap(({ geometry }) => geometry.diagnostics.map((d) => d.path)));
  let powerpoint;
  if (view === 'powerpoint') {
    const { toPptx } = await import('@openpresentation/opf-pptx');
    const bytes = await toPptx(resolved, { fonts, catalogs, embedFonts: 'open' });
    if (bytes.length > 16000000) return { error: 'PowerPoint review exceeds 16 MB. Use slides view.' };
    powerpoint = Buffer.from(bytes).toString('base64');
  } else if (view === 'overview') {
    const { width, height } = pages[0].geometry;
    images.push(
      (await overview(resolved, { width, height, render: { catalogs, fonts } })).toString('base64'),
    );
  } else
    for (let page = start; page <= end; page++) {
      const bytes = await toPng(resolved, page, { catalogs, fonts, scale: 0.75 });
      images.push(Buffer.from(bytes).toString('base64'));
    }
  return {
    images,
    powerpoint,
    checks: [
      ...pages.flatMap(audit),
      ...result.findings
        .filter(
          (f) =>
            !(f.category === 'layout' && measured.has(f.path.slice(1).replaceAll('/', '.'))) &&
            !(
              ['opf/missing-slide-title', 'opf/empty-slide'].includes(f.ruleId) &&
              resolved.slides[f.slide]?.shapes?.some((s) => s.text)
            ),
        )
        .map(({ path, message }) => ({ path, message })),
    ].slice(0, 40),
    font_substitutions: Object.fromEntries(
      fonts.substitutions.map(({ requestedFamily, resolvedFamily }) => [requestedFamily, resolvedFamily]),
    ),
  };
}
async function run() {
  if (template) return importTemplate();
  if (topic) return reference(topic);
  return render(document, start, view);
}
console.log(JSON.stringify(await run()));
