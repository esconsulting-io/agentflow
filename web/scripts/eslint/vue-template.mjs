export const isElement = node => node?.type === 'VElement';

export const normalizeTag = name => name.replace(/-/g, '').toLowerCase();

export const tag = node => normalizeTag(node.rawName);

export const elements = node => node.children.filter(isElement);

export function attribute(node, name) {
  return node.startTag.attributes.find(attr => attr.directive
    ? attr.key.name.name === 'bind' && attr.key.argument?.name === name
    : attr.key.name === name);
}

export function literal(attr) {
  if (!attr?.directive) return attr?.value?.value;
  const expression = attr.value?.expression;
  return expression?.type === 'Literal' ? expression.value : undefined;
}

export function slot(node) {
  const directive = node.startTag.attributes.find(attr => attr.directive && attr.key.name.name === 'slot');
  return directive?.key.argument?.name ?? literal(attribute(node, 'slot'));
}

export function slotNames(node) {
  const name = slot(node);
  if (name) return [name];
  const expression = attribute(node, 'slot')?.value?.expression;
  if (expression?.type !== 'ConditionalExpression') return [];
  return [expression.consequent, expression.alternate]
    .filter(branch => branch.type === 'Literal' && typeof branch.value === 'string')
    .map(branch => branch.value);
}

export function isHeadingElement(node) {
  if (/^h[1-6]$/.test(tag(node))) return true;
  const choice = tag(node) === 'component' && attribute(node, 'is')?.value?.expression;
  return choice?.type === 'ConditionalExpression' && [choice.consequent, choice.alternate]
    .every(branch => branch.type === 'Literal' && /^h[1-6]$/.test(branch.value));
}

export function unwrapType(node) {
  while (node?.type === 'TSAsExpression' || node?.type === 'TSSatisfiesExpression') node = node.expression;
  return node;
}

export function namedProperties(object, name) {
  return object.properties.filter(property =>
    property.type === 'Property' && !property.computed && (property.key.name ?? property.key.value) === name);
}

export function staticProperty(object, name) {
  const properties = namedProperties(object, name);
  return properties.length === 1 && properties[0].value.type === 'Literal' ? properties[0].value.value : undefined;
}
