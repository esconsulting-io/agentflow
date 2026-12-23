import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { lstatSync, readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { extname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import tseslint from 'typescript-eslint';
import vueParser from 'vue-eslint-parser';
import ts from 'typescript';

const root = fileURLToPath(new URL('../', import.meta.url));
const baselinePath = new URL('./comment-baseline.json', import.meta.url);
const { parse, NodeTypes } = createRequire(import.meta.resolve('vue'))('@vue/compiler-dom');
const tsParser = tseslint.parser;
const tokenizeCss = createRequire(import.meta.resolve('stylelint'))('postcss/lib/tokenize');
const extensions = new Set(['.ts', '.mts', '.cts', '.tsx', '.js', '.mjs', '.cjs', '.jsx',
  '.vue', '.css', '.html', '.svg', '.py', '.jsonc']);

function scriptComments(source, jsx) {
  return tsParser.parseForESLint(source, {
    comment: true,
    range: true,
    sourceType: 'module',
    ecmaFeatures: { jsx },
  }).ast.comments.map(comment => comment.range);
}

function digest(source) {
  return createHash('sha256').update(source).digest('base64url');
}

function cssComments(source) {
  const tokenizer = tokenizeCss({ css: source });
  const ranges = [];
  while (!tokenizer.endOfFile()) {
    const [type, , start, end] = tokenizer.nextToken();
    if (type === 'comment') ranges.push([start, end + 1]);
  }
  return ranges;
}

function vueComments(source, path) {
  const { ast, services } = vueParser.parseForESLint(source, {
    filePath: path, parser: tsParser, comment: true, range: true,
  });
  const document = services.getDocumentFragment();
  const ranges = [...ast.comments, ...document.comments].map(comment => comment.range);
  for (const node of document.children) {
    if (node.type !== 'VElement' || node.name !== 'style' || !node.endTag) continue;
    const start = node.startTag.range[1];
    const end = node.endTag.range[0];
    ranges.push(...cssComments(source.slice(start, end)).map(([from, to]) => [start + from, start + to]));
  }
  return ranges;
}

function markupComments(source) {
  const ranges = [];
  const document = parse(source, { parseMode: 'html', comments: true });
  function visit(node) {
    if (node.type === NodeTypes.COMMENT) {
      ranges.push([node.loc.start.offset, node.loc.end.offset]);
      return;
    }
    if (node.type === NodeTypes.ELEMENT && ['script', 'style'].includes(node.tag)) {
      const body = node.children[0]?.loc;
      const type = node.props.find(prop => prop.name === 'type')?.value?.content;
      if (!body || (node.tag === 'script' && type && !/^(module|(?:text|application)\/(?:java|ecma)script)$/.test(type))) return;
      const lang = node.props.find(prop => prop.name === 'lang')?.value?.content;
      const comments = node.tag === 'script' ? scriptComments(body.source, /^(jsx|tsx)$/.test(lang)) : cssComments(body.source);
      ranges.push(...comments.map(([start, end]) => [start + body.start.offset, end + body.start.offset]));
      return;
    }
    node.children?.forEach(visit);
  }
  visit(document);
  return ranges;
}

function jsonComments(source) {
  const scanner = ts.createScanner(ts.ScriptTarget.Latest, false, ts.LanguageVariant.Standard, source);
  const ranges = [];
  for (let token = scanner.scan(); token !== ts.SyntaxKind.EndOfFileToken; token = scanner.scan()) {
    if (token === ts.SyntaxKind.SingleLineCommentTrivia || token === ts.SyntaxKind.MultiLineCommentTrivia) {
      ranges.push([scanner.getTokenStart(), scanner.getTokenEnd()]);
    }
  }
  return ranges;
}

function pythonComments(files) {
  if (!files.length) return {};
  const script = `
import json, sys, tokenize

def offset(source, position):
    line, column = position
    lines = source.splitlines(keepends=True)
    prefix = ''.join(lines[:line-1]) + lines[line-1][:column]
    return len(prefix.encode('utf-16-le')) // 2

result = {}
for path in json.load(sys.stdin):
    with open(path, encoding='utf-8', newline='') as file:
        source = file.read()
    with open(path, encoding='utf-8', newline='') as file:
        result[path] = [[offset(source, token.start), offset(source, token.end)]
                        for token in tokenize.generate_tokens(file.readline)
                        if token.type == tokenize.COMMENT]
json.dump(result, sys.stdout)
`;
  return JSON.parse(execFileSync('python3', ['-c', script], {
    cwd: root,
    input: JSON.stringify(files),
    encoding: 'utf8',
    maxBuffer: 8 * 1024 * 1024,
  }));
}

function listComments() {
  const paths = execFileSync('git', ['ls-files', '-z', '--cached', '--others', '--exclude-standard'], {
    cwd: root,
    encoding: 'utf8',
    maxBuffer: 8 * 1024 * 1024,
  }).split('\0');
  const files = [...new Set(paths)].filter(path => extensions.has(extname(path)) && !path.startsWith('vendor/')
    && lstatSync(join(root, path), { throwIfNoEntry: false })?.isFile()).sort();
  const python = pythonComments(files.filter(path => extname(path) === '.py'));
  return files.flatMap(path => {
    const source = readFileSync(join(root, path), 'utf8');
    const extension = extname(path);
    let ranges;
    try {
      if (extension === '.py') ranges = python[path];
      else if (extension === '.css') ranges = cssComments(source);
      else if (extension === '.jsonc') ranges = jsonComments(source);
      else if (extension === '.vue') ranges = vueComments(source, path);
      else if (extension === '.html' || extension === '.svg') ranges = markupComments(source);
      else ranges = scriptComments(source, extension.endsWith('x'));
    } catch (error) {
      throw new Error(`${path}: ${error.message}`, { cause: error });
    }
    return ranges.sort(([a], [b]) => a - b).map(([start, end]) => ({
      path,
      line: source.slice(0, start).split(/\r\n|\n|\r/).length,
      start,
      end,
      text: source.slice(start, end),
    }));
  });
}

function takeAllowance(allowed, fingerprint) {
  const index = allowed.indexOf(fingerprint);
  if (index < 0) return false;
  allowed.splice(index, 1);
  return true;
}

function checkBaselineGrowth(baseline, base) {
  const git = args => execFileSync('git', args, { cwd: root, encoding: 'utf8', maxBuffer: 8 * 1024 * 1024 });
  const commit = git(['rev-parse', '--verify', '--end-of-options', `${base}^{commit}`]).trim();
  const path = 'scripts/comment-baseline.json';
  if (!git(['ls-tree', '--name-only', commit, '--', path])) return;
  const previous = JSON.parse(git(['show', `${commit}:./${path}`]));
  for (const [file, fingerprints] of Object.entries(baseline)) {
    const allowed = previous[file] ?? [];
    if (fingerprints.some(fingerprint => !takeAllowance(allowed, fingerprint))) {
      throw new Error(`Comment baseline grew for ${file}`);
    }
  }
}

function formatBaseline(baseline) {
  const rows = Object.entries(baseline).map(([file, fingerprints]) =>
    `  ${JSON.stringify(file)}: ${JSON.stringify(fingerprints)}`);
  return rows.length ? `{\n${rows.join(',\n')}\n}\n` : '{}\n';
}

function checkComments(comments, prune, base) {
  const baseline = JSON.parse(readFileSync(baselinePath, 'utf8'));
  if (base) checkBaselineGrowth(baseline, base);
  const used = Object.create(null);
  let violations = 0;
  for (const [path, entries] of Map.groupBy(comments, comment => comment.path)) {
    const allowed = [...(baseline[path] ?? [])];
    used[path] = [];
    for (const { line, text } of entries) {
      if (/\b(?:eslint|stylelint)-disable(?:-next-line|-line)?\b/.test(text)) continue;
      const fingerprint = digest(text);
      if (takeAllowance(allowed, fingerprint)) {
        used[path].push(fingerprint);
      } else {
        console.error(`${path}:${line}: Remove the comment and record non-obvious decisions in an ADR.`);
        violations++;
      }
    }
  }
  if (violations) return 1;
  const obsolete = Object.keys(baseline).some(path => baseline[path].length !== (used[path]?.length ?? 0));
  if (!obsolete) return 0;
  if (prune) {
    writeFileSync(baselinePath, formatBaseline(used));
    return 0;
  }
  console.error('The comment baseline can shrink. Run pnpm lint:comments --prune.');
  return 1;
}

const args = process.argv.slice(2);
const base = args.find(arg => arg.startsWith('--base='))?.slice('--base='.length);
if (args.some(arg => !['--inventory', '--prune'].includes(arg) && !arg.startsWith('--base='))) {
  throw new Error('Expected --inventory, --prune, or --base=<revision>');
}
const comments = listComments();
if (args.includes('--inventory')) console.log(JSON.stringify(comments, null, 2));
else process.exitCode = checkComments(comments, args.includes('--prune'), base);
