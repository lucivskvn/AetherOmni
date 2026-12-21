/**
 * register.js — GitHub OAuth sign-up button. The login redirect path arrives
 * as data-login-url on the button; the Supabase public config is read from
 * the body data attributes rendered by base.html.
 */

function reportRegisterError(message) {
    if (typeof globalThis.showClientSideAlert === 'function') {
        globalThis.showClientSideAlert(message, 'error');
    } else {
        alert(message);
    }
}

function createRegisterSupabaseClient() {
    const supabaseUrl = document.body.dataset.supabaseUrl || '';
    const supabaseKey = document.body.dataset.supabaseKey || '';

    if (!supabaseUrl || !supabaseKey) {
        reportRegisterError('Supabase integration is not configured for OAuth.');
        return null;
    }

    // PKCE explicit — see login.js: the vendored bundle defaults to implicit,
    // whose callback tokens are not bound to the initiating browser (login
    // CSRF). Registration and login share the same callback consumption on
    // the login page, so both initiations must use the same flow.
    const client = globalThis.supabase
        ? globalThis.supabase.createClient(supabaseUrl, supabaseKey, {
            auth: { flowType: 'pkce', detectSessionInUrl: false },
        })
        : null;
    if (!client) {
        reportRegisterError('Supabase SDK failed to load.');
    }
    return client;
}

function bindGithubRegister() {
    const btnGithub = document.getElementById('btn-github-register');
    if (!btnGithub) return;
    btnGithub.addEventListener('click', async () => {
        const client = createRegisterSupabaseClient();
        if (!client) return;

        const { error } = await client.auth.signInWithOAuth({
            provider: 'github',
            options: {
                redirectTo: globalThis.location.origin + (btnGithub.dataset.loginUrl || '/')
            }
        });

        if (error && typeof globalThis.showClientSideAlert === 'function') {
            globalThis.showClientSideAlert(error.message, 'error');
        }
    });
}

document.addEventListener('DOMContentLoaded', () => {
    bindGithubRegister();
});

if (typeof module !== 'undefined' && module.exports) {
    module.exports = { reportRegisterError, createRegisterSupabaseClient, bindGithubRegister };
}
