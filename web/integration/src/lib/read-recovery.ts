export const readRetryDelays = [1000, 3000, 8000];
let readRetryLimit = 0;
let activeRetries = 0;

export function hasReadRetryCapacity() {
  return activeRetries < 2;
}

export function reserveReadRetry() {
  activeRetries++;
  return () => { activeRetries--; };
}

export function readResponseError(message: string, response: Response) {
  return Object.assign(new Error(message), { status: response.status, response });
}

export function readFailure(reason: unknown): { retryable: boolean; status?: number; retryAfter?: number } {
  let status: number | undefined;
  let statusError: (Error & { response?: unknown; retryable?: unknown; retry_after_seconds?: unknown }) | undefined;
  let cause = reason;
  const visited = new Set<Error>();
  while (cause instanceof Error && !visited.has(cause)) {
    visited.add(cause);
    const code = 'status_code' in cause ? cause.status_code : 'status' in cause ? cause.status : undefined;
    if (status === undefined && typeof code === 'number' && code > 0) {
      status = code;
      statusError = cause;
    } else if (statusError && !(statusError.response instanceof Response) && 'response' in cause && cause.response instanceof Response) {
      statusError = cause;
    }
    if (cause.cause === undefined) break;
    cause = cause.cause;
  }
  if (status) {
    const header = statusError?.response instanceof Response ? statusError.response.headers.get('Retry-After') : undefined;
    const retryAfter = header ? (/^\d+$/.test(header) ? Number(header) : (Date.parse(header) - Date.now()) / 1000) : undefined;
    return {
      status,
      retryable: [408, 429, 500, 502, 503, 504].includes(status) && statusError?.retryable !== false,
      retryAfter: typeof statusError?.retry_after_seconds === 'number' ? statusError.retry_after_seconds : retryAfter,
    };
  }
  return {
    retryable: cause instanceof DOMException && ['AbortError', 'TimeoutError', 'NetworkError'].includes(cause.name) ||
      cause instanceof TypeError && /fetch|network|load failed/i.test(cause.message),
  };
}

export function artifactLabel(type: string) {
  if (type === 'change_results') return 'change summary';
  return /^[a-z]+(?:_[a-z]+)*$/.test(type) ? type.replaceAll('_', ' ') : 'artifact';
}

export function artifactReadError(reason: unknown, label = 'artifact') {
  const { status, retryable } = readFailure(reason);
  const message = status === 401 ? 'Sign in to view this ' + label + '.'
    : status === 403 ? 'You don’t have access to this ' + label + '.'
    : status === 404 || status === 410 ? 'This ' + label + ' is no longer available.'
    : 'Couldn’t load this ' + label + '.';
  return { message, retryable };
}

export function mediaReadError(reason: unknown, label: 'audio' | 'image') {
  const { status, retryable } = readFailure(reason);
  const unavailable = status === 403 || status === 404 || status === 410;
  return Object.assign(new Error(unavailable ? 'This ' + label + ' is unavailable.' : 'Couldn’t load ' + label + '.', { cause: reason }), { retryable });
}

export function rememberReadRateLimit(failure: ReturnType<typeof readFailure>) {
  if (failure.status === 429 && failure.retryAfter && failure.retryAfter > 0 && Number.isFinite(failure.retryAfter)) {
    readRetryLimit = Math.max(readRetryLimit, Date.now() + failure.retryAfter * 1000);
  }
}

export function delay(milliseconds: number, signal: AbortSignal) {
  return new Promise<void>(resolve => {
    const finish = () => {
      clearTimeout(timer);
      signal.removeEventListener('abort', finish);
      resolve();
    };
    const timer = setTimeout(finish, milliseconds);
    signal.addEventListener('abort', finish, { once: true });
    if (signal.aborted) finish();
  });
}

function canRetryNow() {
  return typeof window !== 'undefined' && navigator.onLine && !document.hidden;
}

export async function retryRead<T>(
  read: (signal: AbortSignal) => Promise<T>,
  signal: AbortSignal,
  onFailure?: (reason: unknown) => void,
): Promise<T> {
  signal.throwIfAborted();
  try {
    while (typeof window !== 'undefined' && Date.now() < readRetryLimit) {
      await delay(Math.min(readRetryLimit - Date.now(), 2_147_483_647), signal);
      signal.throwIfAborted();
    }
    return await read(signal);
  } catch (error) {
    signal.throwIfAborted();
    onFailure?.(error);
    const failure = readFailure(error);
    rememberReadRateLimit(failure);
    const now = Date.now();
    const wait = readRetryDelays[0]! * (1 + Math.random() * 0.15);
    if (!failure.retryable || !canRetryNow() || readRetryLimit > now + wait) throw error;
    await delay(wait, signal);
    signal.throwIfAborted();
    const deadline = now + 2500;
    while (canRetryNow() && !hasReadRetryCapacity() && Date.now() < deadline) {
      await delay(100, signal);
      signal.throwIfAborted();
    }
    if (!canRetryNow() || !hasReadRetryCapacity() || Date.now() < readRetryLimit) throw error;
    const release = reserveReadRetry();
    try {
      const attempt = AbortSignal.any([signal, AbortSignal.timeout(Math.max(1, now + 30_000 - Date.now()))]);
      return await read(attempt);
    } catch (retryError) {
      rememberReadRateLimit(readFailure(retryError));
      throw retryError;
    } finally {
      release();
    }
  }
}
