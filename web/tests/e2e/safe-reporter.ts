import type { FullResult, Reporter, TestCase, TestResult } from "@playwright/test/reporter";

export default class SafeReporter implements Reporter {
  private passed: string[] = [];
  private failed = false;
  printsToStdio() { return true; }
  onStdOut() {}
  onStdErr() {}
  onError() { process.stdout.write("UNVERIFIED connected-auth runner-prerequisites\n"); }
  onTestEnd(test: TestCase, result: TestResult) {
    const id = test.title;
    if (id !== "e2e/auth.signin.start" && id !== "e2e/auth.callback.success") { this.failed = true; return; }
    if (result.status === "passed") this.passed.push(id);
    else {
      this.failed = true;
      const phase = result.errors.map((error) => error.message?.match(/^Connected (?:sign-in|callback|auth) failed: ([a-z-]+)\.$/)?.[1])
        .find((value) => value && /^(runtime|entry|authorize|hosted-login|callback)$/.test(value));
      process.stdout.write(`FAIL ${id} ${phase ?? "runner"}\n`);
    }
  }
  onEnd(result: FullResult) {
    if (result.status === "passed" && this.passed.length === 1 && !this.failed) {
      const id = this.passed[0]!;
      process.stdout.write(`PASS ${id} ${id === "e2e/auth.callback.success" ? "callback-only" : "hosted-login-only"}\n`);
    }
  }
}
