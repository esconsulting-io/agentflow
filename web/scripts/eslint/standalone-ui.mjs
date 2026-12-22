import htmlSyntax from 'postcss-html';
import { isElement, normalizeTag, tag, elements, attribute, literal, slot, slotNames, isHeadingElement, unwrapType, namedProperties, staticProperty } from './vue-template.mjs';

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

function setupBindings(program) {
  const components = new Map();
  const values = new Map();
  for (const statement of program.body) {
    if (statement.type === 'ImportDeclaration' &&
      (statement.source.value === '@es-agentflow/acorn-ui-vue' || statement.source.value.endsWith('/AcornTypography'))) {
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
    'no-state-in-descriptions': noStateInDescriptions,
    'no-required-markers-in-field-labels': noRequiredMarkersInFieldLabels,
  },
};
