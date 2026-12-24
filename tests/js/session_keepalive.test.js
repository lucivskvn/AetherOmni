/**
 * Auth-1 session keepalive heartbeat pins: the client half of revocation
 * propagation. Server-side staleness enforcement is worthless if the browser
 * never revalidates — these pins lock the heartbeat's self-governing behavior.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';

import {
  createKeepaliveClient,
  postSessionRevalidation,
  startSessionKeepalive,
} from '../../static/js/session_keepalive.js';

function stubSupabaseSdk(session) {
  globalThis.supabase = {
    createClient: vi.fn(() => ({
      auth: {
        getSession: vi.fn(async () => ({ data: { session } })),
      },
    })),
  };
}

describe('createKeepaliveClient', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
    document.body.dataset.supabaseUrl = '';
    document.body.dataset.supabaseKey = '';
    delete globalThis.supabase;
  });

  it('returns null when supabase credentials are absent (offline mode)', () => {
    expect(createKeepaliveClient()).toBeNull();
  });

  it('returns null when the SDK bundle is not loaded', () => {
    document.body.dataset.supabaseUrl = 'https://project.supabase.co';
    document.body.dataset.supabaseKey = 'key';
    expect(createKeepaliveClient()).toBeNull();
  });

  it('creates a PKCE client when configured', () => {
    document.body.dataset.supabaseUrl = 'https://project.supabase.co';
    document.body.dataset.supabaseKey = 'key';
    stubSupabaseSdk(null);
    const client = createKeepaliveClient();
    expect(client).not.toBeNull();
    expect(globalThis.supabase.createClient).toHaveBeenCalledWith(
      'https://project.supabase.co',
      'key',
      expect.objectContaining({ auth: expect.objectContaining({ flowType: 'pkce' }) }),
    );
  });
});

describe('postSessionRevalidation', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('posts the access token with CSRF header when present', async () => {
    document.body.innerHTML = '<input type="hidden" name="csrfmiddlewaretoken" value="tok-123">';
    const fetchMock = vi.fn(async () => ({ status: 200 }));
    globalThis.fetch = fetchMock;

    await postSessionRevalidation('access-abc');

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/auth/supabase-session-refresh/');
    expect(init.method).toBe('POST');
    expect(init.headers['X-CSRFToken']).toBe('tok-123');
    expect(JSON.parse(init.body).access_token).toBe('access-abc');
  });

  it('omits the CSRF header when no token input exists', async () => {
    const fetchMock = vi.fn(async () => ({ status: 200 }));
    globalThis.fetch = fetchMock;

    await postSessionRevalidation('access-abc');

    const [, init] = fetchMock.mock.calls[0];
    expect(init.headers['X-CSRFToken']).toBeUndefined();
  });
});

describe('startSessionKeepalive', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    document.body.innerHTML = '';
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  function makeClient(session) {
    return {
      auth: {
        getSession: vi.fn(async () => ({ data: { session } })),
      },
    };
  }

  it('posts the live access token on the first beat', async () => {
    const fetchMock = vi.fn(async () => ({ status: 200 }));
    globalThis.fetch = fetchMock;
    const client = makeClient({ access_token: 'live-token' });

    startSessionKeepalive(client);
    await vi.advanceTimersByTimeAsync(0);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(JSON.parse(fetchMock.mock.calls[0][1].body).access_token).toBe('live-token');
  });

  it('no-ops when the client has no session (anonymous page)', async () => {
    const fetchMock = vi.fn(async () => ({ status: 200 }));
    globalThis.fetch = fetchMock;
    const client = makeClient(null);

    startSessionKeepalive(client);
    await vi.advanceTimersByTimeAsync(0);

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('stops permanently after a 401 rejection', async () => {
    const fetchMock = vi.fn(async () => ({ status: 401 }));
    globalThis.fetch = fetchMock;
    const client = makeClient({ access_token: 'revoked' });

    startSessionKeepalive(client);
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Even after several interval cycles, no further posts fire.
    await vi.advanceTimersByTimeAsync(60 * 60 * 1000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('keeps beating across transient network failures', async () => {
    let calls = 0;
    globalThis.fetch = vi.fn(async () => {
      calls += 1;
      if (calls === 1) {
        throw new Error('network down');
      }
      return { status: 200 };
    });
    const client = makeClient({ access_token: 'live' });

    startSessionKeepalive(client);
    await vi.advanceTimersByTimeAsync(0);
    expect(calls).toBe(1);

    // The 15-minute interval fires again despite the first beat's failure.
    await vi.advanceTimersByTimeAsync(15 * 60 * 1000 + 100);
    expect(calls).toBeGreaterThanOrEqual(2);
  });
});
