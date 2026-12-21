/**
 * Shared fetch-mock factories for the stall-boundedness pins: a connection
 * that accepts but never responds must reject when the caller's abort signal
 * fires (which is what real browsers do), and responsive mocks capture the
 * request signal so tests can assert timeout wiring without wall-clock waits.
 */
import { vi } from 'vitest';

export function stubStalledFetch() {
  vi.stubGlobal('fetch', vi.fn().mockImplementation((_url, options) => new Promise((_resolve, reject) => {
    options?.signal?.addEventListener('abort', () => {
      const err = new Error('The operation was aborted');
      err.name = 'AbortError';
      reject(err);
    });
  })));
}

export function stubJsonResponseFetch(body, onSignal) {
  vi.stubGlobal('fetch', vi.fn().mockImplementation(async (_url, options) => {
    onSignal?.(options?.signal);
    return { ok: true, json: async () => body };
  }));
}

export function stubMidBodyStallFetch() {
  // Headers resolve instantly but body consumption never completes — the trap
  // fetch()-resolution-on-headers creates, where only the caller's watchdog
  // can end the stall. json() rejects with AbortError when the signal fires,
  // matching real browser behavior.
  vi.stubGlobal('fetch', vi.fn().mockImplementation(async (_url, options) => ({
    ok: true,
    status: 200,
    json: () => new Promise((_resolve, reject) => {
      options?.signal?.addEventListener('abort', () => {
        const err = new Error('The operation was aborted');
        err.name = 'AbortError';
        reject(err);
      });
    }),
  })));
}

export function stubNonJsonBodyFetch() {
  vi.stubGlobal('fetch', vi.fn().mockImplementation(async () => ({
    ok: true,
    status: 200,
    json: async () => { throw new SyntaxError('Unexpected token < in JSON'); },
  })));
}

export function stubMidBodyNetworkErrorFetch() {
  // A connection reset mid-body rejects json() with a TypeError while the
  // watchdog has not fired — must NOT be swallowed into the non-JSON
  // null-data fallback, or a network failure renders as empty results.
  vi.stubGlobal('fetch', vi.fn().mockImplementation(async () => ({
    ok: true,
    status: 200,
    json: async () => { throw new TypeError('terminated'); },
  })));
}
