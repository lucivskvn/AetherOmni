/**
 * Extraction-pilot unit tests: deployment_controller.js, register.js, login.js.
 * Behavior-pinning coverage for the template-inline-JS extraction slice —
 * these modules were moved verbatim out of the templates and re-plumbed
 * through data attributes; the tests lock the pre-extraction behavior.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';

import {
  scrollLogPanelsToLatest,
} from '../../static/js/deployment_controller.js';

import {
  reportRegisterError,
  createRegisterSupabaseClient,
  bindGithubRegister,
} from '../../static/js/register.js';

import {
  readLoginPageConfig,
  reportClientError,
  exchangeSupabaseToken,
  handleOAuthCode,
  handleOAuthHash,
  createSupabaseClient,
  bindGithubLogin,
} from '../../static/js/login.js';

function stubLoginLocation(url) {
  const originalLocation = globalThis.location;
  const loc = new URL(url);
  const state = { navigated: null };
  delete globalThis.location;
  globalThis.location = {
    search: loc.search,
    hash: '',
    origin: 'http://localhost',
    set href(v) { state.navigated = v; },
    get href() { return state.navigated || loc.href; },
  };
  return {
    state,
    restore() {
      delete globalThis.location;
      globalThis.location = originalLocation;
    },
  };
}

describe('deployment_controller', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('scrolls every log panel to its latest entry', () => {
    document.body.innerHTML = '<div data-log-panel id="p1"></div><div data-log-panel id="p2"></div>';
    const p1 = document.getElementById('p1');
    const p2 = document.getElementById('p2');
    Object.defineProperty(p1, 'scrollHeight', { value: 500, configurable: true });
    Object.defineProperty(p2, 'scrollHeight', { value: 900, configurable: true });
    scrollLogPanelsToLatest(document);
    expect(p1.scrollTop).toBe(500);
    expect(p2.scrollTop).toBe(900);
  });

  it('tolerates a page without log panels', () => {
    expect(() => scrollLogPanelsToLatest(document)).not.toThrow();
  });



});

describe('register page OAuth', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
    delete document.body.dataset.supabaseUrl;
    delete document.body.dataset.supabaseKey;
    delete globalThis.supabase;
    delete globalThis.showClientSideAlert;
  });

  it('reports misconfiguration through showClientSideAlert when available', () => {
    const spy = vi.fn();
    globalThis.showClientSideAlert = spy;
    reportRegisterError('boom');
    expect(spy).toHaveBeenCalledWith('boom', 'error');
  });

  it('createRegisterSupabaseClient returns null and alerts when keys are missing', () => {
    const spy = vi.fn();
    globalThis.showClientSideAlert = spy;
    expect(createRegisterSupabaseClient()).toBeNull();
    expect(spy).toHaveBeenCalledWith('Supabase integration is not configured for OAuth.', 'error');
  });

  it('createRegisterSupabaseClient reports a missing SDK', () => {
    document.body.dataset.supabaseUrl = 'https://example.supabase.co';
    document.body.dataset.supabaseKey = 'anon-key';
    const spy = vi.fn();
    globalThis.showClientSideAlert = spy;
    expect(createRegisterSupabaseClient()).toBeNull();
    expect(spy).toHaveBeenCalledWith('Supabase SDK failed to load.', 'error');
  });

  it('createRegisterSupabaseClient constructs the client when configured', () => {
    document.body.dataset.supabaseUrl = 'https://example.supabase.co';
    document.body.dataset.supabaseKey = 'anon-key';
    const created = [];
    globalThis.supabase = { createClient: (u, k, opts) => { created.push([u, k, opts]); return { auth: {} }; } };
    expect(createRegisterSupabaseClient()).not.toBeNull();
    // Registration shares the login page's PKCE callback consumption, so the
    // initiation must use the same browser-bound flow (see login.js).
    expect(created).toEqual([['https://example.supabase.co', 'anon-key', { auth: { flowType: 'pkce', detectSessionInUrl: false } }]]);
  });

  it('bindGithubRegister wires the OAuth redirect through data-login-url', async () => {
    document.body.innerHTML = '<button id="btn-github-register" data-login-url="/login/">x</button>';
    document.body.dataset.supabaseUrl = 'https://example.supabase.co';
    document.body.dataset.supabaseKey = 'anon-key';
    const signIn = vi.fn().mockResolvedValue({ error: null });
    globalThis.supabase = { createClient: () => ({ auth: { signInWithOAuth: signIn } }) };
    bindGithubRegister();
    document.getElementById('btn-github-register').click();
    await vi.waitFor(() => expect(signIn).toHaveBeenCalled());
    const args = signIn.mock.calls[0][0];
    expect(args.provider).toBe('github');
    expect(args.options.redirectTo).toContain('/login/');
  });

  it('bindGithubRegister is a no-op without the button', () => {
    expect(() => bindGithubRegister()).not.toThrow();
  });

  it('surfaces signInWithOAuth errors through the alert channel', async () => {
    document.body.innerHTML = '<button id="btn-github-register" data-login-url="/login/">x</button>';
    document.body.dataset.supabaseUrl = 'https://example.supabase.co';
    document.body.dataset.supabaseKey = 'anon-key';
    const spy = vi.fn();
    globalThis.showClientSideAlert = spy;
    globalThis.supabase = { createClient: () => ({ auth: { signInWithOAuth: vi.fn().mockResolvedValue({ error: { message: 'IdP down' } }) } }) };
    bindGithubRegister();
    document.getElementById('btn-github-register').click();
    await vi.waitFor(() => expect(spy).toHaveBeenCalledWith('IdP down', 'error'));
  });
});

// Shared scaffolding for the stall-boundedness pins: the exchange must
// surface the timeout copy whenever the watchdog fires, regardless of
// whether the stall is pre-response or mid-body.
async function expectExchangeTimeoutCopy(stubFactory) {
  vi.useFakeTimers();
  document.body.innerHTML = '<input type="hidden" name="csrfmiddlewaretoken" value="c">';
  const helpers = await import('./fetch_stall_helpers.js');
  helpers[stubFactory]();
  const errorCalls = [];
  globalThis.showClientSideAlert = (msg, kind) => errorCalls.push([msg, kind]);
  const stub = stubLoginLocation('http://localhost/login/');
  try {
    exchangeSupabaseToken({ exchangeUrl: '/x/', dashboardUrl: '/d/' }, 'tok');
    await vi.advanceTimersByTimeAsync(31000);
    await vi.waitFor(() => expect(errorCalls.length).toBeGreaterThan(0));
    expect(errorCalls[0][0]).toContain('timed out');
  } finally {
    vi.useRealTimers();
    stub.restore();
    vi.unstubAllGlobals();
    delete globalThis.showClientSideAlert;
  }
}

describe('login page OAuth', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
    delete document.body.dataset.supabaseUrl;
    delete document.body.dataset.supabaseKey;
    delete globalThis.supabase;
    delete globalThis.showClientSideAlert;
  });

  it('readLoginPageConfig returns the container dataset', () => {
    document.body.innerHTML = '<div class="login-container" data-reset-url="/r" data-exchange-url="/x"></div>';
    const config = readLoginPageConfig(document);
    expect(config.resetUrl).toBe('/r');
    expect(config.exchangeUrl).toBe('/x');
  });

  it('readLoginPageConfig degrades to an empty object without the container', () => {
    expect(readLoginPageConfig(document)).toEqual({});
  });

  it('reportClientError falls back through the alert channel', () => {
    const spy = vi.fn();
    globalThis.showClientSideAlert = spy;
    reportClientError('nope');
    expect(spy).toHaveBeenCalledWith('nope', 'error');
  });

  it('handleOAuthHash ignores empty hashes', () => {
    globalThis.history.replaceState(null, '', '/login/');
    expect(() => handleOAuthHash({})).not.toThrow();
  });

  it('handleOAuthHash redirects recovery flows to the reset URL preserving params', () => {
    globalThis.history.replaceState(null, '', '/login/#access_token=tok&type=recovery');
    handleOAuthHash({ resetUrl: '/reset/' });
    // jsdom navigation is not implemented; the hash strip is the observable half
    expect(globalThis.location.hash === '' || globalThis.location.href.includes('reset')).toBe(true);
  });

  it('handleOAuthHash posts non-recovery tokens to the exchange endpoint', async () => {
    globalThis.history.replaceState(null, '', '/login/#access_token=tok123&type=signup');
    document.body.innerHTML = '<input type="hidden" name="csrfmiddlewaretoken" value="csrf-val">';
    const fetchSpy = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
    vi.stubGlobal('fetch', fetchSpy);
    handleOAuthHash({ exchangeUrl: '/exchange/', dashboardUrl: '/dash/' });
    await vi.waitFor(() => expect(fetchSpy).toHaveBeenCalled());
    const [url, init] = fetchSpy.mock.calls[0];
    expect(url).toBe('/exchange/');
    expect(init.method).toBe('POST');
    expect(init.headers['X-CSRFToken']).toBe('csrf-val');
    expect(JSON.parse(init.body).access_token).toBe('tok123');
    vi.unstubAllGlobals();
  });

  it('handleOAuthHash forwards the refresh token as the server-side renewal credential', async () => {
    // Auth-1 redesign pin: the browser wipes its SDK session after exchange,
    // so the renewal credential must reach the server in this one-shot post
    // or no revalidation pipeline exists for OAuth logins at all.
    globalThis.history.replaceState(null, '', '/login/#access_token=tok123&refresh_token=refr456&type=signup');
    document.body.innerHTML = '<input type="hidden" name="csrfmiddlewaretoken" value="csrf-val">';
    const fetchSpy = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
    vi.stubGlobal('fetch', fetchSpy);
    handleOAuthHash({ exchangeUrl: '/exchange/', dashboardUrl: '/dash/' });
    await vi.waitFor(() => expect(fetchSpy).toHaveBeenCalled());
    const [, init] = fetchSpy.mock.calls[0];
    expect(JSON.parse(init.body).refresh_token).toBe('refr456');
    vi.unstubAllGlobals();
  });



  it('exchangeSupabaseToken is stall-bounded and surfaces a timeout signal', async () => {
    // Round-13 pin: a connection that never responds must not strand the user
    // until the browser TCP timeout — the access_token is already stripped
    // from the URL, so a silent hang is unrecoverable. The watchdog must abort
    // the fetch and surface the timeout message. The pre-fix shape carries no
    // abort signal at all: advancing time never rejects the fetch, so no error
    // ever surfaces.
    await expectExchangeTimeoutCopy('stubStalledFetch');
  });

  it('exchangeSupabaseToken surfaces the timeout copy when the body stalls mid-parse', async () => {
    // CodeRabbit #598 pin: headers can arrive promptly while the body stalls —
    // the watchdog then fires during res.json(). Pre-fix the parse fallback
    // swallowed the AbortError into {}, misreporting the stall as a generic
    // authentication failure instead of the timeout the user can act on.
    await expectExchangeTimeoutCopy('stubMidBodyStallFetch');
  });

  it('exchangeSupabaseToken passes an abort signal to fetch', async () => {
    // Structural half of the pin: the request must carry a signal — without
    // one the watchdog has nothing to fire on.
    document.body.innerHTML = '<input type="hidden" name="csrfmiddlewaretoken" value="c">';
    let capturedSignal = null;
    const { stubJsonResponseFetch } = await import('./fetch_stall_helpers.js');
    stubJsonResponseFetch({}, (signal) => { capturedSignal = signal; });
    const stub = stubLoginLocation('http://localhost/login/');
    try {
      exchangeSupabaseToken({ exchangeUrl: '/x/', dashboardUrl: '/d/' }, 'tok');
      await vi.waitFor(() => expect(stub.state.navigated).toBeTruthy());
      expect(capturedSignal).toBeInstanceOf(AbortSignal);
    } finally {
      stub.restore();
      vi.unstubAllGlobals();
    }
  });

  it('exchangeSupabaseToken honors a local next path over the dashboard default', async () => {
    // C5 regression pin: a user bounced to /login/?next=/document/<uuid>/ who
    // signs in with OAuth must land on the deep link — the password form already
    // round-trips it, and dropping it strands OAuth users on the dashboard.
    document.body.innerHTML = '<input type="hidden" name="csrfmiddlewaretoken" value="c">';
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) }));
    const stub = stubLoginLocation('http://localhost/login/?next=/document/abc-123/');
    try {
      exchangeSupabaseToken({ exchangeUrl: '/x/', dashboardUrl: '/d/' }, 'tok');
      await vi.waitFor(() => expect(stub.state.navigated).toBe('/document/abc-123/'));
    } finally {
      stub.restore();
      vi.unstubAllGlobals();
    }
  });

  it('exchangeSupabaseToken rejects protocol-relative and backslash next paths', async () => {
    // The complement: open-redirect shapes must fall back to the dashboard.
    document.body.innerHTML = '<input type="hidden" name="csrfmiddlewaretoken" value="c">';
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) }));
    for (const evil of ['//evil.com/x', String.raw`/\evil.com`, '/.//evil.com/x']) {
      const stub = stubLoginLocation('http://localhost/login/?next=' + encodeURIComponent(evil));
      try {
        exchangeSupabaseToken({ exchangeUrl: '/x/', dashboardUrl: '/d/' }, 'tok');
        await vi.waitFor(() => expect(stub.state.navigated).toBe('/d/'));
      } finally {
        stub.restore();
      }
    }
    vi.unstubAllGlobals();
  });

  it('exchangeSupabaseToken reports server-side failures', async () => {
    document.body.innerHTML = '<input type="hidden" name="csrfmiddlewaretoken" value="c">';
    const spy = vi.fn();
    globalThis.showClientSideAlert = spy;
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, json: async () => ({ error: 'rate limited' }) }));
    exchangeSupabaseToken({ exchangeUrl: '/x/', dashboardUrl: '/d/' }, 'tok');
    await vi.waitFor(() => expect(spy).toHaveBeenCalledWith('rate limited', 'error'));
    vi.unstubAllGlobals();
  });

  it('exchangeSupabaseToken tolerates transport errors without throwing', async () => {
    document.body.innerHTML = '';
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('network down')));
    const consoleSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    exchangeSupabaseToken({ exchangeUrl: '/x/', dashboardUrl: '/d/' }, 'tok');
    await vi.waitFor(() => expect(consoleSpy).toHaveBeenCalled());
    consoleSpy.mockRestore();
    vi.unstubAllGlobals();
  });

  it('createSupabaseClient mirrors the register guard chain', () => {
    const spy = vi.fn();
    globalThis.showClientSideAlert = spy;
    expect(createSupabaseClient()).toBeNull();
    expect(spy).toHaveBeenCalledWith('Supabase integration is not configured for OAuth.', 'error');
  });

  it('bindGithubLogin wires the OAuth flow when configured', async () => {
    document.body.innerHTML = '<button id="btn-github-login">x</button>';
    document.body.dataset.supabaseUrl = 'https://example.supabase.co';
    document.body.dataset.supabaseKey = 'anon-key';
    const signIn = vi.fn().mockResolvedValue({ error: null });
    globalThis.supabase = { createClient: () => ({ auth: { signInWithOAuth: signIn } }) };
    bindGithubLogin({ loginUrl: '/login/' });
    document.getElementById('btn-github-login').click();
    await vi.waitFor(() => expect(signIn).toHaveBeenCalled());
    expect(signIn.mock.calls[0][0].options.redirectTo).toContain('/login/');
  });

  it('bindGithubLogin is a no-op without the button', () => {
    expect(() => bindGithubLogin({ loginUrl: '/login/' })).not.toThrow();
  });

  it('createSupabaseClient opts into PKCE with manual URL detection', () => {
    // The login-CSRF binding depends on this configuration: implicit callbacks
    // are not browser-bound. detectSessionInUrl stays off so consumption is
    // driven deterministically by handleOAuthCode.
    document.body.dataset.supabaseUrl = 'https://example.supabase.co';
    document.body.dataset.supabaseKey = 'anon-key';
    const createSpy = vi.fn().mockReturnValue({ auth: {} });
    globalThis.supabase = { createClient: createSpy };
    createSupabaseClient();
    expect(createSpy).toHaveBeenCalledWith(
      'https://example.supabase.co',
      'anon-key',
      { auth: { flowType: 'pkce', detectSessionInUrl: false } }
    );
  });

  it('handleOAuthCode exchanges the code and posts the session token', async () => {
    globalThis.history.replaceState(null, '', '/login/?code=authcode123&sb_flow_id=xyz');
    document.body.innerHTML = '<input type="hidden" name="csrfmiddlewaretoken" value="csrf-val">';
    document.body.dataset.supabaseUrl = 'https://example.supabase.co';
    document.body.dataset.supabaseKey = 'anon-key';
    const exchange = vi.fn().mockResolvedValue({
      data: { session: { access_token: 'pkce-tok' } },
      error: null,
    });
    globalThis.supabase = {
      createClient: () => ({ auth: { exchangeCodeForSession: exchange, signOut: vi.fn().mockResolvedValue({}) } }),
    };
    const fetchSpy = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
    vi.stubGlobal('fetch', fetchSpy);

    await handleOAuthCode({ exchangeUrl: '/exchange/', dashboardUrl: '/dash/' });

    expect(exchange).toHaveBeenCalledWith('authcode123');
    await vi.waitFor(() => expect(fetchSpy).toHaveBeenCalled());
    expect(JSON.parse(fetchSpy.mock.calls[0][1].body).access_token).toBe('pkce-tok');
    // The code must not linger in the address bar: it is single-use material.
    expect(globalThis.location.search).not.toContain('code=');
    vi.unstubAllGlobals();
  });

  it('handleOAuthCode strips only flow params and preserves next', async () => {
    globalThis.history.replaceState(null, '', '/login/?next=/docs/&code=abc');
    document.body.dataset.supabaseUrl = 'https://example.supabase.co';
    document.body.dataset.supabaseKey = 'anon-key';
    globalThis.supabase = {
      createClient: () => ({
        auth: {
          exchangeCodeForSession: vi.fn().mockResolvedValue({ data: { session: null }, error: null }),
          signOut: vi.fn().mockResolvedValue({}),
        },
      }),
    };
    await handleOAuthCode({ exchangeUrl: '/x/', dashboardUrl: '/d/' });
    expect(globalThis.location.search).toContain('next=%2Fdocs%2F');
    expect(globalThis.location.search).not.toContain('code=');
  });

  it('handleOAuthCode keeps next through the successful server handoff', async () => {
    // The success path strips the fragment via stripHashFromAddressBar inside
    // exchangeSupabaseToken — that helper must not drop the query with it:
    // a failed exchange that falls back to form sign-in still needs next.
    globalThis.history.replaceState(null, '', '/login/?next=/docs/&code=abc');
    document.body.innerHTML = '<input type="hidden" name="csrfmiddlewaretoken" value="c">';
    document.body.dataset.supabaseUrl = 'https://example.supabase.co';
    document.body.dataset.supabaseKey = 'anon-key';
    globalThis.supabase = {
      createClient: () => ({
        auth: {
          exchangeCodeForSession: vi.fn().mockResolvedValue({
            data: { session: { access_token: 'tok' } },
            error: null,
          }),
          signOut: vi.fn().mockResolvedValue({}),
        },
      }),
    };
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) }));
    await handleOAuthCode({ exchangeUrl: '/x/', dashboardUrl: '/d/' });
    await vi.waitFor(() => {
      expect(globalThis.location.search).toContain('next=%2Fdocs%2F');
    });
    expect(globalThis.location.search).not.toContain('code=');
    vi.unstubAllGlobals();
  });

  it('handleOAuthCode surfaces exchange failure honestly without posting', async () => {
    // A missing verifier (cross-browser return) or replayed code rejects the
    // exchange — the user must see the failure, never a silent dead-end.
    globalThis.history.replaceState(null, '', '/login/?code=authcode123');
    document.body.dataset.supabaseUrl = 'https://example.supabase.co';
    document.body.dataset.supabaseKey = 'anon-key';
    globalThis.supabase = {
      createClient: () => ({
        auth: {
          exchangeCodeForSession: vi.fn().mockResolvedValue({ data: {}, error: new Error('pkce verifier missing') }),
          signOut: vi.fn().mockResolvedValue({}),
        },
      }),
    };
    const alertSpy = vi.fn();
    globalThis.showClientSideAlert = alertSpy;
    const fetchSpy = vi.fn();
    vi.stubGlobal('fetch', fetchSpy);
    const consoleSpy = vi.spyOn(console, 'error').mockImplementation(() => {});

    await handleOAuthCode({ exchangeUrl: '/x/', dashboardUrl: '/d/' });

    expect(fetchSpy).not.toHaveBeenCalled();
    expect(alertSpy).toHaveBeenCalledWith(
      'OAuth sign-in verification failed — please try signing in again.',
      'error'
    );
    consoleSpy.mockRestore();
    vi.unstubAllGlobals();
  });

  it('handleOAuthCode is a no-op without a code parameter', async () => {
    globalThis.history.replaceState(null, '', '/login/');
    await expect(handleOAuthCode({})).resolves.toBeUndefined();
  });
});
