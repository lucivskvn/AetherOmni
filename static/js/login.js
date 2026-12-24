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
    // Strip the fragment only: the query is not ours to drop — legitimate
    // parameters such as next must survive the handoff even when the exchange
    // they rode in on fails and the user falls back to a form sign-in.
    globalThis.history.replaceState(null, null, globalThis.location.pathname + globalThis.location.search);
}

function stripOAuthQueryParamsFromAddressBar() {
    // Remove only the flow artifacts (code, flow id, state), preserving any
    // legitimate query parameters such as next.
    const params = new URLSearchParams(globalThis.location.search);
    let mutated = false;
    for (const key of ['code', 'sb_flow_id', 'state']) {
        if (params.has(key)) {
            params.delete(key);
            mutated = true;
        }
    }
    if (mutated) {
        const qs = params.toString();
        globalThis.history.replaceState(null, null, globalThis.location.pathname + (qs ? `?${qs}` : ''));
    }
}

function reportClientError(message) {
    if (typeof globalThis.showClientSideAlert === 'function') {
        globalThis.showClientSideAlert(message, 'error');
    } else {
        alert(message);
    }
}

function exchangeSupabaseToken(config, accessToken, refreshToken) {
    stripHashFromAddressBar();
    const csrfInput = document.querySelector('[name=csrfmiddlewaretoken]');
    const csrfToken = csrfInput ? csrfInput.value : '';
    // Stall-bound the exchange exactly like every other network call in the
    // client: a connection that stops emitting bytes without closing would
    // otherwise strand the user until the browser TCP timeout (minutes) with
    // the access_token already stripped from the URL and zero UI feedback —
    // the .catch can never fire on a stall (audit round 13).
    const controller = new AbortController();
    const watchdog = setTimeout(() => controller.abort(), 30000);
    fetch(config.exchangeUrl, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrfToken,
        },
        // The refresh token rides the same one-shot exchange: the server
        // stores it in the DB-backed session as the renewal credential
        // (Auth-1), after which the browser wipes its copy — browser storage
        // never carries a long-lived token at rest.
        body: JSON.stringify({ access_token: accessToken, refresh_token: refreshToken || '' }),
        signal: controller.signal
    }).then(async res => {
        const data = await res.json().catch(err => {
            // A watchdog abort during body parsing is the stall the timeout
            // message exists for — swallowing it into {} would misreport the
            // timeout as a generic authentication failure (CodeRabbit on #598).
            if (err?.name === 'AbortError') throw err;
            return {};
        });
        if (res.ok) {
            stripHashFromAddressBar();
            // Honor the password flow's `next` round-trip: a user bounced to
            // /login/?next=/document/<uuid>/ who signs in with OAuth expects
            // the same deep-link the password form would deliver. Local-path
            // validation only — anything else falls back to the dashboard.
            const params = new URLSearchParams(globalThis.location.search);
            const next = params.get('next') || '';
            // Same-origin by construction, not just by validation: the redirect
            // target is rebuilt from the parsed path components of a URL
            // resolved against this origin, so even a validation-logic gap can
            // never navigate off-site. Backslash shapes are rejected outright
            // because WHATWG parsing normalizes them as path separators.
            let safeNext = '';
            if (next.startsWith('/') && !next.startsWith('//') && !next.includes('\\')) {
                const parsed = new URL(next, globalThis.location.origin);
                // The raw checks run before normalization, so they cannot see
                // what WHATWG dot-segment resolution produces: /.//evil.example
                // parses with pathname //evil.example — protocol-relative when
                // assigned. Validate the normalized pathname, not just the raw
                // input (CodeRabbit major on #571).
                if (!parsed.pathname.startsWith('//')) {
                    safeNext = parsed.pathname + parsed.search + parsed.hash;
                }
            }
            // nosemgrep: javascript.browser.security.open-redirect.js-open-redirect -- safeNext is rebuilt exclusively from pathname+search+hash of a URL resolved against this origin: it always begins with '/', can never carry scheme/authority, and backslash shapes are rejected pre-parse — same-origin by construction.
            globalThis.location.href = safeNext || config.dashboardUrl;
        } else if (typeof globalThis.showClientSideAlert === 'function') {
            globalThis.showClientSideAlert(data.error || 'OAuth authentication failed.', 'error');
        }
    }).then(() => {
        clearTimeout(watchdog);
    }).catch(err => {
        clearTimeout(watchdog);
        // A transport failure here strands the user on the login page with the
        // hash already stripped — without a visible message there is no
        // recovery signal at all, only a silent console line. The abort path
        // surfaces as a timeout rather than a generic failure.
        console.error('OAuth session exchange failed:', err);
        if (err?.name === 'AbortError') {
            reportClientError('OAuth sign-in timed out. Check your connection and try again.');
        } else {
            reportClientError('OAuth sign-in could not reach the server. Check your connection and try again.');
        }
    });
}

async function handleOAuthCode(config) {
    // PKCE callback leg: signInWithOAuth with a pkce client returns ?code= in
    // the query string. The exchange posts auth_code + the verifier from this
    // browser's storage — a code planted in another browser is useless without
    // the verifier, which is what binds the flow against login CSRF.
    const params = new URLSearchParams(globalThis.location.search);
    const code = params.get('code');
    if (!code) return;
    stripOAuthQueryParamsFromAddressBar();
    const client = createSupabaseClient();
    if (!client) return;
    let session;
    try {
        const { data, error } = await client.auth.exchangeCodeForSession(code);
        if (error) throw error;
        session = data?.session;
    } catch (err) {
        // Covers a missing verifier (cross-browser return, expired or replayed
        // code) and IdP outages alike: the honest recovery is a fresh attempt.
        console.error('OAuth code exchange failed:', err);
        reportClientError('OAuth sign-in verification failed — please try signing in again.');
        return;
    }
    if (!session?.access_token) {
        reportClientError('OAuth sign-in verification failed — please try signing in again.');
        return;
    }
    // The Django session is the durable artifact; the SDK-local session is
    // dead weight once exchanged, so wipe it from browser storage.
    exchangeSupabaseToken(config, session.access_token, session.refresh_token);
    client.auth.signOut({ scope: 'local' }).catch(() => {});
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
        exchangeSupabaseToken(config, accessToken, params.get('refresh_token'));
    }
}

function createSupabaseClient() {
    const supabaseUrl = document.body.dataset.supabaseUrl || '';
    const supabaseKey = document.body.dataset.supabaseKey || '';

    if (!supabaseUrl || !supabaseKey) {
        reportClientError('Supabase integration is not configured for OAuth.');
        return null;
    }

    // PKCE is explicit: the vendored 2.112.3 bundle still defaults flowType
    // to implicit, and implicit OAuth callbacks are not bound to the browser
    // that initiated them — any captured #access_token redirect URL can be
    // planted in a victim's browser, exchanging the attacker's session into
    // the victim's Django login (login CSRF). The PKCE code verifier never
    // leaves the initiating browser's storage, closing that binding gap.
    // detectSessionInUrl stays off so consumption is driven deterministically
    // by handleOAuthCode rather than racing the SDK's implicit auto-detection.
    const client = globalThis.supabase
        ? globalThis.supabase.createClient(supabaseUrl, supabaseKey, {
            auth: { flowType: 'pkce', detectSessionInUrl: false },
        })
        : null;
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
    // handleOAuthCode catches its own exchange/transport failures into curated
    // alerts; the void marks the deliberately fire-and-forget page-load probe.
    void handleOAuthCode(config);
    handleOAuthHash(config);
    bindGithubLogin(config);
});

if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
        readLoginPageConfig,
        stripHashFromAddressBar,
        stripOAuthQueryParamsFromAddressBar,
        reportClientError,
        exchangeSupabaseToken,
        handleOAuthCode,
        handleOAuthHash,
        createSupabaseClient,
        bindGithubLogin,
    };
}
