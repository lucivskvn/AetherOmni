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
