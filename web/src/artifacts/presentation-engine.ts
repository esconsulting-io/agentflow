import type { LoadBrandFonts } from '../lib/brand-fonts';
import { captureFigure, figureMetrics } from '@es-agentflow/acorn-ui-elements';
import { gallery } from '@openpresentation/gallery';
import { toSvg } from '@openpresentation/opf-render';
import { loadFonts, lazyFontEntries, lazyFontList } from '@openpresentation/opf-render/fonts-browser';
import { readFailure } from '../lib/read-recovery';
import type { Deck, ResolveFigure } from './deck';

const fontBase = '../../node_modules/@openpresentation/opf-render/';
const urls = import.meta.glob<string>(
  [
    '../../node_modules/@openpresentation/opf-render/fonts/**/*.ttf',
    '../../node_modules/@expo-google-fonts/noto-sans*/{400Regular,700Bold}*/*.ttf',
  ],
  {
    eager: true,
    query: '?url',
    import: 'default',
  },
);
const catalogs = [gallery];

async function figure(id: string, resolve: ResolveFigure, signal: AbortSignal) {
  const embed = await resolve(id, signal);
  if (embed.kind === 'table') {
    const { columns, rows } = embed.value;
    return {
      table: {
        columns: columns.map((c) => c.label),
        rows: rows.map((r) => r.cells.map((c) => (c && typeof c === 'object' ? c.text : String(c ?? '')))),
      },
    };
  }
  if (embed.kind === 'metric' || embed.kind === 'kpis')
    return { list: figureMetrics(embed).map((m) => ({ text: m.display, description: m.title })) };
  return { image: { src: await captureFigure(embed, 1440, 810), alt: embed.title } };
}

export async function prepare(
  deck: Deck,
  resolve: ResolveFigure,
  signal: AbortSignal,
  loadBrandFonts?: LoadBrandFonts,
) {
  const failures: { retryable: boolean }[] = [];
  const replacements = new Map<string, Awaited<ReturnType<typeof figure>> | { text: string }>();
  await Promise.all(
    Object.keys(deck.snapshots ?? {}).map(async (id) => {
      const src = id.startsWith('art_') ? 'artifact:' + id : 'file:' + id;
      try {
        replacements.set(src, await figure(id, resolve, signal));
      } catch (e) {
        signal.throwIfAborted();
        failures.push(readFailure(e));
        replacements.set(src, { text: 'Figure unavailable' });
      }
    }),
  );
  const families = new Set<string>();
  const doc = JSON.parse(JSON.stringify(deck.document), (key, value) => {
    if (key === 'fontFamily' || key === 'fontScheme') {
      for (const family of key === 'fontFamily' ? [value] : Object.values(value ?? {})) {
        if (typeof family === 'string' && family.length > 0 && family.length <= 120 && families.size < 8)
          families.add(family);
      }
    }
    const block = replacements.get(value?.image?.src);
    if (block && 'image' in block && block.image) {
      const image = block.image;
      return { ...value, image: { alt: image.alt, ...value.image, src: image.src } };
    }
    if (block) {
      delete value.image;
      return { ...value, ...block };
    }
    return value;
  });
  const labels = doc.slides.map((slide: Record<string, unknown>) => {
    const text: string[] = [];
    JSON.stringify(slide, (key, value) => {
      if (key === 'image') {
        if (value?.alt) text.push(value.alt);
        return undefined;
      }
      if (
        ['src', 'region', 'type', 'id', 'layout', 'notes', 'design', 'style', 'source', 'highlight'].includes(
          key,
        )
      )
        return undefined;
      if (typeof value === 'string' || typeof value === 'number') text.push(String(value));
      return value;
    });
    return text.join(' ') || deck.title;
  });
  const brand = families.size && loadBrandFonts ? await loadBrandFonts([...families], signal) : [];
  const fonts = await loadFonts({
    substitutionPolicy: 'visual',
    fallbackFamily: 'Inter',
    signal,
    faces: [
      ...brand.map((face) => ({ ...face, license: 'tenant-editable' })),
      ...lazyFontEntries(
        { baseUrl: fontBase },
        lazyFontList().filter((f) => f.family === 'Inter' && f.weight === 400 && !f.italic),
      ),
    ],
    lazyFontsBaseUrl: fontBase,
    scriptBaseUrl: '../../node_modules/@expo-google-fonts/',
    fetch: (path, init) => {
      const url = urls[String(path)];
      if (!url) throw new Error('Missing presentation font ' + path);
      return fetch(url, init);
    },
  });
  try {
    await fonts.ensure(doc, { catalogs });
    const pages = await Promise.all(
      toSvg(doc, { fonts, catalogs, text: 'paths' }).map(async (svg) => {
        const image = new Image();
        image.src = URL.createObjectURL(new Blob([svg], { type: 'image/svg+xml' }));
        try {
          await image.decode();
          return image;
        } finally {
          URL.revokeObjectURL(image.src);
        }
      }),
    );
    return {
      failures,
      pages,
      labels,
      dispose: () => fonts.dispose(),
      async download() {
        const { toPptx } = await import('@openpresentation/opf-pptx');
        // OPF exports the requested theme names even when preview had to substitute a font.
        const scheme = doc.design?.fontScheme;
        let output = doc;
        if (scheme && fonts.substitutions.length) {
          const families = new Map(fonts.substitutions.map((s) => [s.requestedFamily, s.resolvedFamily]));
          const fontScheme = { ...scheme };
          for (const role of ['heading', 'body']) {
            if (families.has(scheme[role])) fontScheme[role] = families.get(scheme[role]);
          }
          output = { ...doc, design: { ...doc.design, fontScheme } };
        }
        const bytes = await toPptx(output, { fonts, catalogs, embedFonts: 'open' });
        const link = document.createElement('a');
        link.download = deck.title.replace(/[^\p{L}\p{N} _-]/gu, '_') + '.pptx';
        link.href = URL.createObjectURL(
          new Blob([new Uint8Array(bytes)], {
            type: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
          }),
        );
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
      },
    };
  } catch (e) {
    fonts.dispose();
    throw e;
  }
}
