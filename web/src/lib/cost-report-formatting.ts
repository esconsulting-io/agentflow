import { costAmount, costExactMoney } from './cost-budget';

export const costReportLocale = 'en-US';
export const costReportCurrency = {
  style: 'currency', currency: 'USD', maximumFractionDigits: 2, trailingZeroDisplay: 'stripIfInteger',
} as const;
const currency = new Intl.NumberFormat(costReportLocale, costReportCurrency);

export function costReportMoney(value: number | null | undefined, exact?: string | null): string {
  const amount = costAmount(value, exact);
  if (amount === null || (amount !== 0 && Math.abs(amount) < 0.01)) return costExactMoney(amount, exact);
  return currency.format(amount);
}
