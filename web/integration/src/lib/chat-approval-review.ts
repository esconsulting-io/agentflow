import type { ApprovalCardReview, ApprovalCardSummaryRow } from '@es-agentflow/acorn-ui-elements';

const redacted = '[REDACTED]';
const credentialKey = /^(authorization|proxyauthorization|bearer|cookie|setcookie|appid)$|(?:apikey|credentials?|password|passwd|privatekey|secret|token)$/i;
const isCredential = (key: string) => credentialKey.test(key.replace(/[^a-z0-9]/gi, ''));
const record = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

export function redactApprovalText(value: string): string {
  return value
    .replace(/-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----/g, redacted)
    .replace(/\b((?:proxy[-_ ]?)?authorization|(?:set[-_ ]?)?cookie)(["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\r\n"']+)/gi, '$1$2' + redacted)
    .replace(/\bBearer\s+[A-Za-z0-9._~+/=-]+/gi, 'Bearer ' + redacted)
    .replace(/\b(https?:\/\/)[^/\s:@]+:[^/\s@]+@/gi, '$1' + redacted + '@')
    .replace(/\b(api[-_ ]?key|appid|(?:[a-z]+[-_ ])?token|(?:[a-z]+[-_ ])?secret|password|passwd|private[-_ ]?key|credentials?)(["']?\s*[:=]\s*)("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^,\s;&#]+)/gi, '$1$2' + redacted)
    .replace(/\b(?:sk-[A-Za-z0-9][A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,})\b/g, redacted);
}

function redact(value: unknown): unknown {
  if (typeof value === 'string') {
    const parsed = parse(value);
    return record(parsed) || Array.isArray(parsed) ? JSON.stringify(redact(parsed)) : redactApprovalText(value);
  }
  if (Array.isArray(value)) return value.map(redact);
  if (record(value)) {
    return Object.fromEntries(Object.entries(value).map(([key, item]) => [
      redactApprovalText(key), isCredential(key) ? redacted : redact(item),
    ]));
  }
  return value;
}

function parse(value: unknown): unknown {
  if (typeof value !== 'string') return value;
  try { return JSON.parse(value); } catch { return value; }
}

export function redactToolInput(input: string): string {
  const parsed = parse(input);
  return typeof parsed === 'string' ? redactApprovalText(input) : JSON.stringify(redact(parsed), null, 2);
}

function displayName(value: string): string {
  const words = value.replace(/([a-z0-9])([A-Z])/g, '$1 $2').replace(/[_-]+/g, ' ').trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function displayValue(value: unknown): string | undefined {
  if (typeof value === 'string') return value.trim() && value;
  if (typeof value === 'number') return String(value);
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (record(value)) return displayValue(value.email ?? value.address ?? value.name ?? value.title ?? value.label);
}

function summaryRow(id: string, label: string, value: unknown): ApprovalCardSummaryRow | undefined {
  if (Array.isArray(value)) {
    const items = value.flatMap((item, index) => {
      const text = displayValue(item);
      return text ? [{ id: String(index), text, badge: record(item) && item.external === true ? 'External' : undefined }] : [];
    });
    if (items.length) return { id, label, kind: 'list', items };
  }
  const text = displayValue(value);
  if (text) return { id, label, kind: 'text', value: text, badge: record(value) && value.external === true ? 'External' : undefined };
}

function summaryFields(args: Record<string, unknown>): Record<string, unknown> {
  for (const key of ['input', 'args', 'parameters', 'tool_input']) {
    const nested = parse(args[key]);
    if (record(nested)) return { ...args, ...nested };
  }
  return args;
}

function emailTarget(value: unknown): string | undefined {
  if (!record(value)) return displayValue(value);
  const subject = displayValue(value.subject) ?? 'Email';
  const sender = displayValue(value.from);
  return sender ? subject + ' from ' + sender : subject;
}

export type ChatApprovalReview = Omit<ApprovalCardReview, 'id'>;

export function prepareApprovalReview(
  tool: string,
  args: unknown,
  rawPreview: unknown,
  invalidParameters: boolean,
): { title: string; review: ChatApprovalReview } {
  const cleanArgs = redact(parse(args));
  const fields = record(cleanArgs) ? summaryFields(cleanArgs) : {};
  const cleanPreview = redact(parse(rawPreview));
  const preview = record(cleanPreview) ? cleanPreview : {};
  const rows: ApprovalCardSummaryRow[] = [];
  const add = (key: string, label: string, value: unknown) => {
    const row = summaryRow(key, label, value);
    if (row) rows.push(row);
  };
  let title = displayName(redactApprovalText(tool)) || 'Tool';
  let consequence = displayValue(preview.consequence);
  if (/^send email$/i.test(title)) {
    const resolved = ['to', 'cc', 'bcc', 'attachments'].every(key => Array.isArray(preview[key]));
    for (const [key, label] of [['to', 'To'], ['cc', 'Cc'], ['bcc', 'Bcc']] as const) {
      const recipients = parse(resolved ? preview[key] : fields[key]);
      add(key, label, typeof recipients === 'string' ? recipients.split(/[,;]/).map(item => item.trim()) : recipients);
    }
    add('subject', 'Subject', preview.subject ?? fields.subject);
    const attachmentNames = resolved ? preview.attachments : undefined;
    const attachments = [fields.attachments, fields.email_attachment_ids]
      .reduce<number>((count, value) => count + (Array.isArray(value) ? value.length : value ? 1 : 0), 0);
    add('attachments', 'Attachments', Array.isArray(attachmentNames) && attachmentNames.length
      ? attachmentNames : attachments ? attachments + (attachments === 1 ? ' file' : ' files') : undefined);
    const reply = preview.reply_to ?? fields.reply_to_email_id ?? fields.in_reply_to;
    const forward = preview.forward ?? fields.forward_email_id ?? fields.forwarded_message_id;
    add('reply', 'Reply to', emailTarget(reply));
    add('forward', 'Forwarding', emailTarget(forward));
    add('message', 'Message', fields.body ?? fields.message ?? fields.text);
    if (forward) title = 'Forward email';
    else if (reply) title = 'Reply to email';
    if (fields.reply_all === true && !resolved) {
      consequence ??= 'Reply all also sends to recipients on the original email.';
    }
  } else {
    const changes = fields.changes ?? fields.fields ?? fields.properties;
    const visibleFields = record(changes) ? { ...fields, ...changes } : fields;
    for (const [key, value] of Object.entries(visibleFields)) {
      if (!isCredential(key)) add(key, displayName(key), value);
      if (rows.length === 8) break;
    }
    if (/^delete records?$/i.test(title)) consequence ??= 'Approving deletes the selected records.';
  }
  return {
    title,
    review: {
      summary: rows,
      consequence,
      parameters: args === undefined ? undefined : typeof cleanArgs === 'string' ? cleanArgs : JSON.stringify(cleanArgs, null, 2),
      invalidParameters,
    },
  };
}
