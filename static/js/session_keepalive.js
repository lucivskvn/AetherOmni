/**
 * Session keepalive heartbeat (audit round 14, Auth-1).
 *
 * Supabase-side revocation — ban, password reset, admin sign-out — revokes the
 * victim's GoTrue refresh tokens, so the identity stops being able to renew
 * within the provider's revocation propagation window. This module posts a
 * bare heartbeat to /api/auth/supabase-session-refresh/; the SERVER performs
 * the renewal through the refresh token it captured server-side at login
 * (redesign after CodeRabbit on #611: the SDK-local session is deliberately
 * wiped at login, so no browser-held token pipeline exists — and none needs
 * to). The subject middleware flushes sessions whose revalidation epoch
 * outlives the TTL, bounding revocation propagation to (token lifetime + TTL)
 * instead of the two-week Django session default.
 *
 * Self-governing: no-ops on anonymous pages (the body carries the server's
 * own authentication hint) and stops permanently on an authentication
 * rejection — the session is gone, so further posts are noise.
 */

var KEEPALIVE_INTERVAL_MS = 15 * 60 * 1000;
var KEEPALIVE_FETCH_TIMEOUT_MS = 15000;
var KEEPALIVE_REFRESH_URL = '/api/auth/supabase-session-refresh/';

function keepaliveCsrfToken() {
    // The csrftoken cookie is the canonical Django source — form-input tokens
    // exist only on pages that render a form, and the heartbeat must fire on
    // every authenticated page (CodeRabbit-adjacent latent gap in the first
    // cut: form-scoped lookup silently died on formless pages).
    var match = /(?:^|;\s*)csrftoken=([^;]*)/.exec(document.cookie);
    if (match) {
        return decodeURIComponent(match[1]);
    }
    var input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    return input ? input.value : '';
}

function postSessionRevalidation() {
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
        body: JSON.stringify({}),
    }).finally(function () {
        clearTimeout(timer);
    });
}

function startSessionKeepalive() {
    if (document.body.dataset.authenticated !== '1') {
        // Anonymous page: no session exists to revalidate, and the endpoint
        // would 403 every beat. The server-rendered hint is authoritative —
        // unlike any client-side inference it cannot drift from middleware
        // reality.
        return { isStopped: function () { return true; } };
    }
    var stopped = false;

    async function beat() {
        if (stopped) {
            return;
        }
        var response = null;
        try {
            response = await postSessionRevalidation();
        } catch {
            // Abort/network failure — transient; the server-side TTL is
            // generous enough that occasional missed beats are harmless.
            return;
        }
        if (response.status === 401 || response.status === 403) {
            // The server flushed or rejected this session — further beats
            // are noise, and the next navigation redirects to login. But
            // "the next navigation" may be minutes away on a long-lived
            // page, and every interaction in between silently dies — the
            // user must learn the session is dead NOW (round-17 F-AUT-6).
            stopped = true;
            // Both scripts are deferred and the keepalive loads first, so the
            // first beat's response can arrive before main.js has executed —
            // an unguarded lookup then skipped the notice entirely while
            // `stopped` latched, meaning the dead session was NEVER surfaced
            // (CodeRabbit review thread on PR #627). Deferral through
            // DOMContentLoaded covers the ordering race: deferred scripts all
            // execute before it fires. If the document is already complete and
            // the helpers are still missing, main.js genuinely is not on this
            // page and there is nothing more to do.
            var alertOnceReady = function () {
                if (typeof globalThis.notifySessionExpired === 'function') {
                    globalThis.notifySessionExpired();
                } else if (typeof globalThis.showClientSideAlert === 'function') {
                    globalThis.showClientSideAlert('Session expired — this page may be stale. Sign in again to continue.', 'error', { persistent: true });
                } else if (document.readyState === 'loading') {
                    document.addEventListener('DOMContentLoaded', alertOnceReady, { once: true });
                }
            };
            alertOnceReady();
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
        // Wake-from-sleep is the critical revocation window: the server-side
        // refresh token may have died while suspended — beating here restamps
        // before the user's next navigation where possible.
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

if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () {
            startSessionKeepalive();
        });
    } else {
        startSessionKeepalive();
    }
}

if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
        keepaliveCsrfToken,
        postSessionRevalidation,
        startSessionKeepalive,
        KEEPALIVE_REFRESH_URL,
    };
}
