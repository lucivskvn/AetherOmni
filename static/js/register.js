document.addEventListener('DOMContentLoaded', () => {
    const btnGithub = document.getElementById('btn-github-register');
    if (btnGithub) {
        btnGithub.addEventListener('click', async () => {
            const supabaseUrl = document.body.dataset.supabaseUrl || '';
            const supabaseKey = document.body.dataset.supabaseKey || '';
            const loginUrl = btnGithub.dataset.loginUrl || '/';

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
                    redirectTo: globalThis.location.origin + loginUrl
                }
            });

            if (error && typeof globalThis.showClientSideAlert === 'function') {
                globalThis.showClientSideAlert(error.message, 'error');
            }
        });
    }
});
