/**
 * Session keepalive heartbeat (audit round 14, Auth-1).
 *
 * Supabase-side revocation — ban, password reset, admin sign-out — revokes the
 * victim's GoTrue refresh tokens, so the identity stops being able to produce
 * valid access tokens within the token lifetime. This module revalidates the
 * live token through /api/auth/supabase-session-refresh/; the server restamps
 * the session's revalidation epoch and flushes sessions whose epoch outlives
 * the TTL. Without the heartbeat, revocation never propagated into Django
 * sessions at all — they rode for the two-week cookie default regardless.
 *
 * Self-governing: no-ops when Supabase is unconfigured (offline mode), when no
 * client session exists (anonymous pages), and stops permanently on an
 * authentication rejection (the session is gone — further posts are noise).
 */

var KEEPALIVE_INTERVAL_MS = 15 * 60 * 1000;
var KEEPALIVE_FETCH_TIMEOUT_MS = 15000;
var KEEPALIVE_REFRESH_URL = '/api/auth/supabase-session-refresh/';

function keepaliveCsrfToken() {
    var input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    return input ? input.value : '';
}

function createKeepaliveClient() {
    var supabaseUrl = document.body.dataset.supabaseUrl || '';
    var supabaseKey = document.body.dataset.supabaseKey || '';
    if (!supabaseUrl || !supabaseKey || !globalThis.supabase) {
        return null;
    }
    try {
        return globalThis.supabase.createClient(supabaseUrl, supabaseKey, {
            auth: { flowType: 'pkce', detectSessionInUrl: false },
        });
    } catch {
        return null;
    }
}

function postSessionRevalidation(accessToken) {
    // Stall-bounded like every other client fetch in the codebase: a
    // connection that stops emitting bytes must not hang the heartbeat
    // loop's bookkeeping forever (the interval re-fires regardless, but
    // unbounded promises accumulate).
    var controller = new AbortController();
    var timer = setTimeout(function () {
        controller.abort();
    }, KEEPALIVE_FETCH_TIMEOUT_MS);
    var headers = { 'Content-Type': 'application/json' };
    var token = keepaliveCsrfToken();
    if (token) {
        headers['X-CSRFToken'] = token;
    }
    return fetch(KEEPALIVE_REFRESH_URL, {
        method: 'POST',
        headers: headers,
        credentials: 'same-origin',
        signal: controller.signal,
        body: JSON.stringify({ access_token: accessToken }),
    }).finally(function () {
        clearTimeout(timer);
    });
}

function startSessionKeepalive(client) {
    var stopped = false;

    async function beat() {
        if (stopped) {
            return;
        }
        var session = null;
        try {
            var result = await client.auth.getSession();
            session = (result?.data?.session) || null;
        } catch {
            // Transient SDK/storage failure — skip this beat; the next
            // interval or visibility change retries.
            return;
        }
        var accessToken = (session?.access_token) || '';
        if (!accessToken) {
            // Anonymous page or signed-out client: nothing to revalidate.
            return;
        }
        var response = null;
        try {
            response = await postSessionRevalidation(accessToken);
        } catch {
            // Abort/network failure — transient; the server-side TTL is
            // generous enough that occasional missed beats are harmless.
            return;
        }
        if (response.status === 401 || response.status === 403) {
            // The server flushed or rejected this session — further beats
            // are noise, and the next navigation redirects to login.
            stopped = true;
        }
    }

    // The beats are deliberately fire-and-forget: every await inside beat is
    // already try/caught, and the void marks the intentional non-await exactly
    // like the page-load probe in login.js.
    void beat();
    var interval = setInterval(function () {
        if (stopped) {
            clearInterval(interval);
            return;
        }
        void beat();
    }, KEEPALIVE_INTERVAL_MS);
    document.addEventListener('visibilitychange', function () {
        // Wake-from-sleep is the critical revocation window: the token may
        // have expired while suspended, and the SDK refreshes it on demand —
        // beating here restamps before the user's next navigation.
        if (!stopped && document.visibilityState === 'visible') {
            void beat();
        }
    });
    return {
        isStopped: function () {
            return stopped;
        },
    };
}

function initSessionKeepalive() {
    var client = createKeepaliveClient();
    if (client) {
        startSessionKeepalive(client);
    }
}

document.addEventListener('DOMContentLoaded', initSessionKeepalive);

if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
        createKeepaliveClient,
        postSessionRevalidation,
        startSessionKeepalive,
        initSessionKeepalive,
    };
}
