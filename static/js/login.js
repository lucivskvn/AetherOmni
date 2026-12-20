/**
 * login.js — Supabase OAuth hash handling (recovery redirect + session
 * exchange) and the GitHub OAuth button on the login page. Page URLs arrive
 * as data attributes on .login-container; the Supabase public config is read
 * from the body data attributes rendered by base.html.
 */

function readLoginPageConfig(root) {
    const pageConfig = root.querySelector('.login-container');
    return pageConfig ? pageConfig.dataset : {};
}

function stripHashFromAddressBar() {
    globalThis.history.replaceState(null, null, globalThis.location.pathname);
}

function reportClientError(message) {
    if (typeof globalThis.showClientSideAlert === 'function') {
        globalThis.showClientSideAlert(message, 'error');
    } else {
        alert(message);
    }
}

function exchangeSupabaseToken(config, accessToken) {
    stripHashFromAddressBar();
    const csrfInput = document.querySelector('[name=csrfmiddlewaretoken]');
    const csrfToken = csrfInput ? csrfInput.value : '';
    fetch(config.exchangeUrl, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrfToken,
        },
        body: JSON.stringify({ access_token: accessToken })
    }).then(async res => {
        const data = await res.json().catch(() => ({}));
        if (res.ok) {
            stripHashFromAddressBar();
            globalThis.location.href = config.dashboardUrl;
        } else if (typeof globalThis.showClientSideAlert === 'function') {
            globalThis.showClientSideAlert(data.error || 'OAuth authentication failed.', 'error');
        }
    }).catch(err => {
        // A transport failure here strands the user on the login page with the
        // hash already stripped — without a visible message there is no
        // recovery signal at all, only a silent console line.
        console.error('OAuth session exchange failed:', err);
        reportClientError('OAuth sign-in could not reach the server. Check your connection and try again.');
    });
}

function handleOAuthHash(config) {
    const hash = globalThis.location.hash;
    if (!hash) return;
    const params = new URLSearchParams(hash.substring(1));
    const accessToken = params.get('access_token');
    const type = params.get('type');

    if (accessToken && type === 'recovery') {
        stripHashFromAddressBar();
        globalThis.location.href = `${config.resetUrl}#${params.toString()}`;
    } else if (accessToken) {
        // Strip the live JWT from the address bar BEFORE the async
        // exchange: on failure paths (rate limit, IdP outage) the
        // token otherwise stays visible in the URL — leakable via
        // screenshot, copy-paste, or history inspection until expiry.
        // The token value is already held in the closure variable.
        exchangeSupabaseToken(config, accessToken);
    }
}

function createSupabaseClient() {
    const supabaseUrl = document.body.dataset.supabaseUrl || '';
    const supabaseKey = document.body.dataset.supabaseKey || '';

    if (!supabaseUrl || !supabaseKey) {
        reportClientError('Supabase integration is not configured for OAuth.');
        return null;
    }

    const client = globalThis.supabase ? globalThis.supabase.createClient(supabaseUrl, supabaseKey) : null;
    if (!client) {
        reportClientError('Supabase SDK failed to load.');
    }
    return client;
}

function bindGithubLogin(config) {
    const btnGithub = document.getElementById('btn-github-login');
    if (!btnGithub) return;
    btnGithub.addEventListener('click', async () => {
        const client = createSupabaseClient();
        if (!client) return;

        const { error } = await client.auth.signInWithOAuth({
            provider: 'github',
            options: {
                redirectTo: globalThis.location.origin + config.loginUrl
            }
        });

        if (error && typeof globalThis.showClientSideAlert === 'function') {
            globalThis.showClientSideAlert(error.message, 'error');
        }
    });
}

document.addEventListener('DOMContentLoaded', () => {
    const config = readLoginPageConfig(document);
    handleOAuthHash(config);
    bindGithubLogin(config);
});

if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
        readLoginPageConfig,
        stripHashFromAddressBar,
        reportClientError,
        exchangeSupabaseToken,
        handleOAuthHash,
        createSupabaseClient,
        bindGithubLogin,
    };
}
