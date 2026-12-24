/**
 * reset_password_confirm.js — recovery-token capture and password update.
 * The recovery credential lives only in this module's closure; the fragment
 * is stripped immediately so browser history cannot expose it. Page URLs
 * arrive as data attributes on .confirm-container.
 */

function captureRecoveryToken() {
    const hash = globalThis.location.hash;
    if (!hash) return null;
    const hashParams = new URLSearchParams(hash.substring(1));
    const recoveryToken = hashParams.get('access_token');
    const tokenType = hashParams.get('type');
    if (recoveryToken && tokenType === 'recovery') {
        globalThis.history.replaceState(null, null, globalThis.location.pathname);
        return recoveryToken;
    }
    return null;
}

function showMissingTokenError(errorDiv, form, forgotUrl) {
    errorDiv.replaceChildren();
    errorDiv.appendChild(document.createTextNode('Recovery session token is missing or expired. '));
    const link = document.createElement('a');
    link.setAttribute('href', forgotUrl);
    link.className = 'rpc-recovery-link';
    link.textContent = 'Request a new recovery link';
    errorDiv.appendChild(link);
    errorDiv.appendChild(document.createTextNode('.'));
    errorDiv.style.display = 'block';
    form.querySelectorAll('input, button').forEach(el => {
        el.disabled = true;
    });
}

function makeSubmitButtonRestorer(submitBtn) {
    return () => {
        if (!submitBtn) return;

        submitBtn.replaceChildren();
        const icon = document.createElement('i');
        icon.dataset.lucide = 'key-round';
        submitBtn.append(icon, document.createTextNode(' Update Password'));
        if (typeof lucide !== 'undefined') {
            lucide.createIcons();
        }
        submitBtn.removeAttribute('aria-disabled');
        if (submitBtn.dataset.originalDisabled !== undefined) {
            submitBtn.disabled = submitBtn.dataset.originalDisabled === 'true';
            delete submitBtn.dataset.originalDisabled;
        }
        submitBtn.style.pointerEvents = 'auto';
        submitBtn.style.opacity = '1';
    };
}

function showError(errorDiv, message) {
    errorDiv.textContent = message;
    errorDiv.style.display = 'block';
}

function updatePasswordWithToken(supabaseUrl, supabaseKey, token, newPassword) {
    const url = `${supabaseUrl.replace(/\/$/, '')}/auth/v1/user`;
    // Stall-bounded like every other network call in the client: a connection
    // that stops emitting bytes without closing would otherwise leave the
    // submit button wedged in its loading state until the browser TCP timeout
    // (minutes), on a security-critical form whose recovery token is already
    // stripped from the URL — a reload lands on the missing-token dead end.
    const controller = new AbortController();
    const watchdog = setTimeout(() => controller.abort(), 30000);
    return fetch(url, {
        method: 'PUT',
        headers: {
            'apikey': supabaseKey,
            'Authorization': `Bearer ${token}`,
            'Content-Type': 'application/json'
        },
        body: JSON.stringify({
            password: newPassword
        }),
        signal: controller.signal
    }).then(res => {
        if (!res.ok) {
            return res.json().then(err => {
                throw new Error(err.msg || err.error_description || 'Update failed');
            });
        }
        return res.json();
    }).catch(err => {
        if (err?.name === 'AbortError') {
            throw new Error('The password update timed out. Check your connection and try again.');
        }
        throw err;
    }).finally(() => clearTimeout(watchdog));
}

function bindConfirmResetForm() {
    const form = document.getElementById('confirm-reset-form');
    const errorDiv = document.getElementById('confirm-error');
    if (!form || !errorDiv) return;

    const container = document.querySelector('.confirm-container');
    const config = container ? container.dataset : {};

    const token = captureRecoveryToken();
    if (!token) {
        showMissingTokenError(errorDiv, form, config.forgotUrl || '');
        return;
    }

    const submitBtn = form.querySelector('button[type="submit"]');
    const restoreSubmitButton = makeSubmitButtonRestorer(submitBtn);

    // In-flight latch: disabling the submit button does not stop a second
    // submit event (Enter key in a still-editable input), and two concurrent
    // PUTs race the same recovery token — the loser can overwrite the winner's
    // success state with an error, or land a different password last (audit
    // round 13).
    let isSubmitting = false;

    form.addEventListener('submit', (e) => {
        e.preventDefault();
        if (isSubmitting) return;
        errorDiv.style.display = 'none';

        const newPassword = document.getElementById('new_password').value;
        const confirmPassword = document.getElementById('confirm_password').value;

        if (newPassword !== confirmPassword) {
            showError(errorDiv, "Passwords do not match.");
            restoreSubmitButton();
            return;
        }

        if (newPassword.length < 8) {
            showError(errorDiv, "Password must be at least 8 characters.");
            restoreSubmitButton();
            return;
        }

        // This form submits through fetch(), so it opts into the shared spinner after validation.
        if (typeof setFormSubmitLoadingState === 'function') {
            setFormSubmitLoadingState(form);
        }

        const supabaseUrl = config.supabaseUrl;
        const supabaseKey = config.supabaseKey;

        if (!supabaseUrl || !supabaseKey) {
            showError(errorDiv, "Supabase integration is not configured.");
            restoreSubmitButton();
            return;
        }

        isSubmitting = true;
        updatePasswordWithToken(supabaseUrl, supabaseKey, token, newPassword)
            .then(() => {
                // Redirect back to login with success indicator so the login
                // view can surface a success message.
                globalThis.location.href = `${config.loginUrl}?reset_success=1`;
            })
            .catch(err => {
                isSubmitting = false;
                showError(errorDiv, `Error: ${err.message}`);
                restoreSubmitButton();
            });
    });
}

document.addEventListener('DOMContentLoaded', () => {
    bindConfirmResetForm();
});

if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
        bindConfirmResetForm,
        captureRecoveryToken,
        showMissingTokenError,
        makeSubmitButtonRestorer,
        showError,
        updatePasswordWithToken,
        bindConfirmResetForm,
    };
}
