/**
 * Final extraction slice coverage: base.js (turnstile + theme),
 * document_detail.js (SFT preview modal), reset_password_confirm.js.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';

import {
  onTurnstileSuccess,
  onTurnstileExpired,
  onTurnstileSuccessRegister,
  onTurnstileSuccessForgot,
  clearTurnstileToken,
  showTurnstileValidationError,
  clearTurnstileValidationError,
  initTurnstileFormWiring,
  initThemeToggle,
  currentSiteTheme,
  renderTurnstileWidget,
  renderAllTurnstileWidgets,
  rerenderTurnstileWidgetsForTheme,
  loadTurnstileApiAndRender,
  hasRenderableTurnstileWidget,
} from '../../static/js/base.js';

import {
  extractPairText,
  buildPairCard,
  showModalError,
  loadPairsIntoModal,
} from '../../static/js/document_detail.js';

import {
  captureRecoveryToken,
  showMissingTokenError,
  showError,
  updatePasswordWithToken,
} from '../../static/js/reset_password_confirm.js';

function widgetDom(theme) {
  document.body.innerHTML = `
    <form id="login-form">
      <input type="hidden" name="cf-turnstile-response" id="cf-turnstile-response">
      <div class="cf-turnstile-widget">
        <div class="cf-turnstile" data-sitekey="site-key-1"
          data-response-field="false"
          data-callback="onTurnstileSuccess"
          data-expired-callback="onTurnstileExpired"
          data-error-callback="onTurnstileError"></div>
      </div>
    </form>`;
  if (theme) document.documentElement.dataset.theme = theme;
}

describe('base.js turnstile callbacks', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('onTurnstileSuccess copies the token into the login hidden input', () => {
    document.body.innerHTML = '<input type="hidden" id="cf-turnstile-response">';
    onTurnstileSuccess('tok-1');
    expect(document.getElementById('cf-turnstile-response').value).toBe('tok-1');
  });

  it('onTurnstileSuccessRegister/Forgot target their own fields', () => {
    document.body.innerHTML = `
      <input type="hidden" id="cf-turnstile-response-register">
      <input type="hidden" id="cf-turnstile-response-forgot">`;
    onTurnstileSuccessRegister('tok-r');
    onTurnstileSuccessForgot('tok-f');
    expect(document.getElementById('cf-turnstile-response-register').value).toBe('tok-r');
    expect(document.getElementById('cf-turnstile-response-forgot').value).toBe('tok-f');
  });

  it('onTurnstileExpired clears the login token', () => {
    document.body.innerHTML = '<input type="hidden" id="cf-turnstile-response" value="x">';
    onTurnstileExpired();
    expect(document.getElementById('cf-turnstile-response').value).toBe('');
  });

  it('clearTurnstileToken tolerates missing fields', () => {
    expect(() => clearTurnstileToken('nonexistent')).not.toThrow();
  });

  it('showTurnstileValidationError renders an assertive error once', () => {
    document.body.innerHTML = '<form><div class="cf-turnstile-widget"></div></form>';
    const form = document.querySelector('form');
    const widget = form.querySelector('.cf-turnstile-widget');
    globalThis.HTMLElement.prototype.scrollIntoView = vi.fn();
    showTurnstileValidationError(form, widget);
    const err = form.querySelector('[data-turnstile-error]');
    expect(err).not.toBeNull();
    expect(err.getAttribute('role')).toBe('alert');
    expect(err.textContent).toContain('CAPTCHA verification is required');
  });

  it('clearTurnstileValidationError removes the rendered error', () => {
    document.body.innerHTML = '<form><input type="hidden" id="cf"><div data-turnstile-error="true">x</div></form>';
    clearTurnstileValidationError(document.getElementById('cf'));
    expect(document.querySelector('[data-turnstile-error]')).toBeNull();
  });
});

describe('document_detail pair extraction', () => {
  it('extractPairText prefers prompt/completion fields', () => {
    const { rawQ, rawA } = extractPairText({ prompt: 'P', completion: 'C' });
    expect(rawQ).toBe('P');
    expect(rawA).toBe('C');
  });

  it('extractPairText falls back to the messages array', () => {
    const { rawQ, rawA } = extractPairText({ messages: [{}, { content: 'mq' }, { content: 'ma' }] });
    expect(rawQ).toBe('mq');
    expect(rawA).toBe('ma');
  });

  it('buildPairCard escapes nothing because textContent never parses HTML', () => {
    const card = buildPairCard({ prompt: '<script>alert(1)</script>', completion: '<b>x</b>', metadata: { page_number: 2, anchor_id: 'a&b' } }, 0);
    expect(card.querySelector('script')).toBeNull();
    expect(card.textContent).toContain('<script>alert(1)</script>');
    expect(card.textContent).toContain('PAIR #1 (Page 2)');
    expect(card.textContent).toContain('#a&b');
  });

  it('buildPairCard falls back to page-derived anchor for empty anchor ids', () => {
    const card = buildPairCard({ prompt: 'q', completion: 'a', metadata: { page_number: 4, anchor_id: '' } }, 0);
    expect(card.textContent).toContain('#page-4');
  });

  it('showModalError renders message via textContent with error styling', () => {
    document.body.innerHTML = '<div id="m"></div>';
    const body = document.getElementById('m');
    showModalError(body, new Error('boom'));
    expect(body.textContent).toContain('boom');
    expect(body.style.color).toBeTruthy();
  });

  it('loadPairsIntoModal renders fetched pairs as cards', async () => {
    document.body.innerHTML = '<button id="b" data-preview-url="/p/"></button><div id="m"></div>';
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ pairs: [{ prompt: 'q1', completion: 'a1', metadata: {} }] }),
    }));
    await loadPairsIntoModal(document.getElementById('b'), document.getElementById('m'));
    expect(document.getElementById('m').textContent).toContain('q1');
    vi.unstubAllGlobals();
  });

  it('loadPairsIntoModal surfaces server errors', async () => {
    document.body.innerHTML = '<button id="b" data-preview-url="/p/"></button><div id="m"></div>';
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: false,
      status: 500,
      json: async () => ({ error: 'generation unavailable' }),
    }));
    await loadPairsIntoModal(document.getElementById('b'), document.getElementById('m'));
    expect(document.getElementById('m').textContent).toContain('generation unavailable');
    vi.unstubAllGlobals();
  });

  it('loadPairsIntoModal handles non-JSON responses', async () => {
    // A genuine non-JSON body rejects json() with a SyntaxError — that class
    // alone takes the HTTP-status fallback. Non-SyntaxError rejections are
    // transport failures and propagate to the network copy instead.
    document.body.innerHTML = '<button id="b" data-preview-url="/p/"></button><div id="m"></div>';
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => { throw new SyntaxError('Unexpected token < in JSON'); },
    }));
    await loadPairsIntoModal(document.getElementById('b'), document.getElementById('m'));
    expect(document.getElementById('m').textContent).toContain('HTTP 200');
    vi.unstubAllGlobals();
  });

  it('loadPairsIntoModal shows the empty state for zero pairs', async () => {
    document.body.innerHTML = '<button id="b" data-preview-url="/p/"></button><div id="m"></div>';
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({ pairs: [] }) }));
    await loadPairsIntoModal(document.getElementById('b'), document.getElementById('m'));
    expect(document.getElementById('m').textContent).toContain('No dataset pairs');
    vi.unstubAllGlobals();
  });
});

describe('reset_password_confirm', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
    globalThis.history.replaceState(null, '', '/reset/');
  });

  it('captureRecoveryToken returns null without a hash', () => {
    expect(captureRecoveryToken()).toBeNull();
  });

  it('captureRecoveryToken accepts recovery-typed tokens', () => {
    globalThis.history.replaceState(null, '', '/reset/#access_token=tok&type=recovery');
    expect(captureRecoveryToken()).toBe('tok');
  });

  it('captureRecoveryToken rejects non-recovery types', () => {
    globalThis.history.replaceState(null, '', '/reset/#access_token=tok&type=signup');
    expect(captureRecoveryToken()).toBeNull();
  });

  it('showMissingTokenError disables the form and links to forgot', () => {
    document.body.innerHTML = `
      <div id="err"></div>
      <form id="f"><input type="password"><button>go</button></form>`;
    showMissingTokenError(document.getElementById('err'), document.getElementById('f'), '/forgot/');
    expect(document.getElementById('err').querySelector('a').getAttribute('href')).toBe('/forgot/');
    expect(document.querySelector('input').disabled).toBe(true);
    expect(document.querySelector('button').disabled).toBe(true);
  });

  it('showError displays the message', () => {
    document.body.innerHTML = '<div id="err"></div>';
    showError(document.getElementById('err'), 'nope');
    expect(document.getElementById('err').textContent).toBe('nope');
    expect(document.getElementById('err').style.display).toBe('block');
  });

  it('updatePasswordWithToken posts to the supabase user endpoint', async () => {
    const fetchSpy = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ id: 'u' }) });
    vi.stubGlobal('fetch', fetchSpy);
    await updatePasswordWithToken('https://x.supabase.co/', 'anon', 'tok', 'newpass123');
    const [url, init] = fetchSpy.mock.calls[0];
    expect(url).toBe('https://x.supabase.co/auth/v1/user');
    expect(init.method).toBe('PUT');
    expect(init.headers.Authorization).toBe('Bearer tok');
    expect(JSON.parse(init.body).password).toBe('newpass123');
    vi.unstubAllGlobals();
  });

  it('updatePasswordWithToken aborts stalled requests with curated timeout copy', async () => {
    // Regression pin: this was the last unbounded fetch in the client — a
    // connection that stops emitting bytes without closing wedged the submit
    // button until the browser TCP timeout, on a form whose recovery token is
    // already stripped from the URL (reload = missing-token dead end).
    vi.useFakeTimers();
    vi.stubGlobal('fetch', vi.fn((url, init) => new Promise((resolve, reject) => {
      expect(init.signal).toBeDefined();
      init.signal.addEventListener('abort', () => {
        const err = new Error('The operation was aborted');
        err.name = 'AbortError';
        reject(err);
      });
    })));
    const promise = updatePasswordWithToken('https://x.co', 'k', 't', 'p');
    const assertion = expect(promise).rejects.toThrow('timed out');
    await vi.advanceTimersByTimeAsync(31000);
    await assertion;
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('updatePasswordWithToken rejects with the server error message', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: false,
      json: async () => ({ msg: 'weak password' }),
    }));
    await expect(updatePasswordWithToken('https://x.co', 'k', 't', 'p')).rejects.toThrow('weak password');
    vi.unstubAllGlobals();
  });
});

describe('base.js wiring (direct init invocation)', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
    document.documentElement.dataset.theme = 'dark';
    localStorage.clear();
  });

  it('blocks CAPTCHA-incomplete form submission with a validation error', () => {
    document.body.innerHTML = `
      <form id="login-form">
        <input type="hidden" id="cf-turnstile-response" value="">
        <div class="cf-turnstile-widget"></div>
        <button type="submit">go</button>
      </form>`;
    globalThis.HTMLElement.prototype.scrollIntoView = vi.fn();
    initTurnstileFormWiring();
    const form = document.getElementById('login-form');
    const submitEvent = new Event('submit', { cancelable: true });
    form.dispatchEvent(submitEvent);
    expect(submitEvent.defaultPrevented).toBe(true);
    expect(form.querySelector('[data-turnstile-error]')).not.toBeNull();
  });

  it('allows submission when the token is present', () => {
    document.body.innerHTML = `
      <form id="login-form">
        <input type="hidden" id="cf-turnstile-response" value="tok">
        <div class="cf-turnstile-widget"></div>
        <button type="submit">go</button>
      </form>`;
    initTurnstileFormWiring();
    const submitEvent = new Event('submit', { cancelable: true });
    document.getElementById('login-form').dispatchEvent(submitEvent);
    expect(submitEvent.defaultPrevented).toBe(false);
  });

  it('theme toggle flips the dataset theme and persists it', () => {
    document.documentElement.dataset.theme = 'dark';
    document.body.innerHTML = `
      <button id="theme-toggle-btn"></button>
      <span id="theme-sun-icon"></span><span id="theme-moon-icon"></span>`;
    initThemeToggle();
    document.getElementById('theme-toggle-btn').click();
    expect(document.documentElement.dataset.theme).toBe('light');
    expect(localStorage.getItem('theme')).toBe('light');
    const btn = document.getElementById('theme-toggle-btn');
    expect(btn.getAttribute('aria-pressed')).toBe('false');
    document.getElementById('theme-toggle-btn').click();
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(btn.getAttribute('aria-pressed')).toBe('true');
  });

  it('theme init renders dark-mode icon state', () => {
    document.documentElement.dataset.theme = 'dark';
    document.body.innerHTML = `
      <button id="theme-toggle-btn"></button>
      <span id="theme-sun-icon"></span><span id="theme-moon-icon"></span>`;
    initThemeToggle();
    expect(document.getElementById('theme-sun-icon').style.display).toBe('inline-block');
    expect(document.getElementById('theme-moon-icon').style.display).toBe('none');
  });
});
describe('base.js explicit turnstile rendering', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
    document.documentElement.dataset.theme = 'dark';
    delete globalThis.turnstile;
    document.head.querySelectorAll('script[data-turnstile-api]').forEach((s) => s.remove());
  });


  it('currentSiteTheme maps the dataset theme with dark as the default', () => {
    document.documentElement.dataset.theme = 'light';
    expect(currentSiteTheme()).toBe('light');
    document.documentElement.dataset.theme = 'dark';
    expect(currentSiteTheme()).toBe('dark');
    delete document.documentElement.dataset.theme;
    expect(currentSiteTheme()).toBe('dark');
  });

  it('renders the widget with the effective site theme, not the OS theme', () => {
    widgetDom('light');
    const render = vi.fn().mockReturnValue('widget-1');
    globalThis.turnstile = { render };
    renderAllTurnstileWidgets();
    expect(render).toHaveBeenCalledTimes(1);
    const options = render.mock.calls[0][1];
    expect(options.theme).toBe('light');
    expect(options.sitekey).toBe('site-key-1');
    expect(options['response-field']).toBe(false);
    expect(typeof options.callback).toBe('function');
    expect(typeof options['expired-callback']).toBe('function');
    expect(typeof options['error-callback']).toBe('function');
  });

  it('resolves the dark theme when the document is dark', () => {
    widgetDom('dark');
    const render = vi.fn().mockReturnValue('widget-1');
    globalThis.turnstile = { render };
    renderAllTurnstileWidgets();
    expect(render.mock.calls[0][1].theme).toBe('dark');
  });

  it('keeps the tracked widget and skips re-render when removal fails', () => {
    widgetDom('dark');
    const render = vi.fn().mockReturnValue('widget-1');
    const remove = vi.fn(() => {
      throw new Error('remove exploded');
    });
    globalThis.turnstile = { render, remove };
    renderAllTurnstileWidgets();
    const container = document.querySelector('.cf-turnstile');
    expect(container.dataset.turnstileWidgetId).toBe('widget-1');

    rerenderTurnstileWidgetsForTheme();
    // The failed removal must not strand the widget: the id stays tracked so
    // a later toggle retries, and no duplicate render is attempted meanwhile.
    expect(container.dataset.turnstileWidgetId).toBe('widget-1');
    expect(render).toHaveBeenCalledTimes(1);
  });

  it('re-renders after a later successful removal following a failure', () => {
    widgetDom('dark');
    let failOnce = true;
    const render = vi.fn().mockReturnValue('widget-1');
    const remove = vi.fn(() => {
      if (failOnce) {
        failOnce = false;
        throw new Error('transient remove failure');
      }
    });
    globalThis.turnstile = { render, remove };
    renderAllTurnstileWidgets();

    rerenderTurnstileWidgetsForTheme(); // removal fails, no re-render
    rerenderTurnstileWidgetsForTheme(); // removal succeeds, re-render
    expect(render).toHaveBeenCalledTimes(2);
  });

  it('never renders twice into the same container', () => {
    widgetDom('dark');
    const render = vi.fn().mockReturnValue('widget-1');
    globalThis.turnstile = { render };
    renderAllTurnstileWidgets();
    renderAllTurnstileWidgets();
    expect(render).toHaveBeenCalledTimes(1);
  });

  it('stores the widget id on the container for later removal', () => {
    widgetDom('dark');
    globalThis.turnstile = { render: vi.fn().mockReturnValue('widget-9') };
    renderAllTurnstileWidgets();
    expect(document.querySelector('.cf-turnstile').dataset.turnstileWidgetId).toBe('widget-9');
  });

  it('theme toggle re-render removes the stale widget and re-renders with the new theme', () => {
    widgetDom('dark');
    const render = vi.fn().mockReturnValue('widget-1');
    const remove = vi.fn();
    globalThis.turnstile = { render, remove };
    renderAllTurnstileWidgets();
    document.documentElement.dataset.theme = 'light';
    rerenderTurnstileWidgetsForTheme();
    expect(remove).toHaveBeenCalledWith('widget-1');
    expect(render).toHaveBeenCalledTimes(2);
    expect(render.mock.calls[1][1].theme).toBe('light');
  });

  it('re-render clears a stale token so the form cannot submit against a fresh challenge', () => {
    widgetDom('dark');
    document.getElementById('cf-turnstile-response').value = 'solved-token';
    globalThis.turnstile = { render: vi.fn().mockReturnValue('widget-1'), remove: vi.fn() };
    renderAllTurnstileWidgets();
    rerenderTurnstileWidgetsForTheme();
    expect(document.getElementById('cf-turnstile-response').value).toBe('');
  });

  it('re-render preserves the solved token when the replacement render fails', () => {
    widgetDom('dark');
    document.getElementById('cf-turnstile-response').value = 'solved-token';
    let failRender = false;
    const render = vi.fn(() => {
      if (failRender) throw new Error('transient render failure');
      return 'widget-1';
    });
    globalThis.turnstile = { render, remove: vi.fn() };
    renderAllTurnstileWidgets();
    failRender = true;
    rerenderTurnstileWidgetsForTheme();
    // The container now has no challenge to solve; clearing the token would
    // leave the form with neither a solvable widget nor a submittable token.
    // The already-issued token stays server-valid inside its expiry window.
    expect(document.getElementById('cf-turnstile-response').value).toBe('solved-token');
    expect(document.querySelector('.cf-turnstile').dataset.turnstileWidgetId).toBeUndefined();
  });

  it('a later successful toggle clears the token once the replacement lands', () => {
    widgetDom('dark');
    let failRender = false;
    const render = vi.fn(() => {
      if (failRender) throw new Error('transient render failure');
      return 'widget-1';
    });
    globalThis.turnstile = { render, remove: vi.fn() };
    renderAllTurnstileWidgets();
    expect(render).toHaveBeenCalledTimes(1);
    document.getElementById('cf-turnstile-response').value = 'solved-token';
    // First toggle: removal lands, replacement render fails, token survives
    // as the form's only path forward.
    failRender = true;
    rerenderTurnstileWidgetsForTheme();
    expect(document.getElementById('cf-turnstile-response').value).toBe('solved-token');
    expect(document.querySelector('.cf-turnstile').dataset.turnstileWidgetId).toBeUndefined();
    // Second toggle: nothing tracked, so the render retries directly — once
    // the replacement lands, the stale token must finally clear.
    failRender = false;
    rerenderTurnstileWidgetsForTheme();
    expect(render).toHaveBeenCalledTimes(3);
    expect(document.getElementById('cf-turnstile-response').value).toBe('');
  });

  it('does not inject the API script when no widget container exists', () => {
    loadTurnstileApiAndRender();
    expect(document.querySelector('script[data-turnstile-api]')).toBeNull();
  });

  it('does not inject the API script for an empty sitekey (dev/offline surface)', () => {
    document.body.innerHTML = '<div class="cf-turnstile" data-sitekey=""></div>';
    expect(hasRenderableTurnstileWidget()).toBe(false);
    loadTurnstileApiAndRender();
    expect(document.querySelector('script[data-turnstile-api]')).toBeNull();
  });

  it('injects the API script in explicit mode when a renderable widget exists', () => {
    widgetDom('dark');
    expect(hasRenderableTurnstileWidget()).toBe(true);
    loadTurnstileApiAndRender();
    const script = document.querySelector('script[data-turnstile-api]');
    expect(script).not.toBeNull();
    expect(script.src).toContain('render=explicit');
  });

  it('renders immediately without re-injecting when the API global already exists', () => {
    widgetDom('dark');
    globalThis.turnstile = { render: vi.fn().mockReturnValue('widget-1') };
    loadTurnstileApiAndRender();
    expect(document.querySelector('script[data-turnstile-api]')).toBeNull();
    expect(globalThis.turnstile.render).toHaveBeenCalledTimes(1);
  });
});
