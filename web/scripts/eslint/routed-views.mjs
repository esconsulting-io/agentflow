import { compositionContract, rootCompositionMarkers } from '../ui-compositions.mjs';
import { routedViews } from '../../src/lib/routed-views.ts';
import { agentLabBreadcrumbHeader } from '../../src/lib/workspace-navigation.ts';
import { isElement, normalizeTag, tag, elements, attribute, literal, slot, slotNames, isHeadingElement, unwrapType, namedProperties, staticProperty } from './vue-template.mjs';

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

function objectValue(node) {
  node = unwrapType(node);
  return node?.type === 'ObjectExpression' ? node : undefined;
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
