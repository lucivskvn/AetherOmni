document.addEventListener('DOMContentLoaded', () => {
    const pageConfig = document.querySelector('.login-container');
    const config = pageConfig ? pageConfig.dataset : {};
    const hash = globalThis.location.hash;
    if (hash) {
        const params = new URLSearchParams(hash.substring(1));
        const accessToken = params.get('access_token');
        const type = params.get('type');

        if (accessToken && type === 'recovery') {
            globalThis.history.replaceState(null, null, globalThis.location.pathname);
            globalThis.location.href = `${config.resetUrl}#${params.toString()}`;
        } else if (accessToken) {
            // Strip the live JWT from the address bar BEFORE the async
            // exchange: on failure paths (rate limit, IdP outage) the
            // token otherwise stays visible in the URL — leakable via
            // screenshot, copy-paste, or history inspection until expiry.
            // The token value is already held in the closure variable.
            globalThis.history.replaceState(null, null, globalThis.location.pathname);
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
                    globalThis.history.replaceState(null, null, globalThis.location.pathname);
                    globalThis.location.href = config.dashboardUrl;
                } else if (typeof globalThis.showClientSideAlert === 'function') {
                    globalThis.showClientSideAlert(data.error || 'OAuth authentication failed.', 'error');
                }
            }).catch(err => {
                console.error('OAuth session exchange failed:', err);
            });
        }
    }

    const btnGithub = document.getElementById('btn-github-login');
    if (btnGithub) {
        btnGithub.addEventListener('click', async () => {
            const supabaseUrl = document.body.dataset.supabaseUrl || '';
            const supabaseKey = document.body.dataset.supabaseKey || '';

            if (!supabaseUrl || !supabaseKey) {
                if (typeof globalThis.showClientSideAlert === 'function') {
                    globalThis.showClientSideAlert('Supabase integration is not configured for OAuth.', 'error');
                } else {
                    alert('Supabase integration is not configured for OAuth.');
                }
                return;
            }

            const client = globalThis.supabase ? globalThis.supabase.createClient(supabaseUrl, supabaseKey) : null;
            if (!client) {
                if (typeof globalThis.showClientSideAlert === 'function') {
                    globalThis.showClientSideAlert('Supabase SDK failed to load.', 'error');
                } else {
                    alert('Supabase SDK failed to load.');
                }
                return;
            }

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
});
