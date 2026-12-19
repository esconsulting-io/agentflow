import htmlSyntax from 'postcss-html';
import { compositionContract, rootCompositionMarkers } from '../ui-compositions.mjs';
import { routedViews } from '../../src/lib/routed-views.ts';
import { agentLabBreadcrumbHeader } from '../../src/lib/workspace-navigation.ts';

const isElement = node => node?.type === 'VElement';
const normalizeTag = name => name.replace(/-/g, '').toLowerCase();
const tag = node => normalizeTag(node.rawName);
const elements = node => node.children.filter(isElement);

function attribute(node, name) {
  return node.startTag.attributes.find(attr => attr.directive
    ? attr.key.name.name === 'bind' && attr.key.argument?.name === name
    : attr.key.name === name);
}

function literal(attr) {
  if (!attr?.directive) return attr?.value?.value;
  const expression = attr.value?.expression;
  return expression?.type === 'Literal' ? expression.value : undefined;
}

function slot(node) {
  const directive = node.startTag.attributes.find(attr => attr.directive && attr.key.name.name === 'slot');
  return directive?.key.argument?.name ?? literal(attribute(node, 'slot'));
}

function slotNames(node) {
  const name = slot(node);
  if (name) return [name];
  const expression = attribute(node, 'slot')?.value?.expression;
  if (expression?.type !== 'ConditionalExpression') return [];
  return [expression.consequent, expression.alternate]
    .filter(branch => branch.type === 'Literal' && typeof branch.value === 'string')
    .map(branch => branch.value);
}

function vueRule(messages, visit) {
  return {
    meta: { type: 'problem', schema: [], messages },
    create(context) {
      return context.sourceCode.parserServices.defineTemplateBodyVisitor?.({
        VElement: node => visit(node, context),
      }) ?? {};
    },
  };
}

const sharedTaskSurfaceTags = new Set(['createdialog', 'createdrawer']);
const rawTaskSurfaceTags = new Set(['acorndialog', 'acorndrawer']);
const confirmationSurfaceTags = new Set(['acornconfirmationdialog', 'discardchangesdialog']);

const noTaskFooterDismissal = vueRule({
  dismiss: 'Put dismissal in the header Close control. Keep the task footer for actions that advance or commit work.',
  replaceFooter: 'Use footer-actions to supply buttons. The shared task surface owns the footer.',
}, (node, context) => {
  if (tag(node) === 'template' && slot(node) === 'footer' && isElement(node.parent) && sharedTaskSurfaceTags.has(tag(node.parent))) {
    context.report({ node, messageId: 'replaceFooter' });
    return;
  }
  if (tag(node) !== 'button') return;
  const dismisses = attribute(node, 'data-acorn-dialog-close') || attribute(node, 'data-acorn-drawer-close')
    || /^\s*(cancel|close)\s*$/i.test(node.children.filter(child => child.type === 'VText').map(child => child.value).join(''));
  if (!dismisses) return;
  let insideFooter = false;
  for (let parent = node.parent; isElement(parent); parent = parent.parent) {
    if (confirmationSurfaceTags.has(tag(parent)) || attribute(parent, 'data-acorn-confirmation-dialog-content')) return;
    insideFooter ||= tag(parent) === 'footer' || slot(parent) === 'footer-actions';
    if (sharedTaskSurfaceTags.has(tag(parent))) {
      if (insideFooter) context.report({ node, messageId: 'dismiss' });
      return;
    }
    if (rawTaskSurfaceTags.has(tag(parent))) {
      const parts = elements(parent).flatMap(elements);
      const hasForm = part => tag(part) === 'form' ||
        (!sharedTaskSurfaceTags.has(tag(part)) && !rawTaskSurfaceTags.has(tag(part)) &&
          !confirmationSurfaceTags.has(tag(part)) && elements(part).some(hasForm));
      const hasExplicitHeaderClose = parts.filter(part => tag(part) === 'header')
        .flatMap(elements).some(part => [part, ...elements(part)].some(control =>
          attribute(control, 'data-acorn-dialog-close') || attribute(control, 'data-acorn-drawer-close')));
      if (insideFooter && hasExplicitHeaderClose && parts.some(hasForm)) context.report({ node, messageId: 'dismiss' });
      return;
    }
  }
});

const dialogCloseUsesHeaderIcon = {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      hidden: 'Keep the dialog’s header Close icon. Use AcornConfirmationDialog for distinct confirmation outcomes.',
      position: 'Put the dialog’s Close button in its content header. Reserve the footer for task actions.',
      icon: 'Use an icon-only Close button with an accessible name in the dialog header.',
    },
  },
  create(context) {
    return {
      'Program:exit'(program) {
        if (!program.templateBody) return;
        const { components } = setupBindings(program);
        const nameOf = node => components.get(tag(node)) ?? tag(node);

        function inspect(node, dialog, header) {
          const name = nameOf(node);
          if (name === 'acornconfirmationdialog') dialog = header = null;
          if (name === 'acorndialog') {
            dialog = node;
            header = null;
            const hide = attribute(node, 'hide-header-close');
            if (hide && (!hide.directive || [true, ''].includes(literal(hide)))) {
              const header = elements(node).filter(child => attribute(child, 'data-acorn-dialog-content'))
                .flatMap(elements).find(child => nameOf(child) === 'header');
              const containsClose = part => Boolean(attribute(part, 'data-acorn-dialog-close')) || elements(part).some(containsClose);
              if (!header || !containsClose(header)) context.report({ node: hide, messageId: 'hidden' });
            }
          }
          if (dialog && name === 'header' && isElement(node.parent) && attribute(node.parent, 'data-acorn-dialog-content')) {
            header = node;
          }
          if (dialog && attribute(node, 'data-acorn-dialog-close')) {
            const hasLabel = ['aria-label', 'aria-labelledby'].some(key => {
              const label = attribute(node, key);
              const value = literal(label);
              return typeof value === 'string' ? !!value.trim() : Boolean(label?.value?.expression);
            });
            const icon = elements(node).some(child => attribute(child, 'data-acorn-button-icon') || ['svg', 'appicon'].includes(nameOf(child)));
            const visibleText = node.children.some(child => child.type === 'VText' && child.value.trim() ||
              child.type === 'VExpressionContainer' && child.expression);

            if (!header) context.report({ node, messageId: 'position' });
            else if (name !== 'button' || !hasLabel || !icon || visibleText) context.report({ node, messageId: 'icon' });
          }
          for (const child of elements(node)) inspect(child, dialog, header);
        }

        inspect(program.templateBody, null, null);
      },
    };
  },
};

const navigationToggleIsLeading = vueRule({
  trailing: 'Place the application navigation toggle in the leading heading or breadcrumbs slot of SurfaceHeader.',
}, (node, context) => {
  if (tag(node) !== 'appicon' || literal(attribute(node, 'name')) !== 'navigation.menu') return;
  let child = node;
  for (let parent = node.parent; isElement(parent); child = parent, parent = parent.parent) {
    if (tag(parent) !== 'acornsurfaceheader') continue;
    const names = slotNames(child);
    if (!names.length || names.some(name => !['heading', 'breadcrumbs'].includes(name))) context.report({ node, messageId: 'trailing' });
    return;
  }
});

const layoutTags = new Set(['template', 'div', 'acornstack', 'acornbox']);
const isHeading = node => /^(h[1-6]|acornheading)$/.test(tag(node));

function startsRegion(node) {
  return isHeading(node) || /(?:collection|section|workspace|table)$/.test(tag(node)) ||
    (tag(node) === 'template' && !slot(node) && elements(node).some(startsRegion));
}

function isPageBody(node) {
  for (let parent = node.parent; isElement(parent); parent = parent.parent) {
    const name = tag(parent);
    const slotName = slot(parent);
    if (name === 'acornmaincontent' || name === 'main') return true;
    if (slotName === 'main-content' && isElement(parent.parent) && tag(parent.parent) === 'acornmainworkarea') return true;
    if (slotName || attribute(parent, 'aria-label') || attribute(parent, 'aria-labelledby') || !layoutTags.has(name)) return false;
  }
  return false;
}

const supportingCopyHasAnAnchor = vueRule({
  unanchored: 'Group supporting copy with its heading, control or state. Avoid loose copy before an independent page region.',
}, (node, context) => {
  const name = tag(node);
  if (name !== 'p' && name !== 'acorntext') return;
  if (name === 'acorntext' && !elements(node).some(child => tag(child) === 'p')) return;
  const role = literal(attribute(node, 'role'));
  const live = literal(attribute(node, 'aria-live'));
  if (role === 'alert' || role === 'status' || live === 'polite' || live === 'assertive' || !isPageBody(node)) return;

  const siblings = elements(node.parent);
  const index = siblings.indexOf(node);
  const precedingRegion = siblings.slice(0, index).findLast(startsRegion);
  if (precedingRegion && isHeading(precedingRegion)) return;
  if (siblings.slice(index + 1).some(startsRegion)) context.report({ node, messageId: 'unanchored' });
});

const scopes = new Set(['app', 'workspace', 'object', 'section']);
const headerSlots = new Map([
  ['acornsurfaceheader', new Set(['heading', 'breadcrumbs', 'description', 'actions'])],
  ['acorncontentsection', new Set(['heading', 'description', 'actions'])],
]);
const headerTags = new Set(['header', 'acornnavigation', ...headerSlots.keys()]);

function enclosingHeaderScope(node) {
  let child = node;
  for (let parent = node.parent; isElement(parent); parent = parent.parent) {
    const name = tag(parent);
    const scope = attribute(parent, 'data-header-scope');
    if (scope || headerTags.has(name) || name === 'acorncollection') {
      const slots = headerSlots.get(name);
      return !slots || slots.has(slot(child)) ? literal(scope) : undefined;
    }
    if (name !== 'template' || slot(parent)) child = parent;
  }
}

const metadataMatchesHeaderScope = vueRule({
  invalidScope: 'Use a static {{ attribute }} of app, workspace, object or section.',
  invalidHeader: 'Declare data-header-scope on a header or navigation region.',
  scopeMismatch: 'Place {{ scope }} metadata in a header region with data-header-scope="{{ scope }}".',
}, (node, context) => {
  const headerScope = attribute(node, 'data-header-scope');
  if (headerScope) {
    if (!scopes.has(literal(headerScope))) {
      context.report({ node: headerScope, messageId: 'invalidScope', data: { attribute: 'data-header-scope' } });
    } else if (!headerTags.has(tag(node)) && tag(node) !== 'nav') {
      context.report({ node: headerScope, messageId: 'invalidHeader' });
    }
  }

  const metadataScope = attribute(node, 'data-metadata-scope');
  if (!metadataScope) return;
  const scope = literal(metadataScope);
  if (!scopes.has(scope)) {
    context.report({ node: metadataScope, messageId: 'invalidScope', data: { attribute: 'data-metadata-scope' } });
    return;
  }

  if (enclosingHeaderScope(node) !== scope) {
    context.report({ node: metadataScope, messageId: 'scopeMismatch', data: { scope } });
  }
});

function declaredViewRule(schema, messages, verify) {
  return {
    meta: { type: 'problem', schema: [schema], messages },
    create(context) {
      if (!context.options.length) return {};
      return {
        'Program:exit'(program) {
          const template = program.templateBody;
          if (!template) return;
          const visit = node => [node, ...elements(node).flatMap(visit)];
          verify(context, template, visit(template), context.options[0]);
        },
      };
    },
  };
}

const requireDeclaredViewRegions = declaredViewRule(
  {
    type: 'object',
    properties: { tabs: { type: 'boolean' }, header: { enum: ['required', 'optional', 'omitted'] } },
    required: ['tabs', 'header'],
    additionalProperties: false,
  },
  {
    owner: 'Use AcornPageContent for the declared view.',
    needTabs: 'Supply the declared page tabs.',
    noTabs: 'This view declaration uses a tabless content body.',
    needHeader: 'Supply the declared view SurfaceHeader in the surface-header slot.',
    noHeader: 'This view declaration omits its SurfaceHeader.',
  },
  (context, template, nodes, definition) => {
    const owner = nodes.find(node => tag(node) === 'acornpagecontent');
    if (!owner) {
      context.report({ node: template, messageId: 'owner' });
      return;
    }
    const tabs = attribute(owner, 'tabs');
    const empty = tabs?.value?.expression?.type === 'ArrayExpression' && tabs.value.expression.elements.length === 0;
    if (definition.tabs && (!tabs || empty)) context.report({ node: owner, messageId: 'needTabs' });
    if (!definition.tabs && tabs && !empty) context.report({ node: owner, messageId: 'noTabs' });
    const header = elements(owner).find(child => slot(child) === 'surface-header');
    if (definition.header === 'required' && !header) context.report({ node: owner, messageId: 'needHeader' });
    if (definition.header === 'omitted' && header) context.report({ node: header, messageId: 'noHeader' });
  },
);

const requireDeclaredDataStates = declaredViewRule(
  { type: 'array', items: { type: 'string', minLength: 1 }, uniqueItems: true },
  {
    missing: 'Bind the declared view state {{ value }} to AcornViewResult.',
    recovery: 'Wire recovery for the declared view state {{ value }}.',
  },
  (context, template, nodes, declared) => {
    const feedback = nodes.filter(node => tag(node) === 'acornviewresult');
    for (const value of declared) {
      const owner = feedback.find(node => attribute(node, 'value')?.value?.expression?.name === value);
      if (!owner) context.report({ node: template, messageId: 'missing', data: { value } });
      else if (!owner.startTag.attributes.some(attr => attr.directive && attr.key.name.name === 'on'
        && attr.key.argument?.name === 'view-result-action-request')) {
        context.report({ node: owner, messageId: 'recovery', data: { value } });
      }
    }
  },
);

const requireDeclaredReportRegion = declaredViewRule(
  { enum: ['AcornPageContent', 'AcornViewResult', 'AcornStack', 'section'] },
  { reportRegion: 'Mark the report owner {{ owner }} with data-composition-type="report".' },
  (context, template, nodes, owner) => {
    const region = nodes.find(node => literal(attribute(node, 'data-composition-type')) === 'report');
    if (!region || tag(region) !== owner.toLowerCase()) {
      context.report({ node: region ?? template, messageId: 'reportRegion', data: { owner } });
    }
  },
);

function alwaysRendered(node) {
  return !node.startTag.attributes.some(attr => attr.directive
    ? ['if', 'else-if', 'else', 'show'].includes(attr.key.name.name) ||
      (attr.key.name.name === 'bind' && attr.key.argument?.name === 'hidden')
    : attr.key.name === 'hidden');
}

function suppliesSurfaceHeader(header) {
  return header && tag(header) === 'acornsurfaceheader' && alwaysRendered(header) &&
    elements(header).some(child => slotNames(child).some(name => ['heading', 'breadcrumbs', 'actions', 'description', 'content'].includes(name)));
}

function isHeadingElement(node) {
  if (/^h[1-6]$/.test(tag(node))) return true;
  const choice = tag(node) === 'component' && attribute(node, 'is')?.value?.expression;
  return choice?.type === 'ConditionalExpression' && [choice.consequent, choice.alternate]
    .every(branch => branch.type === 'Literal' && /^h[1-6]$/.test(branch.value));
}

function visibleHeading(nodes) {
  for (const node of nodes.filter(alwaysRendered)) {
    if (isHeadingElement(node) && hasHeadingLabel(node)) return node;
    const heading = visibleHeading(elements(node));
    if (heading) return heading;
  }
}

function hasHeadingLabel(node) {
  return node.children.some(child => {
    if (child.type === 'VText') return Boolean(child.value.trim());
    if (child.type === 'VExpressionContainer') return Boolean(child.expression);
    return isElement(child) && alwaysRendered(child) && hasHeadingLabel(child);
  });
}

function compositionBinding(declaration) {
  return memberBinding(declaration?.value?.expression);
}

function memberBinding(node) {
  const properties = [];
  if (node?.type === 'ChainExpression') node = node.expression;
  while (node?.type === 'MemberExpression' && !node.computed && node.property.type === 'Identifier') {
    properties.unshift(node.property.name);
    node = node.object;
  }
  return node?.type === 'Identifier' ? [node.name, ...properties].join('.') : undefined;
}

const requireCompositionContract = declaredViewRule(
  { type: 'object', properties: { view: { type: 'string' }, type: { type: 'string' } }, required: ['view', 'type'], additionalProperties: false },
  {
    missing: 'Declare the routed composition using data-composition-type.',
    duplicate: 'Declare one root composition for this routed view.',
    unknown: 'Bind the MainWorkArea composition to its registered route type.',
    header: 'Place one AcornSurfaceHeader above the AcornMainContent inset in this collection’s main-content slot.',
    navigationHeader: 'Place a separate AcornSurfaceHeader for the area in the navigation-header slot when using section navigation.',
  },
  (context, template, _nodes, definition) => {
    const markers = rootCompositionMarkers(template);
    if (!markers.length) {
      context.report({ node: template, messageId: 'missing' });
      return;
    }
    const [marker, duplicate] = markers;
    if (duplicate) {
      context.report({ node: duplicate.attribute, messageId: 'duplicate' });
      return;
    }
    const { node, attribute: declaration } = marker;
    const view = routedViews[definition.view];
    const binding = `routedViews.${definition.view}`;
    if (compositionBinding(declaration) !== `${binding}.type`) {
      context.report({ node: marker.attribute, messageId: 'unknown' });
      return;
    }
    if (compositionContract(definition.type, view.placement)?.surfaceHeader !== 'required') return;
    const slots = elements(node);
    const navigationHeader = slots.find(child => slot(child) === 'navigation-header');
    const hasSectionNavigation = slots.some(child => slot(child) === 'section-navigation');
    if (hasSectionNavigation && (!navigationHeader || !elements(navigationHeader).some(suppliesSurfaceHeader))) {
      context.report({ node, messageId: 'navigationHeader' });
    }
    const body = slots.find(child => slot(child) === 'main-content');
    const regions = body ? elements(body) : [];
    const headers = regions.filter(region => tag(region) === 'acornsurfaceheader');
    const content = regions.findIndex(region => tag(region) === 'acornmaincontent');
    const [header] = headers;
    if (headers.length !== 1 || content < 0 || regions.indexOf(header) >= content || !suppliesSurfaceHeader(header)) {
      context.report({ node, messageId: 'header' });
    }
  },
);

const requireSectionNavigationHeaders = declaredViewRule(
  { enum: ['layout', 'host'] },
  {
    mount: 'Render the registered view and main content inside WorkspaceSectionLayout.',
    layout: 'Supply MainWorkArea with the registered shell layout and its navigation and body slots.',
    navigation: 'Render WorkspaceSectionLinks as the default for the section-navigation slot.',
    area: 'Supply an always-rendered area SurfaceHeader and heading above the section navigation.',
    view: 'Supply an always-rendered view SurfaceHeader with an icon and heading above the inset body.',
  },
  (context, template, nodes, mode) => {
    const hasLayoutSlots = slots => slots.has('section-navigation') && slots.has('main-content');
    const layoutSlots = node => new Map(elements(node).map(child => [slot(child), child]));
    if (mode === 'host') {
      const mount = nodes.find(node => {
        const slots = layoutSlots(node);
        if (!slots.has('main-content')) return false;
        if (tag(node) === 'workspacesectionlayout') {
          return ['shell', 'view', 'active-page', 'link'].every(name => attribute(node, name)) &&
            !slots.has('navigation-header') && !slots.has('surface-header');
        }
        const binding = tag(node) === 'component' && attribute(node, 'is')?.value?.expression;
        const selector = binding?.type === 'TSAsExpression' ? binding.expression : binding;
        return selector?.type === 'ConditionalExpression' && [selector.consequent, selector.alternate]
          .some(branch => branch.type === 'Identifier' && branch.name === 'WorkspaceSectionLayout');
      });
      if (!mount) context.report({ node: template, messageId: 'mount' });
      return;
    }

    const composition = node => attribute(node, 'data-composition-type');
    const layout = nodes.find(node => tag(node) === 'acornmainworkarea' && composition(node));
    const slots = layout && layoutSlots(layout);
    const marker = layout && (literal(composition(layout)) ?? compositionBinding(composition(layout)));
    const variantAttribute = layout && attribute(layout, 'variant');
    const variant = literal(variantAttribute) ?? compositionBinding(variantAttribute);
    if (!layout || !alwaysRendered(layout) || !marker ||
      (marker !== 'shell-navigation' && !marker.endsWith('.type')) ||
      variant !== marker ||
      !hasLayoutSlots(slots)) {
      context.report({ node: layout ?? template, messageId: 'layout' });
      return;
    }
    const navigation = slots.get('section-navigation');
    const fallback = elements(navigation).find(child =>
      tag(child) === 'slot' && literal(attribute(child, 'name')) === 'section-navigation');
    const rendersLinks = node => alwaysRendered(node) &&
      (tag(node) === 'workspacesectionlinks' || elements(node).some(rendersLinks));
    if (!fallback || !rendersLinks(fallback)) context.report({ node: navigation, messageId: 'navigation' });
    const area = slots.get('navigation-header');
    const view = slots.get('surface-header');
    const headerChildren = region => {
      const header = region && alwaysRendered(region) && elements(region).find(suppliesSurfaceHeader);
      return header ? elements(header).filter(alwaysRendered) : [];
    };
    const areaHeading = visibleHeading(headerChildren(area).filter(child => slot(child) === 'heading'));
    if (!areaHeading) context.report({ node: area ?? layout, messageId: 'area' });
    const hasIcon = heading => heading && elements(heading).some(icon =>
      tag(icon) === 'appicon' && alwaysRendered(icon) && attribute(icon, 'name') && attribute(icon, 'data-acorn-heading-icon'));
    const viewHeading = headerChildren(view).some(child => {
      const names = slotNames(child);
      if (names.length === 1 && names[0] === 'heading') return hasIcon(visibleHeading([child]));
      if (!names.includes('breadcrumbs')) return false;
      if (names.length === 1) return tag(child) === 'acornbreadcrumb' || elements(child).some(node => tag(node) === 'acornbreadcrumb' && alwaysRendered(node));
      const [breadcrumb, heading] = elements(child).filter(node => tag(node) === 'acornbreadcrumb' || tag(node) === 'acornheading');
      return breadcrumb && heading && tag(breadcrumb) === 'acornbreadcrumb' && tag(heading) === 'acornheading' &&
        hasIcon(visibleHeading(elements(breadcrumb))) && hasIcon(visibleHeading(elements(heading)));
    });
    if (!viewHeading) context.report({ node: view ?? layout, messageId: 'view' });
  },
);

const requireAgentLabLayout = declaredViewRule(
  { type: 'string' },
  {
    mount: 'Render this route’s content inside AgentLabLayout for {{ page }}.',
    collectionOwner: 'Bind the inset collection owner to its registered collection composition.',
  },
  (context, template, nodes, page) => {
    const view = routedViews[page];
    const layouts = nodes.filter(node => tag(node) === 'agentlablayout' && literal(attribute(node, 'active-page')) === page);
    const [layout] = layouts;
    const ownsContent = context.filename.replaceAll('\\', '/').endsWith(`/${view.file}`);
    const content = normalizeTag(view.file.split('/').at(-1).replace(/\.vue$/, ''));
    const mountedContent = ownsContent
      ? elements(layout ?? template).some(child => ['acornmaincontent', 'acornpagecontent'].includes(tag(child)))
      : nodes.filter(node => tag(node) === content).length === 1 && elements(layout ?? template).some(child => tag(child) === content);
    if (layouts.length !== 1 || !mountedContent) {
      context.report({ node: layout ?? template, messageId: 'mount', data: { page } });
      return;
    }
    if (view.type === 'collection' && !elements(layout).some(child =>
      tag(child) === 'acornmaincontent' && compositionBinding(attribute(child, 'data-composition-type')) === `routedViews.${page}.type`)) {
      context.report({ node: layout, messageId: 'collectionOwner' });
    }
  },
);

function unwrapType(node) {
  while (node?.type === 'TSAsExpression' || node?.type === 'TSSatisfiesExpression') node = node.expression;
  return node;
}

function objectValue(node) {
  node = unwrapType(node);
  return node?.type === 'ObjectExpression' ? node : undefined;
}

function setupBindings(program) {
  const components = new Map();
  const values = new Map();
  for (const statement of program.body) {
    if (statement.type === 'ImportDeclaration' &&
      (statement.source.value === '@esconsulting-io/acorn-ui-vue' || statement.source.value.endsWith('/AcornTypography'))) {
      for (const specifier of statement.specifiers) {
        if (specifier.type === 'ImportSpecifier') {
          components.set(normalizeTag(specifier.local.name), normalizeTag(specifier.imported.name));
        }
      }
    }
    if (statement.type === 'FunctionDeclaration' && statement.id) values.set(statement.id.name, statement);
    if (statement.type !== 'VariableDeclaration' || statement.kind !== 'const') continue;
    for (const declaration of statement.declarations) {
      if (declaration.id.type !== 'Identifier') continue;
      const value = unwrapType(declaration.init);
      values.set(declaration.id.name, value);
      if (value?.type === 'Identifier') {
        const component = components.get(normalizeTag(value.name));
        if (component) components.set(normalizeTag(declaration.id.name), component);
      }
    }
  }
  return { components, values };
}

const hasDirective = (node, name) => node.startTag.attributes.some(attr => attr.directive && attr.key.name.name === name);
const actionSlots = new Set(['actions', 'title-actions', 'footer-actions', 'tab-controls']);
const buttonWrappers = new Set(['acornmenu', 'acorntooltip']);

function buttonPeers(group, componentName, explicitGroup) {
  const entries = [];
  function collect(parent, inheritedSlot, conditions, wrapper) {
    let chain;
    for (const child of elements(parent)) {
      if (hasDirective(child, 'if')) chain = child;
      else if (!hasDirective(child, 'else-if') && !hasDirective(child, 'else')) chain = undefined;
      const branches = chain ? [...conditions, { chain, branch: child }] : conditions;
      const localSlot = slot(child);
      if (wrapper === 'acorntooltip' && localSlot === 'content') continue;
      const targetSlot = wrapper ? inheritedSlot : localSlot ?? inheritedSlot;
      const name = componentName(child);
      if (name === 'acornbutton') {
        if (wrapper !== 'acornmenu' || elements(child).some(control => attribute(control, 'data-acorn-menu-trigger'))) {
          entries.push({ node: child, branches, slot: targetSlot, button: true });
        }
      } else if (name === 'template' || buttonWrappers.has(name)) {
        collect(child, targetSlot, branches, wrapper === 'acornmenu' || name === 'template' ? wrapper : name);
      } else if (!wrapper && !explicitGroup && !actionSlots.has(targetSlot)) {
        entries.push({ node: child, branches, slot: targetSlot, button: false });
      }
    }
  }
  collect(group, 'default', []);
  return entries;
}

function canRenderTogether(first, second) {
  return !first.branches.some(a => second.branches.some(b => a.chain === b.chain && a.branch !== b.branch));
}

function hasFollowingButton(peer, siblings) {
  const separators = [];
  for (const next of siblings) {
    if (next.slot !== peer.slot || !canRenderTogether(peer, next)) continue;
    if (!next.button) {
      if (!next.branches.length) return false;
      separators.push(next);
      continue;
    }
    if (separators.every(separator => !canRenderTogether(separator, next))) return true;
  }
  return false;
}

function staticallyPrimary(node) {
  const variant = attribute(node, 'variant');
  if (variant) return literal(variant) === 'primary';
  return !node.startTag.attributes.some(attr =>
    attr.directive && attr.key.name.name === 'bind' && attr.key.argument?.type !== 'VIdentifier');
}

const primaryButtonIsLast = {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      order: 'Place the primary button last in its peer button group so it is at the far right in left-to-right layouts.',
    },
  },
  create(context) {
    const { components } = setupBindings(context.sourceCode.ast);
    const componentName = node => components.get(tag(node)) ?? tag(node);
    return context.sourceCode.parserServices.defineTemplateBodyVisitor?.({
      VElement(group) {
        const name = componentName(group);
        if (buttonWrappers.has(name) || name === 'template' && isElement(group.parent)) return;
        if (name === 'acornbuttongroup' && literal(attribute(group, 'orientation')) === 'vertical') return;
        const inlineStack = name === 'acornstack' && literal(attribute(group, 'direction')) === 'inline';
        if (name === 'acornstack' && !inlineStack || literal(attribute(group, 'aria-orientation')) === 'vertical') return;

        const explicitGroup = inlineStack || name === 'acornbuttongroup' || name === 'footer' ||
          ['group', 'toolbar'].includes(literal(attribute(group, 'role')));
        const peers = buttonPeers(group, componentName, explicitGroup);
        for (const [index, peer] of peers.entries()) {
          if (peer.button && staticallyPrimary(peer.node) && hasFollowingButton(peer, peers.slice(index + 1))) {
            context.report({ node: peer.node.startTag, messageId: 'order' });
          }
        }
      },
    }) ?? {};
  },
};

function collectionTableOwner(node) {
  const name = slot(node);
  if (name && name !== 'default') return;
  let parent = node.parent;
  while (isElement(parent) && tag(parent) === 'template') {
    const parentSlot = slot(parent);
    if (parentSlot && parentSlot !== 'default') return;
    parent = parent.parent;
  }
  return isElement(parent) ? parent : undefined;
}

function returnedExpression(callback) {
  if (!callback || !['ArrowFunctionExpression', 'FunctionExpression', 'FunctionDeclaration'].includes(callback.type)) return;
  const body = callback.body;
  if (body.type !== 'BlockStatement') return body;
  if (body.body.length === 1 && body.body[0].type === 'ReturnStatement') return body.body[0].argument;
}

function boundObject(expression, values) {
  let value = unwrapType(expression);
  const visited = new Set();
  while (value && !visited.has(value)) {
    visited.add(value);
    if (value.type === 'ObjectExpression') return value;
    if (value.type === 'Identifier') {
      value = values.get(value.name);
      continue;
    }
    if (value.type === 'MemberExpression' && !value.computed && value.property.name === 'value') {
      value = unwrapType(value.object);
      continue;
    }
    if (value.type !== 'CallExpression' || value.callee.type !== 'Identifier') return;
    const name = value.callee.name;
    const [argument] = value.arguments;
    if (name === 'ref' || name === 'shallowRef') value = unwrapType(argument);
    else value = unwrapType(returnedExpression(name === 'computed' ? argument : values.get(name)));
  }
}

function boundLiteralProperty(node, values, name) {
  const expression = attribute(node, 'value')?.value?.expression;
  const options = boundObject(expression, values);
  const property = options?.properties.findLast(property =>
    property.type === 'SpreadElement' || property.computed ||
    (property.key.name ?? property.key.value) === name);
  if (property?.type === 'Property' && !property.computed && property.value.type === 'Literal') return property.value.value;
}

const chartControlTags = new Set([
  'acornmenu', 'acornselect', 'select', 'acornbutton', 'acornbuttongroup', 'acornformfield', 'acornradiogroup', 'button', 'fieldset', 'input',
]);

function reportChartControl(node, name) {
  const declared = literal(attribute(node, 'data-report-chart-control'));
  if (declared === 'type' || declared === 'measure') return declared;
  if (!chartControlTags.has(name)) return;

  const legend = name === 'fieldset' ? elements(node).find(child => tag(child) === 'legend') : undefined;
  const legendText = legend?.children.filter(child => child.type === 'VText').map(child => child.value).join('');
  const label = literal(attribute(node, 'aria-label')) ?? literal(attribute(node, 'label')) ?? legendText;
  if (typeof label !== 'string') return;
  if (/\bchart\s+(type|kind|style)$/i.test(label.trim())) return 'type';
  if (/\b(chart|trend|feedback)\s+measure$/i.test(label.trim())) return 'measure';
}

const reportCardChartControlsInActions = {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      placement: 'Place the chart {{control}} selector in the ReportCard header actions slot.',
      dropdown: 'Put chart {{control}} choices inside the ReportCard header actions menu.',
    },
  },
  create(context) {
    const { components } = setupBindings(context.sourceCode.ast);
    const componentName = node => components.get(tag(node)) ?? tag(node);
    return context.sourceCode.parserServices.defineTemplateBodyVisitor?.({
      VElement(node) {
        const name = componentName(node);
        const control = reportChartControl(node, name);
        if (!control) return;

        let inMenu = name === 'acornmenu';
        let child = node;
        for (let parent = node.parent; isElement(parent); parent = parent.parent) {
          const owner = componentName(parent);
          if (owner === 'acornreportcard' || owner === 'chartreportcard') {
            if (slot(child) !== 'actions') context.report({ node, messageId: 'placement', data: { control } });
            else if (!inMenu) context.report({ node, messageId: 'dropdown', data: { control } });
            return;
          }
          if (owner === 'acornmenu') inMenu = true;
          if (owner !== 'template' || slot(parent)) child = parent;
        }
      },
    }) ?? {};
  },
};

const reportCardMenuUsesSmallTrigger = {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      size: 'Use AcornButton size="icon-sm" for an icon trigger or size="sm" for a text trigger beside the Chart/Table switch. [standalone/report-card-header-controls-match-height · SKILL.md#reportcard-header-controls]',
    },
  },
  create(context) {
    const { components } = setupBindings(context.sourceCode.ast);
    const componentName = node => components.get(tag(node)) ?? tag(node);
    return context.sourceCode.parserServices.defineTemplateBodyVisitor?.({
      VElement(node) {
        if (!attribute(node, 'data-acorn-menu-trigger')) return;
        const button = isElement(node.parent) && componentName(node.parent) === 'acornbutton' ? node.parent : undefined;
        const size = button && literal(attribute(button, 'size'));
        if (size === 'sm' || size === 'icon-sm') return;

        let inMenu = false;
        let child = node;
        for (let parent = node.parent; isElement(parent); parent = parent.parent) {
          if (attribute(parent, 'data-acorn-menu-content')) return;
          const name = componentName(parent);
          if (name === 'acornmenu') inMenu = true;
          if (name === 'acornreportcard') {
            const variant = literal(attribute(parent, 'variant'));
            const mode = literal(attribute(parent, 'drilldown-mode') ?? attribute(parent, 'drilldownMode'));
            if (inMenu && slot(child) === 'actions' && variant === 'chart' && mode === 'tabs') {
              context.report({ node: button ?? node, messageId: 'size' });
            }
            return;
          }
          if (name !== 'template' || slot(parent)) child = parent;
        }
      },
    }) ?? {};
  },
};

function reportSlotChildren(owner, name = 'default') {
  return elements(owner).flatMap(child => {
    if ((slot(child) ?? 'default') !== name) return [];
    return tag(child) === 'template' ? reportSlotChildren(child) : [child];
  });
}

const reportTitlesAndSpacing = {
  meta: {
    type: 'problem',
    schema: [{ enum: ['report-body'] }],
    messages: {
      stack: 'Use an AcornStack for the report body so its peer blocks use the standard md gap.',
      gap: 'Keep the default md gap between peer report blocks.',
      headingSize: 'Use AcornHeading with its default size or size="md" for a top-level report group title.',
      headingSlot: 'Move the report group title into the AcornContentSection heading slot to get the standard sm gap.',
      sectionLayout: 'Use the stacked AcornContentSection layout for a report group to keep the standard sm heading gap.',
    },
  },
  create(context) {
    const { components } = setupBindings(context.sourceCode.ast);
    const componentName = node => components.get(tag(node)) ?? tag(node);
    const isReportHeading = node => componentName(node) === 'acornheading' || isHeadingElement(node);
    const checkedStacks = new Set();

    function checkHeading(node, inHeadingSlot) {
      const size = attribute(node, 'size');
      if (componentName(node) !== 'acornheading' || (size && literal(size) !== 'md')) {
        context.report({ node: size ?? node.startTag, messageId: 'headingSize' });
      }
      if (!inHeadingSlot) context.report({ node: node.startTag, messageId: 'headingSlot' });
    }

    function checkGroup(node) {
      if (isReportHeading(node)) {
        checkHeading(node, false);
        return;
      }
      if (componentName(node) !== 'acorncontentsection') return;

      const headings = reportSlotChildren(node, 'heading').filter(isReportHeading);
      for (const heading of headings) checkHeading(heading, true);
      for (const heading of reportSlotChildren(node).filter(isReportHeading)) checkHeading(heading, false);
      const layout = attribute(node, 'layout');
      if (headings.length && layout && literal(layout) !== 'stacked') {
        context.report({ node: layout, messageId: 'sectionLayout' });
      }
    }

    function checkPeer(node) {
      const name = componentName(node);
      if (name === 'acornviewresult') {
        for (const child of reportSlotChildren(node)) {
          if (componentName(child) === 'acornstack') checkStack(child);
          else checkPeer(child);
        }
      } else if (name === 'section' || name === 'div') {
        for (const child of reportSlotChildren(node)) checkGroup(child);
      } else {
        checkGroup(node);
      }
    }

    function checkStack(node) {
      if (checkedStacks.has(node)) return;
      checkedStacks.add(node);
      const gap = attribute(node, 'gap');
      if (gap && literal(gap) !== 'md') context.report({ node: gap, messageId: 'gap' });
      for (const child of reportSlotChildren(node)) checkPeer(child);
    }

    return {
      'Program:exit'(program) {
        const template = program.templateBody;
        if (!template) return;
        if (context.options[0] === 'report-body') {
          const roots = reportSlotChildren(template);
          for (const root of roots) {
            if (componentName(root) === 'acornstack') checkStack(root);
            else context.report({ node: root.startTag, messageId: 'stack' });
          }
        }
        function visit(node) {
          if (componentName(node) === 'acornstack' && literal(attribute(node, 'data-composition-type')) === 'report') {
            checkStack(node);
          }
          for (const child of elements(node)) visit(child);
        }
        visit(template);
      },
    };
  },
};

const reportCardNames = new Set(['acornreportcard', 'chartreportcard']);
const reportTableNames = new Set([
  'table', 'acorntable', 'acorndatatable', 'usagetable', 'usageheatmap', 'accountdatatable', 'chartdrilldown', 'costchartvalues',
]);
const reportTableBoundaries = new Set(['acorncard', 'acorndialog', 'acorndrawer', 'teleport']);
const insetProperty = /^(?:margin|padding)-?(?:inline(?:-?(?:start|end))?|left|right)$/i;
const zeroInset = /^[-+]?(?:0+(?:\.0+)?|\.0+)(?:[a-z%]+)?$/i;

function cssTerms(value) {
  let depth = 0;
  let start = 0;
  const terms = [];
  for (let index = 0; index < value.length; index++) {
    if (value[index] === '(') depth++;
    else if (value[index] === ')') depth--;
    else if (depth === 0 && /\s/.test(value[index])) {
      if (start < index) terms.push(value.slice(start, index));
      start = index + 1;
    }
  }
  if (start < value.length) terms.push(value.slice(start));
  return terms;
}

function overridesInlineInset(property, value) {
  const shorthand = /^(?:margin|padding)$/i.test(property);
  if ((!shorthand && !insetProperty.test(property)) || value === null) return false;
  if (value === undefined) return true;
  const terms = cssTerms(String(value));
  const inline = shorthand && terms.length > 1 ? [terms[1], terms[3] ?? terms[1]] : terms;
  return inline.some(term => !zeroInset.test(term));
}

function setsBodyInset(attr) {
  if (!attr.directive) return /^(?:body-inset|bodyinset)$/i.test(attr.key.name);
  return attr.key.name.name === 'bind' &&
    (attr.key.argument?.type !== 'VIdentifier' || /^(?:body-inset|bodyinset)$/i.test(attr.key.argument.name));
}

function isExplicitBodyInset(attr) {
  return (!attr.directive || attr.key.argument?.type === 'VIdentifier') &&
    ['padded', 'flush'].includes(literal(attr));
}

function classValues(expression) {
  if (expression?.type === 'Literal' && typeof expression.value === 'string') return [expression.value];
  if (expression?.type === 'ArrayExpression') return expression.elements.flatMap(classValues);
  if (expression?.type === 'ConditionalExpression') return [expression.consequent, expression.alternate].flatMap(classValues);
  if (expression?.type === 'ObjectExpression') return expression.properties.flatMap(property =>
    property.type === 'Property' && !property.computed && property.value.value !== false
      ? [property.key.name ?? property.key.value].filter(value => typeof value === 'string')
      : []);
  return [];
}

function matchesLayoutSelector(node, selector, describe) {
  const tokens = selector.trim().replace(/\s*>\s*/g, ' > ').split(/\s+/);
  const parts = tokens.map(token => token === '>' ? token : /^([\w-]+|\*)?((?:\.[\w-]+)*)$/.exec(token));
  if (parts.some(part => !part)) return false;
  function matches(element, index) {
    if (!isElement(element) || !Array.isArray(parts[index])) return false;
    const [, name, classSelectors] = parts[index];
    const { names, classes } = describe(element);
    if (name && name !== '*' && !names.includes(normalizeTag(name))) return false;
    if (!classSelectors.split('.').slice(1).every(className => classes.has(className))) return false;
    if (index === 0) return true;
    if (parts[index - 1] === '>') return matches(element.parent, index - 2);
    for (let parent = element.parent; isElement(parent); parent = parent.parent) {
      if (matches(parent, index - 1)) return true;
    }
    return false;
  }
  return matches(node, parts.length - 1);
}

const reportTableUsesCardInset = {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      inset: 'Keep the default ReportCard inset or set a literal body-inset="flush" on the card for an edge-to-edge table.',
      override: 'Remove the table layout’s inline margin or padding override. ReportCard owns the inset; use body-inset="flush" on the card for an edge-to-edge table.',
    },
  },
  create(context) {
    const { components } = setupBindings(context.sourceCode.ast);
    for (const node of context.sourceCode.ast.body) {
      if (node.type !== 'ImportDeclaration' || !/\/ChartReportCard(?:\.vue)?$/.test(node.source.value)) continue;
      const alias = node.specifiers.find(specifier => specifier.type === 'ImportDefaultSpecifier');
      if (alias) components.set(normalizeTag(alias.local.name), 'chartreportcard');
    }
    const componentName = node => components.get(tag(node)) ?? tag(node);
    const tableLayoutNodes = new Set();

    function findTableLayout(node, inDrilldown = false) {
      const name = componentName(node);
      if (reportCardNames.has(name) || reportTableBoundaries.has(name)) return false;
      if (reportTableNames.has(name)) {
        tableLayoutNodes.add(node);
        return true;
      }
      const children = elements(node);
      let containsTable = false;
      for (const child of children) {
        if (findTableLayout(child, inDrilldown)) containsTable = true;
      }
      const suppliedDrilldown = inDrilldown && (name === 'slot' || (children.length === 0 && /[A-Z-]/.test(node.rawName)));
      if ((containsTable || suppliedDrilldown) && name !== 'template') tableLayoutNodes.add(node);
      return containsTable || suppliedDrilldown;
    }

    function checkCard(card) {
      let hasTable = false;
      for (const child of elements(card)) {
        const placement = slot(child);
        if (placement && placement !== 'default' && placement !== 'drilldown') continue;
        if (findTableLayout(child, placement === 'drilldown')) hasTable = true;
      }
      if (!hasTable && componentName(card) !== 'chartreportcard') return;

      const inset = card.startTag.attributes.findLast(setsBodyInset);
      if (inset && !isExplicitBodyInset(inset)) context.report({ node: inset, messageId: 'inset' });
    }

    function checkStyles() {
      const descriptors = new Map();
      function describe(node) {
        if (!descriptors.has(node)) {
          const classes = node.startTag.attributes.flatMap(attr => {
            if (!attr.directive) return attr.key.name === 'class' ? [literal(attr) ?? ''] : [];
            if (attr.key.name.name !== 'bind' || attr.key.argument?.name !== 'class') return [];
            return classValues(attr.value?.expression);
          });
          descriptors.set(node, {
            names: [tag(node), componentName(node)],
            classes: new Set(classes.flatMap(value => value.split(/\s+/))),
          });
        }
        return descriptors.get(node);
      }
      for (const node of tableLayoutNodes) {
        const style = attribute(node, 'style');
        const value = style?.value?.expression;
        if (value?.type !== 'ObjectExpression') continue;
        for (const property of value.properties) {
          if (property.type !== 'Property' || property.computed) continue;
          const name = property.key.name ?? property.key.value;
          const insetValue = property.value.type === 'Literal' ? property.value.value : undefined;
          if (overridesInlineInset(name, insetValue)) {
            context.report({ node: property, messageId: 'override' });
          }
        }
      }
      if (!tableLayoutNodes.size) return;
      let styleRoot;
      try {
        styleRoot = htmlSyntax.parse(context.sourceCode.text, { from: context.filename });
      } catch (error) {
        if (error.name === 'CssSyntaxError') return;
        throw error;
      }
      styleRoot.walkDecls(declaration => {
        if (declaration.parent.type !== 'rule' || !overridesInlineInset(declaration.prop, declaration.value)) return;
        const targetsTable = Array.from(tableLayoutNodes).some(node =>
          declaration.parent.selectors.some(selector => matchesLayoutSelector(node, selector, describe)));
        if (!targetsTable) return;
        const { line, column } = declaration.source.start;
        context.report({ loc: { line, column: column - 1 }, messageId: 'override' });
      });
    }

    return {
      'Program:exit'(program) {
        if (!program.templateBody) return;
        function visit(node) {
          if (reportCardNames.has(componentName(node))) checkCard(node);
          for (const child of elements(node)) visit(child);
        }
        visit(program.templateBody);
        checkStyles();
      },
    };
  },
};

const managementCollectionRowDividers = {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      dataTable: "Set rowDividers: 'header-only' in the DataTable value for this management collection.",
      table: 'Omit row-dividers or set row-dividers="header-only" on this management collection table.',
    },
  },
  create(context) {
    const { components, values } = setupBindings(context.sourceCode.ast);
    const componentName = node => components.get(tag(node)) ?? tag(node);
    return context.sourceCode.parserServices.defineTemplateBodyVisitor?.({
      VElement(node) {
        const name = componentName(node);
        if (name !== 'acorndatatable' && name !== 'acorntable') return;
        const owner = collectionTableOwner(node);
        if (!owner || componentName(owner) !== 'acorncollection') return;
        if (name === 'acorndatatable') {
          if (boundLiteralProperty(node, values, 'rowDividers') !== 'header-only') {
            context.report({ node, messageId: 'dataTable' });
          }
          return;
        }
        const dividers = attribute(node, 'row-dividers') ?? attribute(node, 'rowDividers') ?? attribute(node, 'rowdividers');
        if (dividers && literal(dividers) !== 'header-only') {
          context.report({ node: dividers, messageId: 'table' });
        }
      },
    }) ?? {};
  },
};

const tabbedCollectionUsesPageHeader = {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      header: "Set header: 'hidden' on a Collection inside a tabbed PageContent panel.",
      primary: 'Supply the collection primary action through PageContent’s title-actions slot.',
    },
  },
  create(context) {
    const { components, values } = setupBindings(context.sourceCode.ast);
    const componentName = node => components.get(tag(node)) ?? tag(node);
    const pagesWithCollections = new Set();
    const tabActions = new Map();
    return context.sourceCode.parserServices.defineTemplateBodyVisitor?.({
      VElement(node) {
        const name = componentName(node);
        const collection = name === 'acorncollection';
        const primary = name === 'acornbutton' && literal(attribute(node, 'variant')) === 'primary';
        if (!collection && !primary) return;
        let tableCollection = false;
        let child = node;
        for (let parent = node.parent; isElement(parent); child = parent, parent = parent.parent) {
          const owner = componentName(parent);
          if (owner === 'acorncollection') tableCollection = true;
          if (owner !== 'acornpagecontent') continue;
          const panel = slot(child);
          const tabs = attribute(parent, 'tabs');
          const tabValue = tabs?.value?.expression;
          const empty = tabValue?.type === 'ArrayExpression' && !tabValue.elements.length;
          if (!tabs || empty) return;
          if (!panel || panel === 'default') {
            if (collection) {
              pagesWithCollections.add(parent);
              if (boundLiteralProperty(node, values, 'header') !== 'hidden') context.report({ node, messageId: 'header' });
              const options = boundObject(attribute(node, 'value')?.value?.expression, values);
              if (options && namedProperties(options, 'primaryAction').length) context.report({ node, messageId: 'primary' });
            } else if (tableCollection) context.report({ node, messageId: 'primary' });
          } else if (primary && panel === 'tab-controls') {
            if (!tabActions.has(parent)) tabActions.set(parent, []);
            tabActions.get(parent).push(node);
          }
          return;
        }
      },
      'VElement:exit'(node) {
        if (!pagesWithCollections.has(node)) return;
        for (const action of tabActions.get(node) ?? []) context.report({ node: action, messageId: 'primary' });
      },
    }) ?? {};
  },
};

function namedProperties(object, name) {
  return object.properties.filter(property =>
    property.type === 'Property' && !property.computed && (property.key.name ?? property.key.value) === name);
}

function configuredValues(expression, name, values, seen = new Set()) {
  if (!expression || seen.has(expression)) return [];
  seen.add(expression);
  if (expression.type === 'ConditionalExpression') {
    return [
      ...configuredValues(expression.consequent, name, values, seen),
      ...configuredValues(expression.alternate, name, values, seen),
    ];
  }
  if (expression.type === 'LogicalExpression' && expression.operator === '&&') {
    return configuredValues(expression.right, name, values, seen);
  }
  const object = boundObject(expression, values);
  if (!object) return [];
  const direct = namedProperties(object, name).at(-1);
  const spreads = direct ? object.properties.slice(object.properties.indexOf(direct) + 1) : object.properties;
  const inherited = spreads.flatMap(property => property.type === 'SpreadElement'
    ? configuredValues(property.argument, name, values, seen)
    : []);
  return direct ? [direct.value, ...inherited] : inherited;
}

const descriptionOwners = new Set([
  'acornpagecontent', 'acorncollection', 'acornresourceassignment', 'acornsurfaceheader',
  'acorncontentsection', 'acorndisclosure', 'acornpanel', 'acorndrawer', 'acorndialog',
  'acornconfirmationdialog', 'settingssection', 'p01assignment',
]);
const configurationOwners = new Set(['acornconfigurationform', 'settingsconfigurationgroups']);
const feedbackComponents = new Set(['acorninlinealert', 'acornloadingindicator', 'acornskeleton', 'acornviewresult', 'loadingstatus']);
const descriptionSlots = new Set(['description', 'header-description']);

function isStateCopy(value) {
  if (typeof value !== 'string') return false;
  const text = value.replace(/\s+/g, ' ').trim();
  return /(?:^|[.!?]\s+)(?:loading|saving|reloading|refreshing|checking|retrying)\b(?![^.!?…]*\b(?:can|may|might|will|takes?|requires?|helps?|is|are|applies|creates?|updates?|starts?|when|before|after)\b)[^.!?…]*(?:[.!?…]|$)/i.test(text) ||
    /(?:^|[.!?]\s+)(?:saved(?: successfully)?(?:[.!:]|$)|(?:no )?unsaved changes(?:[.!]|$)|error(?:[.!:]|$| (?:loading|saving)\b)|(?:an |unexpected )?error occurred\b|something went wrong\b)/i.test(text) ||
    /\b(?:changes|settings|configuration|draft|agent|tool) (?:was |were |has been |have been )?saved(?: successfully)?(?=$|[.!])/i.test(text) ||
    /\b(?:couldn[’']t|could not|unable to|failed to) (?:load|save|refresh|read|update|verify|create|delete|connect|be (?:loaded|saved|updated|verified))\b|\b(?:load|save|update|request) failed\b/i.test(text);
}

function isStateName(name) {
  const words = name.replace(/([a-z\d])([A-Z])/g, '$1 $2').replace(/[_-]/g, ' ').toLowerCase();
  return /^(?:(?:is|has|current|visible) )?(?:(?:load|save|fetch|refresh|request|operation|write|delete) )?(?:loading|pending|saving|saved|unsaved|success|failure|error|status|state|busy|notice)(?: (?:message|line|text|copy|description|notice|label|count|status))?$/.test(words);
}

function stateExpression(expression, values, seen = new Set()) {
  const source = unwrapType(expression);
  const reference = source?.type === 'MemberExpression' && !source.computed && source.property.name === 'value'
    ? source.object : source;
  if (reference?.type === 'Identifier' && isStateName(reference.name)) return true;
  const node = resolveCollectionBinding(expression, values);
  if (!node || seen.has(node)) return false;
  seen.add(node);
  const containsState = part => stateExpression(part, values, seen);
  switch (node.type) {
    case 'Literal': return isStateCopy(node.value);
    case 'TemplateLiteral': return isStateCopy(node.quasis.map(part => part.value.cooked).join(' ')) || node.expressions.some(containsState);
    case 'ConditionalExpression': return containsState(node.consequent) || containsState(node.alternate);
    case 'LogicalExpression': return containsState(node.right) || (node.operator !== '&&' && containsState(node.left));
    case 'BinaryExpression': return node.operator === '+' && (containsState(node.left) || containsState(node.right));
    case 'Identifier': return isStateName(node.name);
    case 'MemberExpression': {
      const property = node.computed ? node.property.value : node.property.name;
      return (typeof property === 'string' && isStateName(property)) || containsState(node.object);
    }
    default: return false;
  }
}

function stateInDescriptionMarkup(node, componentName, values) {
  if (node.type === 'VText') return isStateCopy(node.value);
  if (node.type === 'VExpressionContainer') return stateExpression(node.expression, values);
  if (!isElement(node)) return false;
  return feedbackComponents.has(componentName(node)) ||
    ['status', 'alert'].includes(literal(attribute(node, 'role'))) ||
    ['polite', 'assertive'].includes(literal(attribute(node, 'aria-live'))) ||
    node.children.some(child => stateInDescriptionMarkup(child, componentName, values));
}

function isDescriptionMarkup(node, componentName) {
  if (node.startTag.attributes.some(attr => !attr.directive && /^data-acorn-(?:dialog|drawer|panel|confirmation-dialog)-description$/.test(attr.key.name))) return true;
  if (!descriptionSlots.has(slot(node))) return false;
  let owner = node.parent;
  while (isElement(owner) && tag(owner) === 'template' && !slot(owner)) owner = owner.parent;
  return isElement(owner) && descriptionOwners.has(componentName(owner));
}

const noStateInDescriptions = {
  meta: {
    type: 'problem',
    schema: [],
    messages: { state: 'Keep descriptions about the purpose of the surface. Put loading, save and error feedback in a status region, alert or affected control.' },
  },
  create(context) {
    const { components, values } = setupBindings(context.sourceCode.ast);
    const componentName = node => components.get(tag(node)) ?? tag(node);
    const propertyValues = (expression, name) => configuredValues(resolveCollectionBinding(expression, values), name, values);
    const containsState = expression => stateExpression(expression, values);
    const report = node => context.report({ node, messageId: 'state' });
    return context.sourceCode.parserServices.defineTemplateBodyVisitor?.({
      VElement(node) {
        const name = componentName(node);
        if (isDescriptionMarkup(node, componentName) && stateInDescriptionMarkup(node, componentName, values)) report(node.startTag);
        if (descriptionOwners.has(name)) {
          const description = attribute(node, 'description');
          if (isStateCopy(literal(description)) || containsState(description?.value?.expression)) report(description);
          const value = attribute(node, 'value');
          if (propertyValues(value?.value?.expression, 'description').some(containsState)) report(value);
        }
        if (configurationOwners.has(name)) {
          const configuration = attribute(node, 'configuration');
          const groups = propertyValues(configuration?.value?.expression, 'groups');
          if (groups.flatMap(group => collectionArrayItems(group, values))
            .some(group => propertyValues(group, 'description').some(containsState))) report(configuration);
        }
      },
    }) ?? {};
  },
};

const fieldControlTags = new Set(['input', 'textarea', 'select']);
const fieldControlRoles = new Set(['textbox', 'spinbutton', 'combobox', 'checkbox', 'radio', 'radiogroup', 'switch', 'slider', 'searchbox']);
const configurationFieldKinds = new Set(['text', 'multiline', 'integer', 'number', 'boolean', 'select', 'resource']);

function hasRequiredMarker(value) {
  return typeof value === 'string' && /\brequired\b|^\s*[*∗]|[*∗]\s*$/i.test(value);
}

function requiredMarkerInExpression(expression, values, seen = new Set()) {
  const node = resolveCollectionBinding(expression, values);
  if (!node || seen.has(node)) return false;
  seen.add(node);
  const containsMarker = part => requiredMarkerInExpression(part, values, seen);
  switch (node.type) {
    case 'Literal': return hasRequiredMarker(node.value);
    case 'TemplateLiteral':
      return node.quasis.some(part => hasRequiredMarker(part.value.cooked)) || node.expressions.some(containsMarker);
    case 'ConditionalExpression': return containsMarker(node.consequent) || containsMarker(node.alternate);
    case 'LogicalExpression': return containsMarker(node.right) || (node.operator !== '&&' && containsMarker(node.left));
    case 'BinaryExpression': return node.operator === '+' && (containsMarker(node.left) || containsMarker(node.right));
    default: return false;
  }
}

function isFieldControl(node, componentName) {
  const name = componentName(node);
  return fieldControlTags.has(name) ||
    fieldControlRoles.has(literal(attribute(node, 'role'))) ||
    Boolean(attribute(node, 'data-acorn-combobox-control')) ||
    (/[A-Z]|-/.test(node.rawName) && /(?:field|input|textarea|select|combobox|picker|radiogroup|checkbox|switch)$/.test(name));
}

function requiredMarkerInLabel(node, values, componentName) {
  if (node.type === 'VText') return hasRequiredMarker(node.value);
  if (node.type === 'VExpressionContainer') return requiredMarkerInExpression(node.expression, values);
  return isElement(node) && !isFieldControl(node, componentName) &&
    node.children.some(child => requiredMarkerInLabel(child, values, componentName));
}

function spreadsMappedConfigurationField(node) {
  let parent = node.parent;
  while (parent && !['ArrowFunctionExpression', 'FunctionExpression'].includes(parent.type)) parent = parent.parent;
  const parameter = parent?.params[0];
  const call = parent?.parent;
  const mapper = call?.type === 'CallExpression' ? call.callee : null;
  if (parameter?.type !== 'Identifier' || mapper?.type !== 'MemberExpression' || mapper.computed ||
    mapper.property.name !== 'map' || !call.arguments.includes(parent)) return false;
  const collection = mapper.object;
  const mapsFields = collection.type === 'Identifier' && collection.name === 'fields' ||
    collection.type === 'MemberExpression' && !collection.computed && collection.property.name === 'fields';
  return mapsFields && node.properties.some(property => property.type === 'SpreadElement' &&
    property.argument.type === 'Identifier' && property.argument.name === parameter.name);
}

const noRequiredMarkersInFieldLabels = {
  meta: {
    type: 'problem',
    schema: [],
    messages: { marker: 'Use the field name alone. Remove “required” or the asterisk from the label and keep required behavior in validation.' },
  },
  create(context) {
    const { components, values } = setupBindings(context.sourceCode.ast);
    const componentName = node => components.get(tag(node)) ?? tag(node);
    const report = node => context.report({ node, messageId: 'marker' });
    const containsMarker = node => requiredMarkerInExpression(node, values);
    const namedLabels = new Map();
    const labelIds = new Set();

    function inspectConfigurationField(node) {
      const labels = namedProperties(node, 'label');
      if (!labels.some(label => containsMarker(label.value))) return;
      const declaresField = namedProperties(node, 'key').length &&
        (configurationFieldKinds.has(staticProperty(node, 'kind')) || namedProperties(node, 'required').length);
      if (!declaresField && !spreadsMappedConfigurationField(node)) return;
      for (const label of labels) {
        if (containsMarker(label.value)) report(label);
      }
    }
    const script = { ObjectExpression: inspectConfigurationField };

    return context.sourceCode.parserServices.defineTemplateBodyVisitor?.({
      ObjectExpression: inspectConfigurationField,
      VElement(node) {
        const name = componentName(node);
        const id = literal(attribute(node, 'id'));
        if (typeof id === 'string') namedLabels.set(id, node);
        if ((name === 'label' || name === 'legend') &&
          node.children.some(child => requiredMarkerInLabel(child, values, componentName))) report(node.startTag);
        if (!isFieldControl(node, componentName)) return;
        for (const key of ['label', 'aria-label', 'trigger-label']) {
          const label = attribute(node, key);
          if (hasRequiredMarker(literal(label)) || containsMarker(label?.value?.expression)) report(label);
        }
        const labelledBy = literal(attribute(node, 'aria-labelledby'));
        if (typeof labelledBy === 'string') {
          for (const labelId of labelledBy.split(/\s+/)) labelIds.add(labelId);
        }
      },
      'VElement:exit'(node) {
        if (node !== context.sourceCode.ast.templateBody) return;
        for (const id of labelIds) {
          const label = namedLabels.get(id);
          if (label && !['label', 'legend'].includes(componentName(label)) &&
            label.children.some(child => requiredMarkerInLabel(child, values, componentName))) report(label.startTag);
        }
      },
    }, script) ?? script;
  },
};

function resolveCollectionBinding(expression, values, seen = new Set()) {
  const node = unwrapType(expression);
  if (!node || seen.has(node)) return;
  seen.add(node);
  if (node.type === 'Identifier' && values.has(node.name)) {
    return resolveCollectionBinding(values.get(node.name), values, seen);
  }
  if (node.type === 'MemberExpression' && !node.computed && node.property.name === 'value') {
    return resolveCollectionBinding(node.object, values, seen);
  }
  if (node.type === 'CallExpression' && node.callee.type === 'Identifier') {
    const [argument] = node.arguments;
    if (['ref', 'shallowRef'].includes(node.callee.name)) {
      return resolveCollectionBinding(argument, values, seen);
    }
    if (node.callee.name === 'computed') {
      const last = argument?.body?.body?.at(-1);
      const result = last?.type === 'ReturnStatement' ? last.argument : returnedExpression(argument);
      return resolveCollectionBinding(result, values, seen);
    }
  }
  return node;
}

function collectionArrayItems(expression, values, seen = new Set()) {
  const node = resolveCollectionBinding(expression, values);
  if (!node || seen.has(node)) return [null];
  const next = new Set(seen).add(node);
  if (node.type === 'ConditionalExpression') {
    return [node.consequent, node.alternate].flatMap(branch => collectionArrayItems(branch, values, next));
  }
  if (node.type !== 'ArrayExpression') return [null];
  return node.elements.flatMap(item => item?.type === 'SpreadElement'
    ? collectionArrayItems(item.argument, values, next)
    : [resolveCollectionBinding(item, values)]);
}

function collectionProperty(expression, name, values) {
  return configuredValues(resolveCollectionBinding(expression, values), name, values).at(-1);
}

const numericMarker = 'data-acorn-table-numeric';
const numberText = /^[+-−]?(?:\p{Sc}\s*)?\d[\d.,\s]*(?:[eE][+-]?\d+)?(?:\s*(?:%|‰|[A-Z]{1,3}|ms|s|min|h))?$/u;
const numericField = /(?:^|_)(?:count|size|amount|duration|percent|requests|tokens|calls|users|score|cost|attempt_number)$|(?:Count|Size|Amount|Duration|Percent|Requests|Tokens|Calls|Users|Score|Cost)$/;
const numericFormatter = /^(?:Number|number|parseInt|parseFloat|usageHeatmapLevel|costExactMoney|costReportMoney|costMoney|costCount|usageCount|usageDuration|workspaceFileSize|comparisonValue)$/;

function numericOutput(node, values, seen = new Set()) {
  if (!node || seen.has(node)) return false;
  const next = new Set(seen).add(node);
  const numeric = value => numericOutput(value, values, next);
  const annotation = node.typeAnnotation;
  if (node.type === 'TSAsExpression' && (annotation.type === 'TSNumberKeyword' ||
    annotation.types?.some(type => type.type === 'TSNumberKeyword'))) return true;
  node = unwrapType(node);
  switch (node.type) {
    case 'Literal': return ['number', 'bigint'].includes(typeof node.value) ||
      typeof node.value === 'string' && numberText.test(node.value.trim());
    case 'Identifier': return numericField.test(node.name) || numeric(values.get(node.name));
    case 'ChainExpression': return numeric(node.expression);
    case 'MemberExpression': {
      const field = node.computed ? node.property.value : node.property.name;
      return ['length', 'chunk', 'hour_utc'].includes(field) || typeof field === 'string' && numericField.test(field);
    }
    case 'CallExpression': {
      const { callee } = node;
      if (callee.type === 'Identifier') return numericFormatter.test(callee.name) ||
        callee.name === 'String' && node.arguments.some(numeric) ||
        numeric(returnedExpression(values.get(callee.name)));
      const name = callee.property?.name;
      return ['toFixed', 'toPrecision', 'toExponential'].includes(name) ||
        ['toLocaleString', 'toString', 'padStart', 'padEnd'].includes(name) && numeric(callee.object) ||
        name === 'format' && resolveCollectionBinding(callee.object, values)?.callee?.property?.name === 'NumberFormat';
    }
    case 'ConditionalExpression': return numeric(node.consequent) || numeric(node.alternate);
    case 'LogicalExpression': return numeric(node.right) || node.operator !== '&&' && numeric(node.left);
    case 'UnaryExpression': return ['+', '-'].includes(node.operator);
    case 'BinaryExpression': return ['-', '*', '/', '%', '**'].includes(node.operator) ||
      node.operator === '+' && numeric(node.left) && numeric(node.right);
    case 'TemplateLiteral': return node.expressions.some(numeric) && node.quasis.every(part =>
      /^[\s\p{Sc}%‰:/+−.,\d-]*(?:[A-Z]{1,3}|ms|min|s|h)?[\s\p{Sc}%‰:/+−.,\d-]*$/u.test(part.value.cooked));
    default: return false;
  }
}

function columnDefinitions(expression, values, seen = new Set()) {
  const node = resolveCollectionBinding(expression, values);
  if (!node || seen.has(node)) return [];
  const next = new Set(seen).add(node);
  const resolve = item => columnDefinitions(item, values, next);
  if (node.type === 'ArrayExpression') return node.elements.flatMap(item => resolve(item?.type === 'SpreadElement' ? item.argument : item));
  if (node.type === 'ConditionalExpression') return [...resolve(node.consequent), ...resolve(node.alternate)];
  if (node.type === 'CallExpression' && node.callee.property?.name === 'map') return resolve(returnedExpression(node.arguments[0]));
  return node.type === 'ObjectExpression' ? [node] : [];
}

function literalChoices(node) {
  node = unwrapType(node);
  if (node?.type === 'ConditionalExpression') return [...literalChoices(node.consequent), ...literalChoices(node.alternate)];
  return node?.type === 'Literal' ? [node.value] : [];
}

function selectedColumnIds(condition, isColumnRef) {
  if (condition?.type === 'LogicalExpression' && condition.operator === '||') {
    return [...selectedColumnIds(condition.left, isColumnRef), ...selectedColumnIds(condition.right, isColumnRef)];
  }
  if (condition?.type !== 'BinaryExpression' || condition.operator !== '===') return [];
  const other = isColumnRef(condition.left) ? condition.right : isColumnRef(condition.right) ? condition.left : null;
  return typeof other?.value === 'string' ? [other.value] : [];
}

function directiveExpression(node, name) {
  return node.startTag.attributes.find(attr => attr.directive && attr.key.name.name === name)?.value?.expression;
}

function hasNumericBranch(node) {
  const condition = directiveExpression(node, 'if') ?? directiveExpression(node, 'else-if');
  if (condition?.type !== 'BinaryExpression' || condition.operator !== '===') return false;
  const [subject, expected] = condition.left.type === 'Literal' ? [condition.right, condition.left] : [condition.left, condition.right];
  return expected.value === 'number' && (subject.type === 'UnaryExpression' && subject.operator === 'typeof' ||
    subject.type === 'MemberExpression' && subject.property.name === 'kind');
}

function columnCondition(condition, id, isColumnRef) {
  const choices = selectedColumnIds(condition, isColumnRef);
  if (choices.includes(id)) return true;
  if (choices.length && condition.type === 'BinaryExpression') return false;
  if (condition?.type !== 'LogicalExpression') return;
  const left = columnCondition(condition.left, id, isColumnRef);
  const right = columnCondition(condition.right, id, isColumnRef);
  if (condition.operator === '&&') return left === false || right === false ? false : left === true && right === true ? true : undefined;
  if (condition.operator === '||') return left === false && right === false ? false : undefined;
}

function canRenderColumn(node, slotNode, id, isColumnRef) {
  if (id === null) return true;
  for (let owner = node; owner !== slotNode; owner = owner.parent) {
    const condition = directiveExpression(owner, 'if') ?? directiveExpression(owner, 'else-if');
    if (columnCondition(condition, id, isColumnRef) === false) return false;
    if (!hasDirective(owner, 'else') && !hasDirective(owner, 'else-if')) continue;
    const siblings = elements(owner.parent);
    for (let index = siblings.indexOf(owner) - 1; index >= 0; index--) {
      const sibling = siblings[index];
      const prior = directiveExpression(sibling, 'if') ?? directiveExpression(sibling, 'else-if');
      if (!prior) break;
      if (columnCondition(prior, id, isColumnRef) === true) return false;
      if (hasDirective(sibling, 'if')) break;
    }
  }
  return true;
}

function usesSlotValue(node, name) {
  node = unwrapType(node);
  if (!name || !node) return false;
  const usesValue = expression => usesSlotValue(expression, name);
  switch (node.type) {
    case 'Identifier': return node.name === name;
    case 'ChainExpression': return usesValue(node.expression);
    case 'MemberExpression': return usesValue(node.object);
    case 'ConditionalExpression': return usesValue(node.consequent) || usesValue(node.alternate);
    case 'LogicalExpression':
    case 'BinaryExpression': return usesValue(node.left) || usesValue(node.right);
    case 'CallExpression': return node.arguments.some(usesValue) || usesValue(node.callee);
    case 'TemplateLiteral': return node.expressions.some(usesValue);
    default: return false;
  }
}

const requireNumericCellMarker = {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      missing: 'Mark the complete numeric table value with data-acorn-table-numeric so it stays on one line.',
      slot: 'Provide a #cell slot and mark its numeric values with data-acorn-table-numeric.',
    },
  },
  create(context) {
    const source = context.sourceCode;
    const { components, values } = setupBindings(source.ast);
    const componentName = node => components.get(tag(node)) ?? tag(node);
    const tables = new WeakMap();

    function numericIds(table) {
      if (tables.has(table)) return tables.get(table);
      const value = attribute(table, 'value')?.value?.expression;
      const columns = columnDefinitions(collectionProperty(value, 'columns', values), values);
      const ids = columns.flatMap(column => {
        if (staticProperty(column, 'actions') === true) return [];
        const id = namedProperties(column, 'id').at(-1)?.value;
        const alignment = namedProperties(column, 'alignment').at(-1)?.value;
        const content = namedProperties(column, 'value').at(-1)?.value;
        if (!literalChoices(alignment).includes('end') && !numericOutput(returnedExpression(content), values)) return [];
        const choices = literalChoices(id);
        if (choices.length) return choices;
        if (id && alignment?.type === 'ConditionalExpression' && alignment.consequent.value === 'end') {
          const selected = selectedColumnIds(alignment.test, node => source.getText(node) === source.getText(id));
          if (selected.length) return selected;
        }
        return [null];
      });
      tables.set(table, ids);
      return ids;
    }

    const reports = new WeakSet();
    function check(start, content) {
      let numericBranch = false;
      for (let owner = start; isElement(owner); owner = owner.parent) {
        const name = tag(owner);
        const marker = attribute(owner, numericMarker);
        if (marker && name !== 'template' && (!marker.directive || marker.value?.expression &&
          !['null', 'undefined'].includes(source.getText(marker.value.expression)))) return;
        if (['button', 'a', 'table', 'thead'].includes(name) || literal(attribute(owner, 'hidden')) === true ||
          attribute(owner, 'hidden')?.directive === false) return;
        numericBranch ||= hasNumericBranch(owner);

        const isCell = ['td', 'th'].includes(name) || name === 'component' &&
          literalChoices(attribute(owner, 'is')?.value?.expression).some(kind => kind === 'td' || kind === 'th');
        const isDataCell = slot(owner) === 'cell' && isElement(owner.parent) && componentName(owner.parent) === 'acorndatatable';
        if (!isCell && !isDataCell) continue;
        if (isCell && (literal(attribute(owner, 'scope')) === 'col' ||
          isElement(owner.parent?.parent) && tag(owner.parent.parent) === 'thead')) return;

        let numeric = numericOutput(content, values) || numericBranch && content && content.type !== 'Literal';
        if (!numeric && isDataCell) {
          const scope = directiveExpression(owner, 'slot');
          const params = scope?.params?.[0]?.properties ?? [];
          const local = key => params.find(property => (property.key?.name ?? property.key?.value) === key)?.value?.name;
          const column = local('column'), columnId = local('columnId');
          const isColumnRef = node => Boolean(columnId && node.type === 'Identifier' && node.name === columnId ||
            column && node.type === 'MemberExpression' && !node.computed && node.object.name === column && node.property.name === 'id');
          numeric = usesSlotValue(content, local('value')) &&
            numericIds(owner.parent).some(id => canRenderColumn(start, owner, id, isColumnRef));
        }
        if (numeric && !reports.has(start)) {
          context.report({ node: start.startTag, messageId: 'missing' });
          reports.add(start);
        }
        return;
      }
    }

    return source.parserServices.defineTemplateBodyVisitor?.({
      VElement(node) {
        if (componentName(node) === 'acorndatatable' && numericIds(node).length && !elements(node).some(child => slot(child) === 'cell')) {
          context.report({ node: node.startTag, messageId: 'slot' });
        }
      },
      VText(node) {
        if (numberText.test(node.value.trim())) check(node.parent, { type: 'Literal', value: node.value });
      },
      VExpressionContainer(node) {
        if (isElement(node.parent)) check(node.parent, node.expression);
        else if (node.parent.directive && node.parent.key.name.name === 'text') check(node.parent.parent.parent, node.expression);
      },
    }) ?? {};
  },
};

const modelChipInlineInTables = vueRule({
  presentation: 'Use presentation="inline" for AcornModelChip inside table cells so the label has no pill background or extra padding.',
}, (node, context) => {
  if (tag(node) !== 'acornmodelchip') return;
  const presentation = attribute(node, 'presentation');
  if (literal(presentation) === 'inline') return;

  for (let owner = node.parent; isElement(owner); owner = owner.parent) {
    const name = tag(owner);
    if (name === 'td' || name === 'th') {
      context.report({ node: node.startTag, messageId: 'presentation' });
      return;
    }
    if (name === 'template' && slot(owner) === 'cell') {
      context.report({ node: node.startTag, messageId: 'presentation' });
      return;
    }
    if (name === 'table' || name === 'acornmodelchip') return;
  }
});

function collectionField(node, helpers, values) {
  if (node?.type === 'Identifier' && helpers.get(node.name) === 'availabilityFilter') {
    return { id: 'availability', label: 'Availability' };
  }
  if (node?.type === 'CallExpression' && helpers.get(node.callee.name) === 'choiceFilter') {
    const [id, label] = node.arguments;
    return { id: id?.value, label: label?.value };
  }
  return {
    id: collectionProperty(node, 'id', values)?.value,
    label: collectionProperty(node, 'label', values)?.value,
    actions: collectionProperty(node, 'actions', values)?.value === true,
  };
}

const customFilterInputs = new Set([
  'input', 'select', 'textarea', 'acorninput', 'acornselect', 'acorncombobox',
  'acorncheckbox', 'acornradio', 'acornradiogroup', 'acornswitch',
]);

const independentFilterSurfaces = new Set([
  'acorncollection', 'acornresourceassignment', 'acorndrawer', 'acornpanel',
  'acorndialog', 'acornconfirmationdialog', 'acornsurfaceheader', 'teleport',
]);

const filterActionLabel = /^(?:filter(?:s| by .+)?|(?:add|open|clear|reset|apply|remove) (?:.+ )?filters?)$/i;

function isCustomCollectionFilter(node, name, inSlot) {
  if (name === 'acornfilterset' || /filter(?:menu|picker|select|controls?|field|trigger|button)$/.test(name)) return true;
  if (/filter$/.test(name) && /^[A-Z]/.test(node.rawName)) return true;
  const label = literal(attribute(node, 'aria-label'));
  if (customFilterInputs.has(name)) return inSlot || /^filter by /i.test(label ?? '');
  if (name === 'acornpopover' && inSlot) return true;
  if (name !== 'button' && literal(attribute(node, 'role')) !== 'button') {
    return inSlot && ['combobox', 'listbox'].includes(literal(attribute(node, 'role')));
  }
  if (inSlot && ['listbox', 'menu', 'dialog', 'true'].includes(literal(attribute(node, 'aria-haspopup')))) return true;
  const text = label ?? node.children.filter(child => child.type === 'VText').map(child => child.value).join('');
  return filterActionLabel.test(text.trim());
}

function enabledCollectionFilterSet(expression, values) {
  const set = resolveCollectionBinding(expression, values);
  if (!set || set.type === 'Literal' && set.value == null || set.type === 'Identifier' && set.name === 'undefined') return false;
  const object = boundObject(set, values);
  const disabled = object?.properties.findLast(property =>
    property.type === 'SpreadElement' || property.computed || (property.key.name ?? property.key.value) === 'disabled');
  return disabled?.type !== 'Property' || disabled.computed || disabled.value.value !== true;
}

const requireCollectionFilterSet = {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      custom: 'Configure value.filterSet on AcornCollection so it renders the native filters below search.',
      event: 'Handle collection-filter-change-request on AcornCollection to apply its filters.',
    },
  },
  create(context) {
    const { components, values } = setupBindings(context.sourceCode.ast);
    const componentName = node => components.get(tag(node)) ?? tag(node);
    const reportCustom = node => context.report({ node: node.startTag, messageId: 'custom' });
    function checkChildren(parent, inFilterSlot = false) {
      for (const child of elements(parent)) {
        const name = componentName(child);
        if (independentFilterSurfaces.has(name)) continue;
        const filters = inFilterSlot || slot(child) === 'filters';
        if (isCustomCollectionFilter(child, name, filters)) reportCustom(child);
        else checkChildren(child, filters);
      }
    }
    return context.sourceCode.parserServices.defineTemplateBodyVisitor?.({
      VElement(node) {
        const name = componentName(node);
        if (name === 'acornfilterset' && isElement(node.parent) &&
          elements(node.parent).some(sibling => componentName(sibling) === 'acorncollection')) reportCustom(node);
        if (name !== 'acorncollection') return;
        const value = resolveCollectionBinding(attribute(node, 'value')?.value?.expression, values);
        const filterSets = configuredValues(value, 'filterSet', values);
        const listens = node.startTag.attributes.some(attr => attr.directive && attr.key.name.name === 'on' &&
          ['collection-filter-change-request', 'collectionFilterChangeRequest'].includes(attr.key.argument?.rawName) &&
          attr.value?.expression);
        if (filterSets.some(set => enabledCollectionFilterSet(set, values)) && !listens) {
          context.report({ node: node.startTag, messageId: 'event' });
        }
        checkChildren(node);
      },
    }) ?? {};
  },
};

function slottedFilterFields(node, componentName) {
  if (componentName(node) === 'acornfilterset') {
    const disabled = attribute(node, 'disabled');
    return disabled && (!disabled.directive || literal(disabled) === true)
      ? [] : [attribute(node, 'fields')?.value?.expression];
  }
  if (['acorncollection', 'acornresourceassignment'].includes(componentName(node))) return [];
  return elements(node).flatMap(child => slottedFilterFields(child, componentName));
}

const collectionFilterHasColumn = {
  meta: {
    type: 'problem',
    schema: [],
    messages: { missing: 'Show the "{{field}}" column when all columns are shown for this filtered collection.' },
  },
  create(context) {
    const program = context.sourceCode.ast;
    const { components, values } = setupBindings(program);
    const componentName = node => components.get(tag(node)) ?? tag(node);
    const helpers = new Map();
    for (const statement of program.body) {
      if (statement.type !== 'ImportDeclaration' || !/\/collection-filters(?:\.ts)?$/.test(statement.source.value)) continue;
      for (const specifier of statement.specifiers) {
        if (specifier.type === 'ImportSpecifier') helpers.set(specifier.local.name, specifier.imported.name);
      }
    }
    const binding = (node, name) => attribute(node, name)?.value?.expression;
    const labelKey = label => typeof label === 'string' ? label.trim().toLowerCase() : undefined;
    return context.sourceCode.parserServices.defineTemplateBodyVisitor?.({
      VElement(node) {
        const assignment = componentName(node) === 'acornresourceassignment';
        if (!assignment && componentName(node) !== 'acorndatatable') return;
        const owner = assignment ? node : collectionTableOwner(node);
        if (!owner || !assignment && componentName(owner) !== 'acorncollection') return;

        const fields = elements(owner).filter(child => slot(child) === 'filters')
          .flatMap(child => slottedFilterFields(child, componentName));
        const filterSet = collectionProperty(binding(owner, 'value'), 'filterSet', values);
        if (collectionProperty(filterSet, 'disabled', values)?.value !== true) {
          fields.push(collectionProperty(filterSet, 'fields', values));
        }
        const filters = fields.flatMap(field => collectionArrayItems(field, values))
          .map(field => collectionField(field, helpers, values))
          .filter(field => typeof field.id === 'string');
        if (!filters.length) return;

        const columns = assignment ? binding(node, 'property-columns') ?? binding(node, 'propertyColumns')
          : collectionProperty(binding(node, 'value'), 'columns', values);
        const definitions = columns || !assignment ? collectionArrayItems(columns, values) : [];
        const configured = definitions.map(column => collectionField(column, helpers, values));
        if (configured.some(column => !column.id && !column.label)) return;

        const reported = new Set();
        for (const filter of filters) {
          if (reported.has(filter.id) || configured.some(column => !column.actions && (
            column.id === filter.id || labelKey(filter.label) && labelKey(column.label) === labelKey(filter.label)
          ))) continue;
          reported.add(filter.id);
          context.report({ node: node.startTag, messageId: 'missing', data: { field: filter.label || filter.id } });
        }
      },
    }) ?? {};
  },
};

function staticProperty(object, name) {
  const properties = namedProperties(object, name);
  return properties.length === 1 && properties[0].value.type === 'Literal' ? properties[0].value.value : undefined;
}

function validTabCompositions(node) {
  const tabs = objectValue(node);
  if (!tabs?.properties.length) return false;
  const seen = new Set();
  return tabs.properties.every(property => {
    if (property.type !== 'Property' || property.computed) return false;
    const id = property.key.name ?? property.key.value;
    if (typeof id !== 'string' || !id.trim() || id !== id.trim() || seen.has(id)) return false;
    seen.add(id);
    const tab = objectValue(property.value);
    if (!tab) return false;
    const label = staticProperty(tab, 'label');
    return typeof label === 'string' && Boolean(label.trim()) && Boolean(compositionContract(staticProperty(tab, 'type'), 'tab'));
  });
}

const requireRoutedViewRegistration = {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      registry: 'Declare the routed views as an object of explicit route registrations.',
      entry: 'Declare this route with a static path and Vue view owner.',
      type: 'Declare a registered semantic composition type and placement for this route.',
      reason: 'Explain why this route uses the other composition type.',
      tabs: 'Declare tabs on a tabbed view with unique IDs, visible labels and composition types registered for tab placement.',
    },
  },
  create(context) {
    return {
      'VariableDeclarator[id.name="routedViews"]'(node) {
        const table = objectValue(node.init);
        if (!table) {
          context.report({ node, messageId: 'registry' });
          return;
        }
        for (const property of table.properties) {
          const view = property.type === 'Property' && !property.computed && objectValue(property.value);
          if (!view || !String(staticProperty(view, 'path') ?? '').startsWith('/') ||
            !/^src\/components\/.+\.vue$/.test(staticProperty(view, 'file') ?? '')) {
            context.report({ node: property, messageId: 'entry' });
            continue;
          }
          const type = staticProperty(view, 'type');
          const placement = staticProperty(view, 'placement');
          if (!compositionContract(type, placement)) context.report({ node: property, messageId: 'type' });
          const tabs = namedProperties(view, 'tabs');
          if (tabs.length && (type !== 'tabbed' || tabs.length !== 1 || !validTabCompositions(tabs[0].value))) {
            context.report({ node: tabs[0], messageId: 'tabs' });
          }
          if (type === 'other') {
            const reason = staticProperty(view, 'reason');
            if (typeof reason !== 'string' || !reason.trim()) context.report({ node: property, messageId: 'reason' });
          }
        }
      },
    };
  },
};

const useRegisteredNavigationPath = {
  meta: { type: 'problem', schema: [], messages: { path: 'Reference a registered routedViews entry for this navigation path.' } },
  create(context) {
    return {
      'Property[key.name="path"]'(node) {
        const value = node.value;
        const entry = value.object;
        if (value.type !== 'MemberExpression' || value.computed || value.property.name !== 'path' ||
          entry.type !== 'MemberExpression' || entry.object.name !== 'routedViews') {
          context.report({ node, messageId: 'path' });
          return;
        }
        const key = entry.computed
          ? (entry.property.type === 'Literal' ? entry.property.value : undefined)
          : entry.property.name;
        if (key !== undefined && !Object.hasOwn(routedViews, key)) context.report({ node, messageId: 'path' });
      },
    };
  },
};

const validateAgentLabViewHeader = {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      registry: 'Declare Lab pages as an array of named page objects.',
      treatment: 'Use a named viewHeader treatment with kind, reason and parent.',
      reason: 'Explain why this page needs a different view header.',
      parent: 'Point the breadcrumb to a different registered Lab page that uses the standard header.',
    },
  },
  create(context) {
    return {
      'VariableDeclarator[id.name="agentLabPages"]'(node) {
        const registry = unwrapType(node.init);
        const pages = registry?.type === 'ArrayExpression' ? registry.elements.map(objectValue) : [];
        if (!pages.length || pages.some(page => !page || typeof staticProperty(page, 'id') !== 'string' ||
          page.properties.some(property => property.type !== 'Property' || property.computed))) {
          context.report({ node, messageId: 'registry' });
          return;
        }
        const byId = new Map(pages.map(page => [staticProperty(page, 'id'), page]));
        for (const page of pages) {
          const choices = namedProperties(page, 'viewHeader');
          if (!choices.length) continue;
          const [choice] = choices;
          const treatment = objectValue(choice.value);
          if (choices.length !== 1 || !treatment || staticProperty(treatment, 'kind') !== agentLabBreadcrumbHeader ||
            treatment.properties.some(property => property.type !== 'Property' || property.computed ||
              !['kind', 'parent', 'reason'].includes(property.key.name ?? property.key.value))) {
            context.report({ node: choice, messageId: 'treatment' });
            continue;
          }
          const reason = staticProperty(treatment, 'reason');
          if (typeof reason !== 'string' || !reason.trim()) context.report({ node: choice, messageId: 'reason' });
          const parent = staticProperty(treatment, 'parent');
          const registeredParent = byId.get(parent);
          if (!registeredParent || registeredParent === page || namedProperties(registeredParent, 'viewHeader').length) {
            context.report({ node: choice, messageId: 'parent' });
          }
        }
      },
    };
  },
};

export default {
  rules: {
    'primary-button-is-last': primaryButtonIsLast,
    'dialog-close-uses-header-icon': dialogCloseUsesHeaderIcon,
    'no-task-footer-dismissal': noTaskFooterDismissal,
    'navigation-toggle-is-leading': navigationToggleIsLeading,
    'management-collection-row-dividers': managementCollectionRowDividers,
    'collection-filter-has-column': collectionFilterHasColumn,
    'require-numeric-cell-marker': requireNumericCellMarker,
    'model-chip-inline-in-tables': modelChipInlineInTables,
    'require-collection-filter-set': requireCollectionFilterSet,
    'report-card-chart-controls-in-actions': reportCardChartControlsInActions,
    'report-card-menu-uses-small-trigger': reportCardMenuUsesSmallTrigger,
    'report-titles-and-spacing': reportTitlesAndSpacing,
    'report-table-uses-card-inset': reportTableUsesCardInset,
    'tabbed-collection-uses-page-header': tabbedCollectionUsesPageHeader,
    'supporting-copy-has-an-anchor': supportingCopyHasAnAnchor,
    'metadata-matches-header-scope': metadataMatchesHeaderScope,
    'no-state-in-descriptions': noStateInDescriptions,
    'no-required-markers-in-field-labels': noRequiredMarkersInFieldLabels,
    'require-declared-view-regions': requireDeclaredViewRegions,
    'require-declared-data-states': requireDeclaredDataStates,
    'require-declared-report-region': requireDeclaredReportRegion,
    'require-declared-composition': requireCompositionContract,
    'require-section-navigation-headers': requireSectionNavigationHeaders,
    'require-agent-lab-layout': requireAgentLabLayout,
    'require-declared-routed-view': requireRoutedViewRegistration,
    'require-declared-navigation-path': useRegisteredNavigationPath,
    'validate-agent-lab-view-header': validateAgentLabViewHeader,
  },
};
