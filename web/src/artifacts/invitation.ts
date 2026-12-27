import { z } from 'zod';

const clock = z.iso.time({ precision: -1 });
const fields = z.object({
  date: z.iso.date(), endDate: z.iso.date().optional(), start: clock, end: clock,
  timeZone: z.string().nonempty().refine(zone => {
    try { new Intl.DateTimeFormat('en', { timeZone: zone }); return !/^[+-]/.test(zone); }
    catch { return false; }
  }),
});
const content = z.object({ title: z.string().trim().optional(), recipients: z.string(), agenda: z.string() });
export function inOrder({ date, endDate, start, end }: z.infer<typeof fields>) {
  return !endDate || endDate === date ? start < end : date < endDate;
}
export const schedule = fields.refine(inOrder);
export const invitation = z.union([
  content.extend(fields.shape).refine(inOrder),
  content.extend({ when: z.string().nonempty() }),
]);
export type Invitation = z.infer<typeof invitation>;
export type ScheduledInvitation = z.infer<typeof schedule> & { endDate: string; title: string; recipients: string; agenda: string };

export function displayWhen(when: Invitation) {
  if ('when' in when) return when.when;
  // Format the civil date independently of the browser's time zone.
  const date = (day: string) => new Date(day).toLocaleDateString('en-US', { dateStyle: 'full', timeZone: 'UTC' });
  const time = (value: string) => new Date(when.date + 'T' + value + 'Z')
    .toLocaleTimeString('en-US', { timeStyle: 'short', timeZone: 'UTC' }).replace(' ', '\u00a0');
  const endDate = when.endDate && when.endDate !== when.date ? date(when.endDate) + ' · ' : '';
  return date(when.date) + ' · ' + time(when.start) + '–' + endDate + time(when.end) + ' (' + when.timeZone.replaceAll('_', ' ') + ')';
}
