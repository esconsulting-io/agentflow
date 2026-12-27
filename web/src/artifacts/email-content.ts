import DOMPurify from 'dompurify';

export const splitRecipients = (value: string) =>
  value.split(/[,;\n]+/).map(address => address.trim()).filter(Boolean);

export function validRecipient(value: string) {
  const address = value.match(/^[^<>]*<([^<>]+)>$/)?.[1] ?? value;
  return /^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$/.test(address);
}

// The wire format is a string. Keep untouched plain text byte-for-byte on unrelated edits.
export function emailHtml(body: string) {
  if (!/^\s*<(?:p|div|h[1-6]|ul|ol|blockquote|strong|b|em|a|br)\b/i.test(body)) {
    return body.split(/\r?\n/).map(line => {
      const p = document.createElement('p');
      p.textContent = line;
      return line ? p.outerHTML : '<p><br></p>';
    }).join('');
  }
  return DOMPurify.sanitize(body, {
    ALLOWED_TAGS: ['p','div','br','strong','em','b','i','s','u','a','ol','ul','li','blockquote','pre','code','h1','h2','h3','h4','h5','h6'],
    ALLOWED_ATTR: ['href'], ALLOWED_URI_REGEXP: /^(https?:|mailto:)/i,
    ALLOW_DATA_ATTR: false, ALLOW_ARIA_ATTR: false,
  });
}
