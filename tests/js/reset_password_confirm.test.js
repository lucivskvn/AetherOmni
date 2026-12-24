/**
 * Round-13 pin: the password-update submit must be in-flight guarded —
 * disabling the submit button does not stop a second submit event (Enter key
 * in a still-editable input), and two concurrent PUTs race the same recovery
 * token: the loser can overwrite the winner's success state with an error.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';

const MODULE = '../../static/js/reset_password_confirm.js';

function buildDom() {
  document.body.innerHTML = `
    <div class="confirm-container"
         data-supabase-url="https://sb.example"
         data-supabase-key="anon-key"
         data-login-url="/login/"
         data-forgot-url="/forgot/"></div>
    <form id="confirm-reset-form">
      <input id="new_password" type="password" value="longenoughpassword" />
      <input id="confirm_password" type="password" value="longenoughpassword" />
      <button type="submit">Update</button>
    </form>
    <div id="confirm-error"></div>`;
}

function stubRecoveryHash() {
  const original = globalThis.location;
  delete globalThis.location;
  globalThis.location = {
    hash: '#access_token=rec-token&type=recovery',
    pathname: '/reset/confirm/',
    search: '',
    origin: 'http://localhost',
    href: 'http://localhost/reset/confirm/',
  };
  const replaceSpy = vi.spyOn(globalThis.history, 'replaceState').mockImplementation(() => {});
  return () => {
    replaceSpy.mockRestore();
    globalThis.location = original;
  };
}

describe('reset_password_confirm in-flight guard', () => {
  beforeEach(() => {
    vi.resetModules();
    document.body.innerHTML = '';
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('a second submit during an in-flight update does not issue a second PUT', async () => {
    buildDom();
    const restore = stubRecoveryHash();
    let resolveFirst;
    const fetchCalls = [];
    vi.stubGlobal('fetch', vi.fn().mockImplementation(() => new Promise((resolve) => {
      fetchCalls.push(1);
      if (fetchCalls.length === 1) resolveFirst = resolve;
    })));
    try {
      const mod = await import(MODULE);
      mod.bindConfirmResetForm();
      const form = document.getElementById('confirm-reset-form');
      // Two rapid submit events — the second must be swallowed by the latch.
      form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      // Flush microtasks so both handler invocations complete their sync legs.
      await new Promise((r) => setTimeout(r, 0));
      expect(fetchCalls.length).toBe(1);
      // Cleanup: resolve the pending request so no dangling promise leaks.
      if (resolveFirst) resolveFirst({ ok: true, json: async () => ({}) });
    } finally {
      restore();
    }
  });
});
