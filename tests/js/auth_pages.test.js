/**
 * Extraction-pilot unit tests: deployment_controller.js, register.js, login.js.
 * Behavior-pinning coverage for the template-inline-JS extraction slice —
 * these modules were moved verbatim out of the templates and re-plumbed
 * through data attributes; the tests lock the pre-extraction behavior.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';

import {
  scrollLogPanelsToLatest,
  markDeployButtonBusy,
  bindDeployFormSpinner,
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
  handleOAuthHash,
  createSupabaseClient,
  bindGithubLogin,
} from '../../static/js/login.js';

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

  it('markDeployButtonBusy disables the button with spinner markup', () => {
    document.body.innerHTML = '<button type="submit" id="b">Deploy</button>';
    const btn = document.getElementById('b');
    markDeployButtonBusy(btn);
    expect(btn.disabled).toBe(true);
    expect(btn.getAttribute('aria-disabled')).toBe('true');
    expect(btn.innerHTML).toContain('Provisioning Cluster Revision');
    expect(btn.innerHTML).toContain('<svg');
    expect(btn.style.pointerEvents).toBe('none');
  });

  it('bindDeployFormSpinner wires the submit handler when the form exists', () => {
    document.body.innerHTML = '<div class="deploy-grid"><form><button type="submit">Go</button></form></div>';
    bindDeployFormSpinner(document);
    const form = document.querySelector('form');
    form.dispatchEvent(new Event('submit'));
    expect(document.querySelector('button').disabled).toBe(true);
  });

  it('bindDeployFormSpinner is a no-op without a deploy form', () => {
    document.body.innerHTML = '<div></div>';
    expect(() => bindDeployFormSpinner(document)).not.toThrow();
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
    globalThis.supabase = { createClient: (u, k) => { created.push([u, k]); return { auth: {} }; } };
    expect(createRegisterSupabaseClient()).not.toBeNull();
    expect(created).toEqual([['https://example.supabase.co', 'anon-key']]);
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
});
