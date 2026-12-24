/**
 * Auth-1 session keepalive heartbeat pins: the client half of revocation
 * propagation. Server-side renewal holds the credential; the client is a
 * bare poster — these pins lock the self-governing behavior that keeps
 * anonymous pages quiet and dead sessions silent.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';

import {
  keepaliveCsrfToken,
  postSessionRevalidation,
  startSessionKeepalive,
  KEEPALIVE_REFRESH_URL,
} from '../../static/js/session_keepalive.js';

describe('keepaliveCsrfToken', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('prefers the csrftoken cookie — formless pages still carry the header', () => {
    // Canonical Django source: form-input tokens exist only on pages with
    // forms, and the heartbeat fires on every authenticated page.
    document.cookie = 'csrftoken=cookie-token';
    expect(keepaliveCsrfToken()).toBe('cookie-token');
    document.cookie = 'csrftoken=; expires=Thu, 01 Jan 1970 00:00:00 GMT';
  });

  it('falls back to the form input when no cookie is set', () => {
    document.body.innerHTML = '<input name="csrfmiddlewaretoken" value="form-token">';
    expect(keepaliveCsrfToken()).toBe('form-token');
  });
}

);

describe('postSessionRevalidation', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('posts an empty body — renewal is server-driven, no browser token rides', async () => {
    const fetchMock = vi.fn(async () => ({ status: 200 }));
    globalThis.fetch = fetchMock;
    await postSessionRevalidation();
    const [, init] = fetchMock.mock.calls[0];
    expect(fetchMock.mock.calls[0][0]).toBe(KEEPALIVE_REFRESH_URL);
    expect(JSON.parse(init.body)).toEqual({});
    expect(init.credentials).toBe('same-origin');
  });
});

describe('startSessionKeepalive', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    document.body.innerHTML = '';
    document.body.dataset.authenticated = '0';
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('never fires on anonymous pages — zero network noise', () => {
    const fetchMock = vi.fn(async () => ({ status: 200 }));
    globalThis.fetch = fetchMock;
    document.body.dataset.authenticated = '0';
    startSessionKeepalive();
    vi.advanceTimersByTime(20 * 60 * 1000);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('beats immediately and on interval for authenticated pages', async () => {
    const fetchMock = vi.fn(async () => ({ status: 200 }));
    globalThis.fetch = fetchMock;
    document.body.dataset.authenticated = '1';
    startSessionKeepalive();
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(15 * 60 * 1000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('stops permanently on a 401 — dead sessions go silent', async () => {
    const fetchMock = vi.fn(async () => ({ status: 401 }));
    globalThis.fetch = fetchMock;
    document.body.dataset.authenticated = '1';
    const handle = startSessionKeepalive();
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(handle.isStopped()).toBe(true);
    await vi.advanceTimersByTimeAsync(30 * 60 * 1000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('keeps beating through transient network failures', async () => {
    let calls = 0;
    const fetchMock = vi.fn(async () => {
      calls += 1;
      if (calls === 1) throw new Error('offline');
      return { status: 200 };
    });
    globalThis.fetch = fetchMock;
    document.body.dataset.authenticated = '1';
    const handle = startSessionKeepalive();
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(15 * 60 * 1000);
    expect(handle.isStopped()).toBe(false);
    expect(fetchMock.mock.calls.length).toBeGreaterThanOrEqual(2);
  });
});
