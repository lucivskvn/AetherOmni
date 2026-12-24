/**
 * base.js — Turnstile CAPTCHA callbacks and theme toggle shared across all
 * pages. The onTurnstile* functions MUST remain classic-script top-level
 * declarations: the Cloudflare widget invokes them by name through the
 * data-callback attributes, which only resolves globals by name.
 *
 * The pre-paint theme bootstrap deliberately stays inline in base.html:
 * it must execute before first paint to prevent a theme flash, which is
 * incompatible with deferred static loading.
 */

// Global Turnstile callbacks used by forms to copy the token into hidden inputs
function onTurnstileSuccess(token) {
    try {
        const el = document.getElementById('cf-turnstile-response');
        if (el) {
            el.value = token;
            clearTurnstileValidationError(el);
        }
    } catch (e) { console.warn("Turnstile assignment failed", e); }
}
function clearTurnstileToken(fieldId) {
    const el = document.getElementById(fieldId);
    if (el) el.value = '';
}
function onTurnstileExpired() { clearTurnstileToken('cf-turnstile-response'); }
function onTurnstileError() { clearTurnstileToken('cf-turnstile-response'); }
function onTurnstileExpiredRegister() { clearTurnstileToken('cf-turnstile-response-register'); }
function onTurnstileErrorRegister() { clearTurnstileToken('cf-turnstile-response-register'); }
function onTurnstileExpiredForgot() { clearTurnstileToken('cf-turnstile-response-forgot'); }
function onTurnstileErrorForgot() { clearTurnstileToken('cf-turnstile-response-forgot'); }
function onTurnstileSuccessRegister(token) {
    try {
        const el = document.getElementById('cf-turnstile-response-register');
        if (el) {
            el.value = token;
            clearTurnstileValidationError(el);
        }
    } catch (e) { console.warn("Turnstile assignment failed", e); }
}
function onTurnstileSuccessForgot(token) {
    try {
        const el = document.getElementById('cf-turnstile-response-forgot');
        if (el) {
            el.value = token;
            clearTurnstileValidationError(el);
        }
    } catch (e) { console.warn("Turnstile assignment failed", e); }
}
function showTurnstileValidationError(form, widget) {
    let error = form.querySelector('[data-turnstile-error]');
    if (!error) {
        error = document.createElement('div');
        error.className = 'form-errors';
        error.dataset.turnstileError = 'true';
        error.setAttribute('role', 'alert');
        error.setAttribute('aria-live', 'assertive');
        widget.before(error);
    }
    error.textContent = 'CAPTCHA verification is required. Please complete the security check and try again.';
    widget.scrollIntoView({ behavior: globalThis.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth', block: 'center' });
}
function clearTurnstileValidationError(tokenField) {
    tokenField.closest('form')?.querySelector('[data-turnstile-error]')?.remove();
}

// The widget resolves callbacks by name against the global object — bind
// explicitly so the contract is deliberate rather than incidental to
// classic-script scoping. globalThis is universal in every engine this file
// can parse in, so no environment guard is needed or meaningful.
globalThis.onTurnstileSuccess = onTurnstileSuccess;
globalThis.onTurnstileExpired = onTurnstileExpired;
globalThis.onTurnstileError = onTurnstileError;
globalThis.onTurnstileSuccessRegister = onTurnstileSuccessRegister;
globalThis.onTurnstileExpiredRegister = onTurnstileExpiredRegister;
globalThis.onTurnstileErrorRegister = onTurnstileErrorRegister;
globalThis.onTurnstileSuccessForgot = onTurnstileSuccessForgot;
globalThis.onTurnstileExpiredForgot = onTurnstileExpiredForgot;
globalThis.onTurnstileErrorForgot = onTurnstileErrorForgot;

// ---- Explicit Turnstile rendering bound to the site theme ----
// The widget lives in a cross-origin iframe CSS cannot reach. Implicit
// rendering themes it by the OS preference (auto), never the site's manual
// toggle — so a light-mode session with a dark OS (or vice versa) renders a
// clashing widget. Explicit rendering binds the widget theme to the effective
// site theme at render time, and the theme toggle re-renders the widget so it
// can never lag the surrounding surface. The API script is injected only when
// a widget container exists on the page: every other page avoids the
// third-party script entirely.
function currentSiteTheme() {
    return document.documentElement.dataset.theme === 'light' ? 'light' : 'dark';
}

function resolveTurnstileCallback(container, attr) {
    const name = container.getAttribute(attr);
    return name && typeof globalThis[name] === 'function' ? globalThis[name] : undefined;
}

function renderTurnstileWidget(container) {
    if (!globalThis.turnstile || typeof globalThis.turnstile.render !== 'function') return;
    const sitekey = container.dataset.sitekey;
    if (!sitekey) return;
    // Idempotent per container: rendering twice into the same container
    // duplicates the widget (a toggle landing inside the api-load gap could
    // otherwise race the onload pass).
    if (container.dataset.turnstileWidgetId !== undefined) return;
    const options = {
        sitekey: sitekey,
        theme: currentSiteTheme(),
        'response-field': false,
    };
    const callback = resolveTurnstileCallback(container, 'data-callback');
    const expired = resolveTurnstileCallback(container, 'data-expired-callback');
    const errorCb = resolveTurnstileCallback(container, 'data-error-callback');
    if (callback) options.callback = callback;
    if (expired) options['expired-callback'] = expired;
    if (errorCb) options['error-callback'] = errorCb;
    try {
        const widgetId = globalThis.turnstile.render(container, options);
        if (widgetId !== undefined) {
            container.dataset.turnstileWidgetId = widgetId;
            return true;
        }
    } catch (err) {
        console.warn('Turnstile render failed:', err);
    }
    return false;
}

function renderAllTurnstileWidgets() {
    document.querySelectorAll('.cf-turnstile[data-sitekey]').forEach(renderTurnstileWidget);
}

function rerenderTurnstileWidgetsForTheme() {
    if (!globalThis.turnstile) return;
    document.querySelectorAll('.cf-turnstile[data-sitekey]').forEach((container) => {
        const existing = container.dataset.turnstileWidgetId;
        if (existing !== undefined) {
            try {
                globalThis.turnstile.remove(existing);
            } catch (err) {
                // Keep the tracked widget rather than rendering a duplicate:
                // the old instance survives a failed removal, so discarding
                // its id would both strand it forever and let the re-render
                // stack a second widget into the same container. A later
                // toggle retries the removal.
                console.warn('Turnstile remove failed:', err);
                return;
            }
            delete container.dataset.turnstileWidgetId;
        }
        const rendered = renderTurnstileWidget(container);
        if (rendered) {
            // The replacement starts unsolved; a stale token in the hidden
            // input must not submit against a visibly-fresh challenge. The
            // clear is gated on the render landing: when replacement fails
            // the container has no challenge to solve, so the user's
            // already-issued token must survive — it remains server-valid
            // inside its expiry window and is the form's only path forward.
            const form = container.closest('form');
            const tokenField = form ? form.querySelector('input[name="cf-turnstile-response"]') : null;
            if (tokenField) tokenField.value = '';
        }
    });
}

function hasRenderableTurnstileWidget() {
    return [...document.querySelectorAll('.cf-turnstile[data-sitekey]')].some(
        (el) => (el.dataset.sitekey || '').trim() !== ''
    );
}

function loadTurnstileApiAndRender() {
    if (!hasRenderableTurnstileWidget()) return;
    if (globalThis.turnstile && typeof globalThis.turnstile.render === 'function') {
        renderAllTurnstileWidgets();
        return;
    }
    if (document.querySelector('script[data-turnstile-api]')) return;
    const script = document.createElement('script');
    script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
    script.async = true;
    script.dataset.turnstileApi = 'true';
    script.onload = renderAllTurnstileWidgets;
    script.onerror = function () {
        console.warn('Turnstile API failed to load; CAPTCHA-protected forms cannot complete.');
        // The widget never renders, so the submit gate's "complete the security
        // check" copy points at a challenge that does not exist — a dead-end.
        // Surface the real failure class and its only recovery at the widget
        // site itself (network policy and ad-blockers are the usual cause).
        document.querySelectorAll('.cf-turnstile-widget').forEach(widget => {
            if (widget.querySelector('[data-turnstile-load-error]')) return;
            const error = document.createElement('div');
            error.className = 'form-errors';
            error.dataset.turnstileLoadError = 'true';
            error.setAttribute('role', 'alert');
            error.textContent = 'The security check failed to load. Check your network or content blocker, then refresh the page.';
            widget.appendChild(error);
        });
    };
    document.head.appendChild(script);
}

// Block incomplete challenges before the loading-spinner listener runs.
// The server repeats this validation, so client-side validation only improves feedback.
function initTurnstileFormWiring() {
    const formsToPatch = [
        { id: 'login-form', tokenField: 'cf-turnstile-response' },
        { id: 'register-form', tokenField: 'cf-turnstile-response-register' },
        { id: 'forgot-form', tokenField: 'cf-turnstile-response-forgot' }
    ];
    formsToPatch.forEach(cfg => {
        const form = document.getElementById(cfg.id) || document.querySelector(`form#${cfg.id}`) || document.querySelector(`form[name='${cfg.id}']`);
        if (!form) return;
        form.addEventListener('submit', function (e) {
            if (e.defaultPrevented) return;
            const tf = document.getElementById(cfg.tokenField);
            const widget = form.querySelector('.cf-turnstile-widget');
            if (!widget || tf?.value.trim()) return;

            e.preventDefault();
            showTurnstileValidationError(form, widget);
        }, true);
    });
}
    

function initThemeToggle() {
    const themeToggleBtn = document.getElementById('theme-toggle-btn');
    const sunIcon = document.getElementById('theme-sun-icon');
    const moonIcon = document.getElementById('theme-moon-icon');

    function updateThemeUI(theme) {
        const isDark = theme !== 'light';
        if (isDark) {
            if (sunIcon) sunIcon.style.display = 'inline-block';
            if (moonIcon) moonIcon.style.display = 'none';
            if (themeToggleBtn) {
                themeToggleBtn.setAttribute('aria-pressed', 'true');
                themeToggleBtn.setAttribute('aria-label', 'Switch to light theme');
            }
        } else {
            if (sunIcon) sunIcon.style.display = 'none';
            if (moonIcon) moonIcon.style.display = 'inline-block';
            if (themeToggleBtn) {
                themeToggleBtn.setAttribute('aria-pressed', 'false');
                themeToggleBtn.setAttribute('aria-label', 'Switch to dark theme');
            }
        }
    }

    // Detect current theme
    let currentTheme = document.documentElement.dataset.theme || 'dark';
    updateThemeUI(currentTheme);

    if (themeToggleBtn) {
        themeToggleBtn.addEventListener('click', function() {
            const newTheme = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
            document.documentElement.dataset.theme = newTheme;
            try {
                localStorage.setItem('theme', newTheme);
            } catch (err) {
                console.warn('Theme storage unavailable:', err);
            }
            updateThemeUI(newTheme);
            rerenderTurnstileWidgetsForTheme();
        });
    }
}

document.addEventListener('DOMContentLoaded', function() {
    initTurnstileFormWiring();
    initThemeToggle();
    loadTurnstileApiAndRender();
});


if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
        onTurnstileSuccess,
        onTurnstileExpired,
        onTurnstileError,
        onTurnstileSuccessRegister,
        onTurnstileExpiredRegister,
        onTurnstileErrorRegister,
        onTurnstileSuccessForgot,
        onTurnstileExpiredForgot,
        onTurnstileErrorForgot,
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
    };
}
