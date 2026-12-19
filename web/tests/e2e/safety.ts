import { test as base } from "@playwright/test";

export function sanitizeErrors(errors: { message?: string; stack?: string; errorContext?: string }[]) {
  for (const error of errors) {
    const match = error.message?.match(/^Connected (sign-in|callback) failed: (runtime|entry|authorize|hosted-login|callback)\.$/);
    error.message = `Connected ${match?.[1] ?? "auth"} failed: ${match?.[2] ?? "runner"}.`;
    error.stack = undefined;
    error.errorContext = undefined;
  }
}

export const test = base.extend({});
test.afterEach(async ({}, info) => { sanitizeErrors(info.errors); });
