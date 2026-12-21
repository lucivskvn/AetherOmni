/**
 * base.js — Turnstile CAPTCHA callbacks and theme toggle shared across all
 * pages. The onTurnstile* functions MUST remain classic-script top-level
 * declarations: the Cloudflare widget invokes them by name through the
 * data-callback attributes, which only resolves window globals.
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
            if (!widget || (tf && tf.value.trim())) return;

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
        });
    }
}

document.addEventListener('DOMContentLoaded', function() {
    initTurnstileFormWiring();
    initThemeToggle();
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
    };
}
