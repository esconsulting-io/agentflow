export function createReportDateFormatter(locale: string, { timeZone, includeYear }: {
  timeZone: string;
  includeYear: boolean;
}): Intl.DateTimeFormat {
  return new Intl.DateTimeFormat(locale, {
    month: 'short', day: 'numeric', ...(includeYear ? { year: 'numeric' } : {}), timeZone,
  });
}
