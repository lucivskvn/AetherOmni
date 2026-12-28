/**
 * main.js - Core workspace logic, alert dismissals, dialog validations,
 * Chart.js token visualizer, and non-disruptive live status polling.
 */

document.addEventListener('DOMContentLoaded', () => {
    // 1. Initialize Lucide icons
    if (typeof lucide !== 'undefined') {
        lucide.createIcons();
    }

    // 2. Alert & Toast Notification Management
    initializeAlerts();

    // 3. Settings Modal & Danger Zone Validation
    initializeSettingsModal();

    // 4. Ingest Drag-and-Drop Dropzone
    initializeDragAndDrop();

    // 5. Library Export/Select Checkbox Actions
    initializeExportActions();

    // 6. Semantic RAG Search Panel
    initializeRAGSearch();

    // 7. Chart.js Token Spend Initialization
    initializeTokensChart();

    // 8. Initialize Realtime WebSocket updates or Fallback Poller
    initializeSupabaseRealtime();

    // 9. Curation Pipeline Document Retries, Cancellations & Deletions
    initializeRetryActions();
    initializeCancelActions();
    initializeDeleteActions();

    // 9b. Dashboard page controls (upload triggers, library sort)
    initializeDashboardPageControls();

    // 10. Auto-convert UTC timestamps to user/browser local timezone
    initializeLocalTimezones();

    // 11. Password visibility toggles for enhanced accessibility and UX
    initializePasswordToggles();

    // 12. Global search keyboard shortcuts for advanced curation UX
    initializeSearchShortcuts();

    // 13. Dynamic instant client-side table filtering
    initializeLibraryFilter();

    // 14. Caps Lock active warning detector for password entries
    initializeCapsLockDetector();

    // 15. Real-time form submission loading spinners. The delete confirmation
    // must register FIRST: listeners run in registration order, and the
    // spinner engaging before the confirm dialog means a cancelled delete
    // leaves the button disabled with no restore path until reload.
    initializeDeleteDocumentConfirm();
    initializeFormSubmitSpinners();

    // 16. Real-time password matching feedback for credential forms
    initializePasswordMatchFeedback();

    // 17. Enables keyboard shortcuts and instant clearing for the Audit Logs search input
    initializeAuditSearch();

    // 18. Restore library filter/selection preserved across a status-transition
    // reload — deliberately LAST: the filter and checkbox listeners must be
    // bound before the restore dispatches events into them.
    _restoreLibraryStateAfterReload();
});

const MAX_UPLOAD_FILE_SIZE = 30 * 1024 * 1024;
// Cloud Run terminates requests over ~32MB before Django runs — an opaque
// platform 413 dead-end outside the app's error handling. Per-file caps alone
// cannot prevent it: 20 files x 30MB dwarfs the ceiling. The aggregate budget
// (kept in sync with MAX_UPLOAD_BATCH_BYTES in view_upload.py) is enforced
// client-side so the batch never leaves the browser oversized.
const MAX_UPLOAD_BATCH_BYTES = 30 * 1024 * 1024;
const MAX_UPLOAD_BATCH_COUNT = 20;
// Keep in sync with extractor/view_upload.py VIDEO_FILE_EXTENSIONS + document types.
const ALLOWED_UPLOAD_EXTENSIONS = new Set([
    '.pdf', '.png', '.jpg', '.jpeg', '.webp', '.gif', '.tiff', '.heic', '.heif',
    '.csv', '.txt', '.md', '.markdown', '.json', '.xlsx',
    '.mp4', '.mov', '.m4v', '.webm'
]);

// Per-file validation extracted from filterUploadFiles (scanner S3776):
// extension allowlist, the server-mirrored meaningful-stem rule, and the
// single-file size cap. Alerts internally and returns admission.
function validateUploadFile(file) {
    const hasExtension = file.name.includes('.') && !file.name.startsWith('.');
    const extension = hasExtension ? `.${file.name.split('.').pop().toLowerCase()}` : '';
    if (!extension || !ALLOWED_UPLOAD_EXTENSIONS.has(extension)) {
        showClientSideAlert(`Skipped "${file.name}": Unsupported format. Supported: PDF, Images (PNG, JPG, WEBP, GIF, TIFF, HEIC), Markdown, Text, CSV, JSON, Excel (XLSX), Video (MP4, MOV, M4V, WEBM).`);
        return false;
    }
    // Round-18 UPLOAD-F6: mirror the server-side meaningful-stem rule
    // (view_upload._validate_upload_file) so a punctuation-only name is
    // rejected before its bytes cross the wire, not after.
    // Exact mirror of the server rule: underscores/hyphens become spaces,
    // whitespace trims, and a stem that empties is rejected.
    const stem = file.name.slice(0, file.name.length - extension.length).replace(/[-_]/g, ' ').trim();
    if (!stem) {
        showClientSideAlert(`Skipped "${file.name}": Filename must include a meaningful title before its extension.`);
        return false;
    }
    if (file.size > MAX_UPLOAD_FILE_SIZE) {
        showClientSideAlert(`Skipped "${file.name}": Exceeds maximum size limit of 30MB.`);
        return false;
    }
    return true;
}

function filterUploadFiles(files) {
    const valid = [];
    for (const file of files) {
        if (!validateUploadFile(file)) {
            continue;
        }
        valid.push(file);
    }
    if (valid.length > MAX_UPLOAD_BATCH_COUNT) {
        const skipped = valid.length - MAX_UPLOAD_BATCH_COUNT;
        valid.length = MAX_UPLOAD_BATCH_COUNT;
        showClientSideAlert(`Skipped ${skipped} file${skipped === 1 ? '' : 's'}: maximum ${MAX_UPLOAD_BATCH_COUNT} files per batch.`);
    }
    // Round-18 UPLOAD-F7: the batch-byte budget must account only the files
    // that will actually submit — counting rows the count-cap later drops
    // produced spurious aggregate-limit rejections.
    let batchBytes = 0;
    const budgeted = [];
    for (const file of valid) {
        if (batchBytes + file.size > MAX_UPLOAD_BATCH_BYTES) {
            showClientSideAlert(`Skipped "${file.name}": Total upload size would exceed the 30MB batch limit. Upload in smaller batches.`);
            continue;
        }
        batchBytes += file.size;
        budgeted.push(file);
    }
    return budgeted;
}

/**
 * fetch() bounded by a fixed timeout that stays armed until the body has been
 * consumed: fetch() resolves on headers, so clearing the watchdog at response
 * adoption would leave a stalled mid-body connection wedging the invoking
 * control for the browser-level TCP timeout. The JSON body is consumed inside
 * the window for the same reason. Abort rejections propagate to the caller's
 * normal error path, matching the executeRagFetch contract.
 */
// Round-17 AUTHSESS: session-expiry adjudication primitives. Every mutation
// endpoint extends bare LoginRequiredMixin, so a dead session answers fetch
// POSTs with a 302 the browser follows into a 200 HTML login page —
// success-shaped (`resp.ok` true) with unparseable data. Two independent
// signals, strongest first: the redirect chain landing on the login path,
// and the null-data-2xx envelope violation on endpoints whose success is
// always JSON.
function isSessionExpiryResponse(resp, data) {
    if (!resp) return false;
    if (resp.redirected) {
        try {
            if (new URL(resp.url).pathname.startsWith('/login')) return true;
        } catch {
            // Malformed final URL — fall through to the envelope signal.
        }
    }
    return resp.ok && data === null;
}

const SESSION_EXPIRY_COPY = 'Your session expired — sign in again before retrying. Nothing was saved.';

function notifySessionExpired() {
    // Dedupe by a stable marker class: the dashboard poller and the session
    // heartbeat can both hit terminal-401 paths repeatedly before their
    // stop-latches engage, and each unguarded call appended another permanent
    // error card (CodeRabbit review thread on PR #627). While one card is
    // present the notice is already maximally visible — stacking more is pure
    // noise. If the user dismisses it, a subsequent expiry may re-notify.
    if (document.querySelector('.session-expired-alert')) return;
    const card = showClientSideAlert(
        'Session expired — this page may be stale. Sign in again to continue.',
        'error',
        { persistent: true }
    );
    if (card?.classList) card.classList.add('session-expired-alert');
}

async function fetchJsonWithTimeout(url, options = {}, timeoutMs = 30000) {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), timeoutMs);
    let response;
    let data = null;
    try {
        response = await fetch(url, { ...options, signal: controller.signal });
        try {
            data = await response.json();
        } catch (parseErr) {
            // The watchdog aborting mid-body must propagate as the timeout it
            // is — swallowing it here would hand callers a success-shaped
            // HTTP 200 with null data, misreporting a stall as empty results.
            // The same applies to mid-body network failures (a non-SyntaxError
            // rejection): only a genuine non-JSON body may take the null-data
            // fallback for the caller's error path.
            if (controller.signal.aborted || !(parseErr instanceof SyntaxError)) throw parseErr;
        }
    } catch (err) {
        // The controller is internal, so any abort is the watchdog: translate
        // to curated copy because callers surface err.message verbatim, and
        // raw DOMException text is meaningless to end users.
        if (controller.signal.aborted) {
            throw new Error('Request timed out — the server stopped responding. Please retry.');
        }
        throw err;
    } finally {
        clearTimeout(timeoutId);
    }
    return { response, data };
}

async function executeRagFetch(url) {
    // Bound the JSON fallback path: a stalled connection must not hang the
    // search UI indefinitely (AUD-274). The SSE path carries its own
    // idle-reset timeout in executeRagStream.
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 30000);
    let response;
    let data = null;
    try {
        response = await fetch(url, {
            signal: controller.signal,
            // The JSON endpoint requires the same scripted-request marker as
            // the SSE endpoint: the spend gate rejects bare navigations.
            headers: { 'X-Requested-With': 'fetch' },
        });
        // Keep the timeout armed until the body finishes: fetch() resolves on
        // headers, so a stalled body would otherwise hang the fallback search.
        try {
            data = await response.json();
        } catch (parseErr) {
            // A watchdog abort mid-body is the stall this timeout exists for —
            // propagate it so the caller renders the timeout copy rather than
            // the generic search error. Mid-body network failures (non-
            // SyntaxError rejections) propagate the same way: only genuine
            // non-JSON error responses fall through to the common error path.
            if (controller.signal.aborted || !(parseErr instanceof SyntaxError)) throw parseErr;
        }
    } finally {
        clearTimeout(timeoutId);
    }
    if (!response.ok || !data || data.error) {
        throw new Error(data?.error || data?.message || 'An error occurred during vector search.');
    }
    return data;
}

function translateRagTransportError(err) {
    // Raw DOMException/TypeError text ("The operation was aborted.", "Failed
    // to fetch") is meaningless to end users — map transport-class failures
    // to curated copy and leave server-authored messages untouched.
    if (err?.name === 'AbortError') return new Error('Search timed out — please retry.');
    // fetch() network-class rejections are TypeError in every browser, but
    // the message text is vendor-specific: Chromium 'Failed to fetch', Safari
    // 'Load failed', Firefox 'NetworkError when attempting…'. Match the type,
    // not the text — server-authored failures arrive as Error, never TypeError.
    if (err instanceof TypeError) {
        return new Error('Network unavailable — check your connection and retry.');
    }
    return err;
}

class RagStreamUnavailableError extends Error {}

function ragStreamSupported() {
    // Capability probe that must run BEFORE the request: discovering missing
    // stream support from the response object means the server already
    // consumed a generation rate-limit slot and started the provider stream.
    if (typeof globalThis.TextDecoder !== 'function' || typeof ReadableStream !== 'function') {
        return false;
    }
    // TextDecoder/ReadableStream existing is not sufficient: browsers in the
    // fetch-without-streaming gap (older Safari, some hardened Firefox
    // configs) expose both globals while Response bodies stay null. Probe the
    // actual feature through a synthetic Response so the JSON fallback is
    // chosen pre-flight instead of after spend has started. When the Response
    // constructor itself is missing we cannot probe — the post-headers check
    // (which aborts the in-flight request) remains the backstop.
    if (typeof Response !== 'function') {
        return true;
    }
    try {
        const probe = new Response('x');
        return Boolean(probe.body) && typeof probe.body.getReader === 'function';
    } catch {
        return false;
    }
}

async function executeRagStream(url, onEvent) {
    if (!ragStreamSupported()) {
        throw new RagStreamUnavailableError('Streaming is unavailable in this browser.');
    }
    // Bound the header-wait and error-body phases: the idle-reset timeout in
    // readWithIdleTimeout can only start once a reader exists, so a connection
    // that never delivers headers would otherwise pend forever — and because
    // runSemanticRAG latches its busy state in a finally that never runs, the
    // search UI would stay wedged for the life of the page.
    const controller = new AbortController();
    const headerTimeoutId = setTimeout(() => controller.abort(), 30000);
    let response;
    try {
        response = await fetch(url, {
            signal: controller.signal,
            headers: { Accept: 'text/event-stream', 'X-Requested-With': 'fetch' },
        });
        if (!response.ok) {
            let data = null;
            try {
                data = await response.json();
            } catch {
                // The normal JSON error path below supplies a safe generic message.
            }
            throw new Error(data?.error || data?.message || 'An error occurred during vector search.');
        }
    } finally {
        clearTimeout(headerTimeoutId);
    }
    if (!response.body || typeof response.body.getReader !== 'function' || typeof globalThis.TextDecoder !== 'function') {
        // The request is already in flight — spend has started server-side.
        // Aborting tears down the body transfer so the provider stream stops
        // at the next emission instead of running to completion into a dead
        // socket while the JSON fallback spends a second generation.
        controller.abort();
        throw new RagStreamUnavailableError('Streaming is unavailable in this browser.');
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    const processEvent = rawEvent => {
        const dataLine = rawEvent.split('\n').find(line => line.startsWith('data:'));
        if (!dataLine) return;
        const rawData = dataLine.slice(5).trim();
        if (!rawData || rawData === '[DONE]') return;
        let event;
        try {
            event = JSON.parse(rawData);
        } catch (parseErr) {
            // A single malformed event must not abort the whole stream.
            console.warn('[RAG Stream] Skipping malformed SSE event:', parseErr);
            return;
        }
        onEvent(event);
    };

    // Idle-stall bound: a server or proxy that stops emitting bytes while
    // holding the connection open would otherwise leave reader.read() pending
    // forever and hang the search UI. Unlike the fixed JSON timeout this is an
    // IDLE window — every received chunk resets it — so slow-but-alive streams
    // are never cut off. 60s far exceeds normal token inter-arrival times.
    const SSE_IDLE_TIMEOUT_MS = 60000;
    const readWithIdleTimeout = () => {
        let idleTimer;
        return Promise.race([
            reader.read(),
            new Promise((_, reject) => {
                idleTimer = setTimeout(
                    () => reject(new Error('The response stream stalled. Please try again.')),
                    SSE_IDLE_TIMEOUT_MS
                );
            }),
        ]).finally(() => clearTimeout(idleTimer));
    };

    try {
        while (true) {
            const { done, value } = await readWithIdleTimeout();
            buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
            buffer = buffer.replaceAll('\r\n', '\n');
            const events = buffer.split('\n\n');
            buffer = events.pop();
            events.forEach(processEvent);
            if (done) break;
        }
        if (buffer.trim()) processEvent(buffer);
    } finally {
        await reader.cancel().catch(() => {});
    }
}

/**
 * Enables keyboard shortcuts and instant clearing for the Audit Logs search input.
 */
function initializeAuditSearch() {
    const input = document.getElementById('search-input');
    if (!input) return;

    const clearBtn = document.createElement('button');
    clearBtn.type = 'button';
    clearBtn.className = 'search-clear-btn';
    clearBtn.setAttribute('aria-label', 'Clear search input');
    clearBtn.title = 'Clear search';
    clearBtn.innerHTML = `<svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>`;


    const hint = document.getElementById('audit-search-hint');
    input.closest('.search-input-container')?.appendChild(clearBtn);

    const update = () => {
        const hasText = input.value.trim().length > 0;
        clearBtn.style.display = hasText ? 'inline-flex' : 'none';
        if (hint) {
            hint.style.opacity = hasText || document.activeElement === input ? '0' : '1';
            hint.style.visibility = hasText || document.activeElement === input ? 'hidden' : 'visible';
        }
    };

    input.addEventListener('input', update);
    input.addEventListener('focus', update);
    input.addEventListener('blur', () => setTimeout(update, 100));
    clearBtn.addEventListener('click', () => { input.value = ''; update(); input.focus(); });

    document.addEventListener('keydown', (e) => {
        if (/^(input|textarea|select)$/i.test(document.activeElement?.tagName) || document.activeElement?.isContentEditable) return;
        if (e.key === '/' || ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k')) {
            e.preventDefault();
            input.focus();
            input.select();
        }
    });
    input.addEventListener('keydown', (e) => { if (e.key === 'Escape') input.blur(); });
    update();
}

const PASSWORD_MATCH_SVGS = {
    match: `<svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" class="svg-inline"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>`,
    mismatch: `<svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" class="svg-inline"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>`
};

function createPasswordFeedbackElement(confirmInput) {
    const feedback = document.createElement('div');
    feedback.className = 'password-match-status';
    feedback.style.display = 'none';
    feedback.style.alignItems = 'center';
    feedback.style.gap = '6px';
    feedback.style.fontSize = '13px';
    feedback.style.fontWeight = '500';
    feedback.style.marginTop = '8px';
    feedback.style.padding = '6px 12px';
    feedback.style.borderRadius = '8px';
    feedback.style.width = '100%';
    feedback.style.boxSizing = 'border-box';
    feedback.style.transition = 'all 0.2s ease-in-out';
    feedback.setAttribute('role', 'status');
    feedback.setAttribute('aria-live', 'polite');

    const wrapper = confirmInput.closest('.password-toggle-wrapper');
    if (wrapper) {
        wrapper.parentNode.insertBefore(feedback, wrapper.nextSibling);
    } else {
        confirmInput.parentNode.insertBefore(feedback, confirmInput.nextSibling);
    }
    return feedback;
}

function updatePasswordMatchStatus(feedback, pVal, cVal) {
    if (pVal === '' || cVal === '') {
        feedback.style.display = 'none';
        feedback.innerHTML = '';
        return;
    }
    feedback.style.display = 'inline-flex';
    const isMatch = pVal === cVal;
    feedback.style.color = isMatch ? '#10b981' : '#ef4444';
    feedback.style.background = isMatch ? 'rgba(16, 185, 129, 0.08)' : 'rgba(239, 68, 68, 0.08)';
    feedback.style.border = isMatch ? '1px solid rgba(16, 185, 129, 0.25)' : '1px solid rgba(239, 68, 68, 0.25)';
    feedback.innerHTML = `
        ${isMatch ? PASSWORD_MATCH_SVGS.match : PASSWORD_MATCH_SVGS.mismatch}
        <span class="va-middle">${isMatch ? 'Passwords match' : 'Passwords do not match'}</span>
    `;
}

function bindPasswordMatchEvents(pair) {
    const passwordInput = document.getElementById(pair.passwordId);
    const confirmInput = document.getElementById(pair.confirmId);
    if (!passwordInput || !confirmInput) return;

    const feedback = createPasswordFeedbackElement(confirmInput);
    const checkMatch = () => updatePasswordMatchStatus(feedback, passwordInput.value, confirmInput.value);
    passwordInput.addEventListener('input', checkMatch);
    confirmInput.addEventListener('input', checkMatch);
}

/**
 * Real-time password matching feedback helper for register, password change,
 * and password reset confirmation forms.
 */
function initializePasswordMatchFeedback() {
    const pairs = [
        { passwordId: 'id_password', confirmId: 'id_confirm_password' }, // NOSONAR javascript:S2068 -- DOM element ID selectors, not hardcoded credentials
        { passwordId: 'id_new_password1', confirmId: 'id_new_password2' }, // NOSONAR javascript:S2068 -- DOM element ID selectors, not hardcoded credentials
        { passwordId: 'new_password', confirmId: 'confirm_password' } // NOSONAR javascript:S2068 -- DOM element ID selectors, not hardcoded credentials
    ];
    pairs.forEach(bindPasswordMatchEvents);
}

/**
 * Handle alert-card manual and automatic dismissals with hover pause.
 */
/**
 * Wires auto-dismissal for one alert card under the shared alert contract:
 * error cards never auto-dismiss (they carry failure detail the user must not
 * lose mid-reading — WCAG 2.2.1); other cards dismiss after a delay that
 * pauses while the card holds hover OR keyboard focus, so keyboard and screen
 * -reader users get the same reading time as mouse users.
 */
function wireAlertDismissal(card, { persistent = false } = {}) {
    const AUTO_DISMISS_DELAY = 5000;
    const isError = card.classList.contains('alert-error');
    let dismissTimeout = null;
    const arm = () => {
        // Persistent cards carry information the user must act on even when
        // they return to the tab long after it surfaced — auto-dismissing
        // them would silently retract exactly the transparency they exist
        // to provide (CodeRabbit on #595).
        if (isError || persistent || card.classList.contains('persistent')) return;
        dismissTimeout = setTimeout(() => {
            dismissCard(card);
        }, AUTO_DISMISS_DELAY);
    };
    const disarm = () => {
        if (dismissTimeout) {
            clearTimeout(dismissTimeout);
            dismissTimeout = null;
        }
    };
    arm();

    card.addEventListener('mouseenter', disarm);
    card.addEventListener('mouseleave', () => {
        // Re-arm only when focus is also outside the card: a keyboard user
        // who tabbed onto the dismiss button and then moves the pointer away
        // is still reading — the timer must not resume under their focus
        // (CodeRabbit on #598).
        if (!card.contains(document.activeElement)) arm();
    });
    card.addEventListener('focusin', disarm);
    card.addEventListener('focusout', event => {
        // Only re-arm when focus leaves the card entirely, not when it moves
        // between the message text and the dismiss button.
        if (!card.contains(event.relatedTarget)) arm();
    });
}

function initializeAlerts() {
    document.querySelectorAll('.alert-card').forEach(card => wireAlertDismissal(card));

    // Delegated click for manual dismissal
    document.addEventListener('click', (event) => {
        const btn = event.target.closest('[data-dismiss]');
        if (!btn) return;
        const targetId = btn.dataset.dismiss;
        const card = document.getElementById(targetId);
        if (card) {
            dismissCard(card);
        }
    });
}

/**
 * Enables advanced keyboard shortcut focus control for Semantic Spotlight Search query.
 * Shortcuts: '/' or 'Ctrl+K' / 'Cmd+K' (or 'Meta+K') triggers focus.
 * 'Escape' key within the input blurs it.
 */
function initializeSearchShortcuts() {
    const ragQuery = document.getElementById('rag-query');
    if (!ragQuery) return;

    // Create clear button dynamically to avoid markup modification
    const clearBtn = document.createElement('button');
    clearBtn.type = 'button';

    clearBtn.className = 'search-clear-btn';
    clearBtn.setAttribute('aria-label', 'Clear search query');
    clearBtn.title = 'Clear search';
    clearBtn.innerHTML = `<svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>`;


    const container = ragQuery.closest('.search-input-container');
    const shortcutHint = document.getElementById('search-hint');
    if (container) {
        container.appendChild(clearBtn);
    }

    clearBtn.addEventListener('mouseenter', () => {
        clearBtn.style.color = 'var(--text-main)';
    });
    clearBtn.addEventListener('mouseleave', () => {
        clearBtn.style.color = 'var(--text-muted)';
    });

    function updateUIState() {
        const hasText = ragQuery.value.trim().length > 0;
        if (hasText) {
            clearBtn.style.display = 'inline-flex';
            if (shortcutHint) {
                shortcutHint.style.opacity = '0';
                shortcutHint.style.visibility = 'hidden';
            }
        } else {
            clearBtn.style.display = 'none';
            if (shortcutHint && document.activeElement !== ragQuery) {
                shortcutHint.style.opacity = '1';
                shortcutHint.style.visibility = 'visible';
            }
        }
    }

    ragQuery.addEventListener('input', updateUIState);
    ragQuery.addEventListener('focus', () => {
        if (shortcutHint) {
            shortcutHint.style.opacity = '0';
            shortcutHint.style.visibility = 'hidden';
        }
    });
    ragQuery.addEventListener('blur', () => {
        setTimeout(() => {
            if (document.activeElement !== ragQuery) {
                updateUIState();
            }
        }, 100);
    });

    clearBtn.addEventListener('click', () => {
        ragQuery.value = '';
        updateUIState();
        ragQuery.focus();
    });

    document.addEventListener('keydown', (e) => {
        // Prevent stealing focus when user is typing in another input element
        const activeTag = document.activeElement ? document.activeElement.tagName.toLowerCase() : '';
        if (activeTag === 'input' || activeTag === 'textarea' || activeTag === 'select' || document.activeElement.isContentEditable) {
            return;
        }

        // Trigger on '/' or Ctrl+K / Cmd+K
        if (e.key === '/' || ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k')) {
            e.preventDefault();
            ragQuery.focus();
            ragQuery.select();
        }
    });

    // Blur search input when 'Escape' is pressed
    ragQuery.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            ragQuery.blur();
        }
    });
}


/**
 * Dynamically attach accessibility-first password visibility toggles to password fields.
 */
function initializePasswordToggles() {
    const SVGS = {
        show: `<svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>`,
        hide: `<svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9.88 9.88a3 3 0 1 0 4.24 4.24"/><path d="M10.73 5.08A10.43 10.43 0 0 1 12 5c7 0 10 7 10 7a13.16 13.16 0 0 1-1.67 2.68"/><path d="M6.61 6.61A13.52 13.52 0 0 0 2 12s3 7 10 7a9.74 9.74 0 0 0 5.39-1.61"/><line x1="2" y1="2" x2="22" y2="22"/></svg>`
    };
    document.querySelectorAll('input[type="password"]').forEach((input, index) => {
        if (input.dataset.hasToggle) return;
        input.dataset.hasToggle = "true";
        const inputId = input.id || `pwd-in-${index}`;
        input.id = inputId;

        const wrapper = document.createElement('div');
        wrapper.className = 'password-toggle-wrapper';
        wrapper.style.display = globalThis.getComputedStyle(input).display === 'block' ? 'block' : 'inline-block';
        input.parentNode.insertBefore(wrapper, input).appendChild(input);

        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'password-toggle-btn';
        btn.setAttribute('aria-label', 'Show password');
        btn.setAttribute('aria-controls', inputId);
        btn.setAttribute('aria-expanded', 'false');
        btn.title = 'Show password';
        btn.innerHTML = SVGS.show;
        wrapper.appendChild(btn);

        btn.addEventListener('click', () => {
            const isPwd = input.type === 'password';
            input.type = isPwd ? 'text' : 'password';
            btn.setAttribute('aria-expanded', String(isPwd));
            const label = isPwd ? 'Hide password' : 'Show password';
            btn.setAttribute('aria-label', label);
            btn.title = label;
            btn.innerHTML = isPwd ? SVGS.hide : SVGS.show;
        });
    });
}

/**
 * Detects Caps Lock status on password fields and displays a sleek warning badge.
 */
function initializeCapsLockDetector() {
    document.querySelectorAll('input[type="password"]').forEach(input => {
        const warning = document.createElement('div');
        warning.className = 'caps-lock-warning';
        warning.style.display = 'none';
        warning.setAttribute('role', 'status');
        warning.setAttribute('aria-live', 'polite');
        warning.innerHTML = `
            <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" class="svg-inline mr-4"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>
            <span class="va-middle">Caps Lock is active</span>
        `;

        // If the password input has been wrapped, insert the warning after the wrapper.
        // Otherwise, insert it after the input itself.
        const wrapper = input.closest('.password-toggle-wrapper');
        if (wrapper) {
            wrapper.parentNode.insertBefore(warning, wrapper.nextSibling);
        } else {
            input.parentNode.insertBefore(warning, input.nextSibling);
        }

        const checkCapsLock = (e) => {
            if (e.getModifierState?.('CapsLock')) {
                warning.style.display = 'inline-flex';
            } else {
                warning.style.display = 'none';
            }
        };

        input.addEventListener('keydown', checkCapsLock);
        input.addEventListener('keyup', checkCapsLock);
        input.addEventListener('focus', checkCapsLock);
        input.addEventListener('blur', () => {
            warning.style.display = 'none';
        });
    });
}

/**
 * Attaches real-time, context-specific loading spinners to standard form submission buttons
 * across authentication and security credentials views.
 */
function _submitLoadingCopy(btn, form) {
    if (btn.classList.contains('btn-login-submit')) return 'Unlocking Dashboard...';
    if (btn.classList.contains('btn-register-submit')) return 'Creating Account...';
    if (btn.classList.contains('btn-forgot-submit')) return 'Sending Recovery Link...';
    if (btn.classList.contains('btn-password-submit')) return 'Updating Credentials...';
    if (btn.classList.contains('btn-save-curation')) return 'Saving Curation...';
    if (btn.classList.contains('btn-confirm-submit')) return 'Updating Password...';
    if (form.id === 'delete-document-form') return 'Deleting Document...';
    if (form.id === 'settings-form') return 'Saving Configurations...';
    if (form.id === 'purge-all-form' || form.dataset.action === 'purge') return 'Wiping Database...';
    if (form.id === 'export-form') return 'Preparing Export...';
    if (form.id === 'deploy-scaling-form') return 'Provisioning Cluster Revision...';
    return 'Processing...';
}

function setFormSubmitLoadingState(form) {
    // Submit buttons can live outside the form element when associated via the
    // HTML `form=` attribute (the export bar does this) — resolve both shapes.
    const btn = form.querySelector('button[type="submit"]')
        || (form.id ? document.querySelector(`button[type="submit"][form="${form.id}"]`) : null);
    if (!btn) return;

    const text = _submitLoadingCopy(btn, form);

    btn.dataset.originalHtml = btn.innerHTML;
    btn.dataset.originalDisabled = btn.disabled ? 'true' : 'false';
    const spinnerSvg = `<svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" class="spinner mr-8"><line x1="12" y1="2" x2="12" y2="6"/><line x1="12" y1="18" x2="12" y2="22"/><line x1="4.93" y1="4.93" x2="7.76" y2="7.76"/><line x1="16.24" y1="16.24" x2="19.07" y2="19.07"/><line x1="2" y1="12" x2="6" y2="12"/><line x1="18" y1="12" x2="22" y2="12"/><line x1="4.93" y1="19.07" x2="7.76" y2="16.24"/><line x1="16.24" y1="7.76" x2="19.07" y2="4.93"/></svg>`;

    btn.innerHTML = `${spinnerSvg} ${text}`;
    btn.setAttribute('aria-disabled', 'true');
    btn.disabled = true;
    btn.style.pointerEvents = 'none';
    btn.style.opacity = '0.85';
}

/**
 * Gates the document-detail delete form behind a confirmation dialog. Every
 * other deletion path (dashboard rows, bulk delete, memory purge) already
 * confirms; the detail page was the asymmetric exception, and the button sits
 * pixels from "Restart Curation", so a single misclick permanently destroyed
 * the document with no undo.
 */
function initializeDeleteDocumentConfirm() {
    const form = document.getElementById('delete-document-form');
    if (!form) return;
    form.addEventListener('submit', event => {
        if (event.defaultPrevented) return;
        const btn = form.querySelector('button[type="submit"]');
        const title = (btn?.getAttribute('aria-label') || '').replace(/^Delete Document\s*/, '').trim();
        const target = title ? `"${title}"` : 'this document';
        if (!globalThis.confirm(`Are you sure you want to permanently delete ${target}? This cannot be undone.`)) {
            event.preventDefault();
        }
    });
}

/**
 * Attaches real-time, context-specific loading spinners to standard form submission buttons
 * across authentication and security credentials views with bfcache restoration support.
 */
function restoreSubmitButton(form) {
    const btn = form.querySelector('button[type="submit"]')
        || (form.id ? document.querySelector(`button[type="submit"][form="${form.id}"]`) : null);
    if (btn?.dataset?.originalHtml) {
        btn.innerHTML = btn.dataset.originalHtml;
        btn.removeAttribute('aria-disabled');
        btn.disabled = btn.dataset.originalDisabled === 'true';
        btn.style.pointerEvents = '';
        btn.style.opacity = '';
    }
}

function activateExportLoadingState(form) {
    // Shared by the spinner listener and the export orchestration alike: the
    // export submission is manually orchestrated (visible-row scoping), so the
    // submit event never reaches the spinner listener — the loading lifecycle
    // must be invoked directly or accepted exports lose their feedback.
    setFormSubmitLoadingState(form);
    // Export answers with a Content-Disposition attachment — the browser
    // downloads in place and never navigates, so neither the bfcache restore
    // nor a fresh render ever resets the button. Restore it on a bounded
    // delay: the feedback window covers the generation of most archives, and
    // a re-click while a large export still runs is answered honestly by the
    // server-side per-actor single-flight lock (BUSY) — the lock, not the
    // button state, is the authoritative duplicate guard.
    setTimeout(() => restoreSubmitButton(form), 15000);
}

function initializeFormSubmitSpinners() {
    const forms = document.querySelectorAll(
        '.login-card form, .register-card form, .forgot-card form, .password-change-card form, #editor-form, #settings-form, .confirm-card form, #purge-all-form, #delete-document-form, form[data-action="purge"], #export-form, #deploy-scaling-form'
    );

    forms.forEach(form => {
        form.addEventListener('submit', event => {
            if (event.defaultPrevented) return;
            if (form.id === 'export-form') {
                activateExportLoadingState(form);
                return;
            }
            setFormSubmitLoadingState(form);
        });
    });

    globalThis.addEventListener('pageshow', (event) => {
        if (event.persisted) {
            forms.forEach(form => restoreSubmitButton(form));
        }
    });
}
let alertCardSequence = 0;

/**
 * Acquire the shared alert container, creating it on first use. The container
 * must NOT be a live region: aria-atomic on it re-announces every prior alert
 * each time a new card arrives (round-11 U4). Each card carries role="alert"
 * — itself an implicit assertive live region — so insertion announces exactly
 * the new message and nothing else.
 */
function getOrCreateAlertContainer() {
    let container = document.querySelector('.alert-container');
    if (!container) {
        container = document.createElement('div');
        container.className = 'alert-container';
        document.body.appendChild(container);
    }
    container.removeAttribute('aria-live');
    container.removeAttribute('aria-atomic');
    return container;
}

/**
 * Create and render an accessible, animated client-side alert card.
 */
function showClientSideAlert(message, type = 'error', options = {}) {
    const container = getOrCreateAlertContainer();
    // Date.now() alone collides for alerts raised inside the same millisecond
    // tick (the per-file rejection loop in filterUploadFiles does exactly
    // that), and a duplicated id makes the delegated dismiss listener resolve
    // getElementById to the FIRST matching card — one click would kill the
    // wrong alert. The counter suffix guarantees uniqueness within the page.
    alertCardSequence += 1;
    const cardId = 'client-alert-' + Date.now() + '-' + alertCardSequence;
    const card = document.createElement('div');
    card.className = `alert-card alert-${type}`;
    card.id = cardId;
    card.setAttribute('role', 'alert');

    const iconName = type === 'success' ? 'check-circle' : 'alert-triangle';
    card.innerHTML = `
        <i data-lucide="${iconName}"></i>
        <span class="alert-msg-span"></span>
        <button type="button" class="alert-close-btn" aria-label="Dismiss message" title="Dismiss message" data-dismiss="${cardId}">
            <i data-lucide="x"></i>
        </button>
    `;
    card.querySelector('.alert-msg-span').textContent = message;
    const closeBtn = card.querySelector('.alert-close-btn');
    if (closeBtn) {
        closeBtn.addEventListener('click', () => dismissCard(card));
    }
    container.appendChild(card);
    if (typeof lucide !== 'undefined' && lucide.createIcons) {
        lucide.createIcons();
    }

    wireAlertDismissal(card, { persistent: Boolean(options.persistent) });
    return card;
}
globalThis.showClientSideAlert = showClientSideAlert;

function dismissCard(card) {
    if (!card || card.classList.contains('fade-out')) return;
    card.classList.add('fade-out');

    let cleanedUp = false;
    const cleanup = () => {
        if (cleanedUp) return;
        cleanedUp = true;
        card.remove();
        const container = document.querySelector('.alert-container');
        if (container?.querySelectorAll('.alert-card').length === 0) {
            container.remove();
        }
    };

    card.addEventListener('transitionend', function handler(e) {
        if (['opacity', 'max-height', 'transform'].includes(e.propertyName)) {
            card.removeEventListener('transitionend', handler);
            cleanup();
        }
    });

    // Fallback safety timeout in case CSS transitions are skipped or reduced-motion is active
    setTimeout(cleanup, 400);
}

/**
 * Settings dialog modal, backdrop closing, and confirmation logic for danger reset memory.
 */
function initializeSettingsModal() {
    const settingsModal = document.getElementById('settings-modal');
    const settingsTriggerBtn = document.getElementById('settings-trigger-btn');
    const settingsCloseBtn = document.getElementById('settings-close-btn');

    const resetTriggerBtn = document.getElementById('reset-trigger-btn');
    const resetCancelBtn = document.getElementById('reset-cancel-btn');
    const resetConfirmInput = document.getElementById('reset_confirm_input');
    const finalResetBtn = document.getElementById('final-reset-btn');

    if (settingsTriggerBtn && settingsModal) {
        settingsTriggerBtn.addEventListener('click', () => {
            // Guard the open state: a second arrival while the dialog is
            // already open throws InvalidStateError otherwise (round-11 U7).
            if (!settingsModal.open) settingsModal.showModal();
        });
    }

    if (settingsCloseBtn && settingsModal) {
        settingsCloseBtn.addEventListener('click', () => {
            settingsModal.close();
        });
    }

    if (settingsModal) {
        // Ensure state resets when dialog closes (including via Escape key)
        settingsModal.addEventListener('close', () => {
            cancelResetConfirmation();
        });

        // Tab focus trap inside modal
        settingsModal.addEventListener('keydown', (event) => {
            trapFocus(settingsModal, event);
        });

        // Backdrop click handling
        settingsModal.addEventListener('click', (event) => {
            const rect = settingsModal.getBoundingClientRect();
            const isInDialog = (
                rect.top <= event.clientY && event.clientY <= rect.top + rect.height &&
                rect.left <= event.clientX && event.clientX <= rect.left + rect.width
            );
            if (!isInDialog) {
                settingsModal.close();
            }
        });
    }

    // Dual action Danger Zone Flow
    if (resetTriggerBtn) {
        resetTriggerBtn.addEventListener('click', () => {
            const initialState = document.getElementById('reset-initial-state');
            const confirmState = document.getElementById('reset-confirm-state');
            if (initialState) initialState.style.display = 'none';
            if (confirmState) confirmState.style.display = 'flex';
            if (resetConfirmInput) {
                resetConfirmInput.value = '';
                resetConfirmInput.focus();
            }
            if (finalResetBtn) {
                finalResetBtn.disabled = true;
                finalResetBtn.setAttribute('aria-disabled', 'true');
                finalResetBtn.setAttribute('title', 'Type RESET to enable');
            }
        });
    }

    if (resetCancelBtn) {
        resetCancelBtn.addEventListener('click', cancelResetConfirmation);
    }

    if (resetConfirmInput) {
        resetConfirmInput.addEventListener('input', () => {
            if (finalResetBtn) {
                const val = resetConfirmInput.value.trim().toUpperCase();
                finalResetBtn.disabled = (val !== 'RESET');
                if (finalResetBtn.disabled) {
                    finalResetBtn.setAttribute('aria-disabled', 'true');
                    finalResetBtn.setAttribute('title', 'Type RESET to enable');
                } else {
                    finalResetBtn.removeAttribute('aria-disabled');
                    finalResetBtn.removeAttribute('title');
                }
            }
        });
    }

    if (finalResetBtn) {
        finalResetBtn.addEventListener('click', (e) => {
            if (!confirm('Are you absolutely sure you want to permanently wipe all database and files? This cannot be undone. This irreversible action removes the database, local files, and connected cloud vectors.')) {
                e.preventDefault();
            }
        });
    }
}

function cancelResetConfirmation() {
    const initialState = document.getElementById('reset-initial-state');
    const confirmState = document.getElementById('reset-confirm-state');
    if (initialState) initialState.style.display = 'block';
    if (confirmState) confirmState.style.display = 'none';
}

/**
 * Handle drag-and-drop file upload zone interaction.
 */
function initializeDragAndDrop() {
    const dropZone = document.getElementById('drop-zone');
    const fileInput = document.getElementById('file-input');
    const uploadForm = document.getElementById('upload-form');

    if (!dropZone || !fileInput || !uploadForm) return;

    const setUploadTriggersDisabled = (disabled) => {
        for (const btn of document.querySelectorAll('.js-upload-trigger')) {
            btn.disabled = disabled;
        }
    };
    const openPickerIfIdle = () => {
        if (uploadForm.dataset.uploadInFlight !== 'true') fileInput.click();
    };

    function validateFilesAndSubmit(files) {
        // Re-entry guard: uploadForm.submit() navigation does not disable the
        // header upload buttons or the keyboard path (pointer-events:none is
        // mouse-only), so without this latch a second picker selection aborts
        // the in-flight navigation and submits a second batch — double upload,
        // double pipeline spend.
        if (uploadForm.dataset.uploadInFlight === 'true') {
            fileInput.value = '';
            showClientSideAlert('An upload is already in progress — wait for it to finish before adding more files.', 'warning');
            return;
        }
        const validFiles = filterUploadFiles(files);
        if (validFiles.length === 0) {
            fileInput.value = '';
            return;
        }

        if (typeof DataTransfer !== 'undefined') {
            const dt = new DataTransfer();
            for (const file of validFiles) {
                dt.items.add(file);
            }
            fileInput.files = dt.files;
        } else if (validFiles.length !== files.length) {
            // Without DataTransfer the filtered set cannot replace
            // fileInput.files — submitting anyway would upload the very files
            // the user was told were skipped (oversized, unsupported, over the
            // batch cap), defeating the client-side caps entirely.
            showClientSideAlert(
                'Your browser cannot filter files before upload. Please select only the supported files, one batch at a time.',
                'error'
            );
            fileInput.value = '';
            return;
        }
        uploadForm.dataset.uploadInFlight = 'true';
        for (const btn of document.querySelectorAll('.js-upload-trigger')) {
            btn.disabled = true;
        }



        // Show immediate loading state inside dropZone & prevent double submissions
        const loaderSvg = `<svg width="36" height="36" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" class="lucide lucide-loader spinner text-primary"><line x1="12" y1="2" x2="12" y2="6"/><line x1="12" y1="18" x2="12" y2="22"/><line x1="4.93" y1="4.93" x2="7.76" y2="7.76"/><line x1="16.24" y1="16.24" x2="19.07" y2="19.07"/><line x1="2" y1="12" x2="6" y2="12"/><line x1="18" y1="12" x2="22" y2="12"/><line x1="4.93" y1="19.07" x2="7.76" y2="16.24"/><line x1="16.24" y1="7.76" x2="19.07" y2="4.93"/></svg>`;
        dropZone.innerHTML = `
            ${loaderSvg}
            <div class="upload-title">Ingesting ${validFiles.length} File${validFiles.length > 1 ? 's' : ''}...</div>
            <div class="upload-subtitle pulse-anim">Uploading to security scan and curation workspace. Please wait.</div>
        `;
        dropZone.setAttribute('aria-disabled', 'true');
        dropZone.style.pointerEvents = 'none';
        dropZone.style.borderColor = 'var(--primary)';
        dropZone.style.background = 'rgba(99, 102, 241, 0.04)';

        uploadForm.submit();
        // Aborted-navigation recovery: the latch normally clears on the next
        // pageshow after the response replaces the dashboard, but a user
        // cancelling the navigation (browser Stop / Esc) stays on this page
        // with the latch set and every trigger disabled — no pageshow ever
        // fires, and uploads are dead until a manual reload. The watchdog
        // waits well beyond legitimate processing: a navigation that commits
        // unloads this document and the timer with it, so the reset can only
        // fire in a still-alive page — which means the navigation never
        // completed. Re-arming then is recovery, not a double-submit window:
        // there is no in-flight navigation left to duplicate (CodeRabbit on
        // #571).
        globalThis.setTimeout(() => {
            if (uploadForm.dataset.uploadInFlight !== 'true') return;
            delete uploadForm.dataset.uploadInFlight;
            setUploadTriggersDisabled(false);
            // The still-alive page proves the navigation never committed, but
            // NOT that the request died: a slow server-side upload is very
            // possibly still processing. Identical bytes are serialized by
            // the dedupe index, yet the user should re-submit knowing the
            // original may still land — a conscious choice, not a silent
            // reset (round-12 A2).
            showClientSideAlert(
                'The upload is taking unusually long. The original may still be processing — retrying now could duplicate the work.',
                'warning',
                { persistent: true }
            );
            dropZone.innerHTML = originalDropZoneHtml;
            dropZone.removeAttribute('aria-disabled');
            dropZone.style.pointerEvents = '';
            dropZone.style.borderColor = '';
            dropZone.style.background = '';
            // Same recovery shape as the pageshow reset: without clearing the
            // input, re-selecting the identical batch never fires change.
            fileInput.value = '';
            if (typeof lucide !== 'undefined') lucide.createIcons();
        }, 60000);
    }

    dropZone.addEventListener('click', openPickerIfIdle);
    dropZone.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            openPickerIfIdle();
        }
    });

    fileInput.addEventListener('change', () => {
        if (fileInput.files.length > 0) {
            validateFilesAndSubmit(fileInput.files);
        }
    });


    const originalDropZoneHtml = dropZone.innerHTML;

    globalThis.addEventListener('pageshow', (event) => {
        if (event.persisted && dropZone) {
            delete uploadForm.dataset.uploadInFlight;
            setUploadTriggersDisabled(false);
            dropZone.innerHTML = originalDropZoneHtml;
            dropZone.removeAttribute('aria-disabled');
            dropZone.style.pointerEvents = '';
            dropZone.style.borderColor = '';
            dropZone.style.background = '';
            if (fileInput) fileInput.value = '';
            if (typeof lucide !== 'undefined') lucide.createIcons();
        }
    });

    ['dragenter', 'dragover'].forEach(eventName => {
        dropZone.addEventListener(eventName, e => {
            e.preventDefault();
            dropZone.classList.add('dragover');
        }, false);
    });

    ['dragleave', 'drop'].forEach(eventName => {
        dropZone.addEventListener(eventName, e => {
            e.preventDefault();
            dropZone.classList.remove('dragover');
        }, false);
    });

    dropZone.addEventListener('drop', e => {
        const dt = e.dataTransfer;
        const files = dt.files;
        if (files.length > 0) {
            fileInput.files = files;
            validateFilesAndSubmit(files);
        }
    });
}

/**
 * Handle Library Export checklist, Select All / Clear All, and document deletion.
 */
function initializeExportActions() {
    const docSelectors = document.querySelectorAll('.doc-selector');
    const selectAllBtn = document.getElementById('btn-select-all');
    const clearAllBtn = document.getElementById('btn-clear-all');
    const bulkRestartBtn = document.getElementById('btn-bulk-restart');
    const bulkDeleteBtn = document.getElementById('btn-bulk-delete');
    const exportForm = document.getElementById('export-form');

    if (docSelectors) {
        docSelectors.forEach(cb => {
            cb.addEventListener('change', toggleExportFooter);
        });
    }

    if (selectAllBtn) {
        selectAllBtn.addEventListener('click', () => selectAllCheckbox(true));
    }

    if (clearAllBtn) {
        clearAllBtn.addEventListener('click', () => selectAllCheckbox(false));
    }

    // Dynamic multi-format export action routing based on format selector
    const exportFormatSelect = document.getElementById('export-format');
    if (exportForm) {
        exportForm.addEventListener('submit', (e) => {
            const staleActionInput = exportForm.querySelector('input[name="action"]');
            if (staleActionInput) {
                staleActionInput.remove();
            }
            if (exportFormatSelect) {
                const selectedOpt = exportFormatSelect.options[exportFormatSelect.selectedIndex];
                exportForm.action = selectedOpt.dataset.action || '/export/';
            } else {
                exportForm.action = '/export/';
            }
            // Shared-corpus rows are visible but not exportable by non-owners.
            // Surface the exclusion before submission rather than letting the
            // user discover it as a silently smaller archive — and block the
            // meaningless all-shared submission outright rather than round-
            // tripping to the server error. The evaluation scopes to visible
            // rows, the same set the submission acts on.
            const allChecked = Array.from(document.querySelectorAll('.doc-selector:checked'));
            const selected = allChecked.filter(isDocCheckboxVisible);
            const excludedCount = selected.filter(cb => cb.dataset.exportable === 'false').length;
            if (selected.length && excludedCount === selected.length) {
                e.preventDefault();
                showClientSideAlert(
                    'Only your own uploads can be exported — every selected document is a shared corpus row owned by other users.',
                    'error'
                );
                return;
            }
            if (excludedCount) {
                showClientSideAlert(
                    `${excludedCount} shared document${excludedCount === 1 ? '' : 's'} will be excluded from the export — only your own uploads are exportable.`,
                    'warning'
                );
            }
            e.preventDefault();
            activateExportLoadingState(exportForm);
            submitFormScopingVisible(exportForm);
        });
    }

    const spinnerSvg = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" class="spinner mr-8"><line x1="12" y1="2" x2="12" y2="6"/><line x1="12" y1="18" x2="12" y2="22"/><line x1="4.93" y1="4.93" x2="7.76" y2="7.76"/><line x1="16.24" y1="16.24" x2="19.07" y2="19.07"/><line x1="2" y1="12" x2="6" y2="12"/><line x1="18" y1="12" x2="22" y2="12"/><line x1="4.93" y1="19.07" x2="7.76" y2="16.24"/><line x1="16.24" y1="7.76" x2="19.07" y2="4.93"/></svg>`;

    if (bulkRestartBtn && exportForm) {
        bulkRestartBtn.addEventListener('click', () => {
            if (confirm('Are you sure you want to restart curation for the selected documents?')) {
                bulkRestartBtn.innerHTML = `${spinnerSvg} Restarting...`;
                bulkRestartBtn.setAttribute('aria-disabled', 'true');
                bulkRestartBtn.style.pointerEvents = 'none';
                bulkRestartBtn.style.opacity = '0.85';

                let actionInput = exportForm.querySelector('input[name="action"]');
                if (!actionInput) {
                    actionInput = document.createElement('input');
                    actionInput.type = 'hidden';
                    actionInput.name = 'action';
                    exportForm.appendChild(actionInput);
                }
                actionInput.value = 'restart';
                const actionUrl = bulkRestartBtn.dataset.actionUrl;
                if (actionUrl && actionUrl.startsWith('/') && !actionUrl.startsWith('//')) {
                    exportForm.action = actionUrl;
                }
                submitFormScopingVisible(exportForm);
            }
        });
    }

    if (bulkDeleteBtn && exportForm) {
        bulkDeleteBtn.addEventListener('click', () => {
            if (confirm('Are you sure you want to delete the selected documents? This cannot be undone.')) {
                bulkDeleteBtn.innerHTML = `${spinnerSvg} Deleting...`;
                bulkDeleteBtn.setAttribute('aria-disabled', 'true');
                bulkDeleteBtn.style.pointerEvents = 'none';
                bulkDeleteBtn.style.opacity = '0.85';

                let actionInput = exportForm.querySelector('input[name="action"]');
                if (!actionInput) {
                    actionInput = document.createElement('input');
                    actionInput.type = 'hidden';
                    actionInput.name = 'action';
                    exportForm.appendChild(actionInput);
                }
                actionInput.value = 'delete';
                const actionUrl = bulkDeleteBtn.dataset.actionUrl;
                if (actionUrl && actionUrl.startsWith('/') && !actionUrl.startsWith('//')) {
                    exportForm.action = actionUrl;
                }
                submitFormScopingVisible(exportForm);
            }
        });
    }

    // BUG-01 REMOVED: The legacy document.addEventListener('click') block that
    // submitted id="delete-form" synchronously (non-AJAX) has been removed.
    // initializeDeleteActions() below registers the correct AJAX handler for
    // .btn-delete-doc and is the single authoritative click handler.

    const bulkRestartOrigHtml = bulkRestartBtn?.innerHTML;
    const bulkDeleteOrigHtml = bulkDeleteBtn?.innerHTML;

    globalThis.addEventListener('pageshow', (event) => {
        if (event.persisted) {
            if (bulkRestartBtn && bulkRestartOrigHtml) {
                bulkRestartBtn.innerHTML = bulkRestartOrigHtml;
                bulkRestartBtn.removeAttribute('aria-disabled');
                bulkRestartBtn.style.pointerEvents = '';
                bulkRestartBtn.style.opacity = '';
            }
            if (bulkDeleteBtn && bulkDeleteOrigHtml) {
                bulkDeleteBtn.innerHTML = bulkDeleteOrigHtml;
                bulkDeleteBtn.removeAttribute('aria-disabled');
                bulkDeleteBtn.style.pointerEvents = '';
                bulkDeleteBtn.style.opacity = '';
            }
            if (typeof lucide !== 'undefined') lucide.createIcons();
        }
    });
}

/**
 * True when a document checkbox's row is not hidden by the library filter.
 * Shared by the export-footer count and export/RAG collection so hidden rows
 * never ghost-pollute actions while their checked state is preserved.
 */
function isDocCheckboxVisible(cb) {
    const row = cb.closest('tr');
    return row?.style.display !== 'none';
}

function submitFormScopingVisible(form) {
    // Checked rows hidden by the library filter are preserved for restoration
    // but are not part of any submission scope — export, restart, and delete
    // must act on exactly what the footer count presents as selected.
    // form.submit() serializes synchronously, so the suppression lifts
    // immediately after the call; download responses never navigate, and
    // redirect responses rebuild the page either way.
    const hiddenChecked = Array.from(form.querySelectorAll('.doc-selector:checked'))
        .filter(cb => !isDocCheckboxVisible(cb));
    hiddenChecked.forEach(cb => { cb.disabled = true; });
    try {
        form.submit();
    } finally {
        // The suppression must never outlive the serialization even if the
        // submit itself fails — disabled inputs would corrupt later actions.
        hiddenChecked.forEach(cb => { cb.disabled = false; });
    }
}

function toggleExportFooter() {
    const checkboxes = document.querySelectorAll('.doc-selector:checked');
    const count = Array.from(checkboxes).filter(isDocCheckboxVisible).length;
    const footer = document.getElementById('export-actions-bar');
    const countLabel = document.getElementById('selected-count');

    if (countLabel) countLabel.textContent = count;
    if (footer) {
        if (count > 0) {
            footer.classList.add('visible');
        } else {
            footer.classList.remove('visible');
        }
    }
}

function selectAllCheckbox(select) {
    const checkboxes = document.querySelectorAll('.doc-selector');
    checkboxes.forEach(cb => {
        const row = cb.closest('tr');
        if (select && row?.style.display === 'none') {
            // Ignore rows currently hidden by our instant table filter
            return;
        }
        cb.checked = select;
    });
    toggleExportFooter();
}

/**
 * Dynamic instant client-side filtering for the Library documents table with accessible clear control.
 */
/**
 * Dashboard page controls: upload trigger buttons and the library sort select.
 * Replaces former inline onclick/onchange handlers so the CSP can tighten.
 */
function initializeDashboardPageControls() {
    const fileInput = document.getElementById('file-input');
    document.querySelectorAll('.js-upload-trigger').forEach((btn) => {
        btn.addEventListener('click', () => {
            if (fileInput) fileInput.click();
        });
    });

    const sortSelect = document.getElementById('sort-select');
    if (sortSelect) {
        sortSelect.addEventListener('change', () => {
            const val = sortSelect.value;
            if (/^[-a-zA-Z0-9_]+$/.test(val)) {
                const url = new URL(globalThis.location.href);
                url.searchParams.set('sort_by', val);
                globalThis.location.href = url.pathname + url.search;
            }
        });
    }
}

function initializeLibraryFilter() {
    const filterInput = document.getElementById('table-filter');
    if (!filterInput) return;

    const wrapper = filterInput.closest('.table-filter-wrapper');

    // Create clear button dynamically to avoid markup modification and preserve accessibility
    const clearBtn = document.createElement('button');
    clearBtn.type = 'button';
    clearBtn.className = 'table-filter-clear-btn';
    clearBtn.setAttribute('aria-label', 'Clear filter text');
    clearBtn.title = 'Clear filter';
    clearBtn.innerHTML = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>`;

    if (wrapper) {
        wrapper.appendChild(clearBtn);
    }

    function updateUIState() {
        const query = (filterInput.value || '').trim();
        const hasText = query.length > 0;
        if (hasText) {
            clearBtn.style.display = 'inline-flex';
            filterInput.style.paddingRight = '28px';
        } else {
            clearBtn.style.display = 'none';
            filterInput.style.paddingRight = '12px';
        }
    }

    filterInput.addEventListener('input', () => {
        applyLibraryFilter(filterInput.value);
        updateUIState();
    });

    clearBtn.addEventListener('click', () => {
        filterInput.value = '';
        applyLibraryFilter('');
        updateUIState();
        filterInput.focus();
    });

    // Support Escape key to clear or blur; Enter must not submit a surrounding form
    filterInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            return;
        }
        if (e.key === 'Escape') {
            if (filterInput.value !== '') {
                e.preventDefault();
                filterInput.value = '';
                applyLibraryFilter('');
                updateUIState();
            } else {
                filterInput.blur();
            }
        }
    });

    // Run initial state setup
    updateUIState();
}

function applyLibraryFilter(filterValue) {
    const query = (filterValue || '').toLowerCase().trim();
    const rows = document.querySelectorAll('.files-panel table tbody tr[data-doc-id]');
    if (rows.length === 0) return; // Library is empty, no filter needed

    let visibleCount = 0;

    rows.forEach(row => {
        const cells = row.querySelectorAll('td');
        if (cells.length < 2) return; // Skip empty state or special rows

        // Search title (index 1) and author/metadata text (index 2) safely
        const titleText = cells[1] ? cells[1].textContent : '';
        const metaText = cells[2] ? cells[2].textContent : '';
        const textToSearch = (titleText + ' ' + metaText).toLowerCase();
        const matches = textToSearch.includes(query);
        if (matches) {
            row.style.display = '';
            visibleCount++;
        } else {
            row.style.display = 'none';
            // Selections are preserved, not discarded: the user checked these
            // rows explicitly, and silently unchecking them destroys work when
            // the filter is cleared. Export/RAG collection scopes to visible
            // rows instead, so hidden selections can't ghost-pollute either.
        }
    });

    // Dynamic filtered empty-state block
    let emptyStateRow = document.getElementById('table-filter-empty-row');
    if (visibleCount === 0 && query !== '') {
        if (!emptyStateRow) {
            emptyStateRow = document.createElement('tr');
            emptyStateRow.id = 'table-filter-empty-row';
            emptyStateRow.innerHTML = `
                <td colspan="6" class="empty-table-cell js-empty-state-lg">
                    <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" class="js-muted-block"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/><path d="M8 11h6"/></svg>
                    <p id="table-filter-empty-text" class="js-form-caption"></p>
                    <button type="button" class="btn btn-secondary" id="table-filter-empty-clear-btn" title="Clear Filter">Clear Filter</button>
                </td>
            `;
            document.querySelector('.files-panel table tbody').appendChild(emptyStateRow);

            const clearBtn = emptyStateRow.querySelector('#table-filter-empty-clear-btn');
            if (clearBtn) {
                clearBtn.addEventListener('click', () => {
                    const filterInput = document.getElementById('table-filter');
                    if (filterInput) {
                        filterInput.value = '';
                        filterInput.dispatchEvent(new Event('input'));
                        filterInput.focus();
                    }
                });
            }
        }
        const emptyTextEl = emptyStateRow.querySelector('#table-filter-empty-text');
        if (emptyTextEl) {
            emptyTextEl.textContent = `No documents match your filter term "${filterValue}".`;
        }
    } else if (emptyStateRow) {
        emptyStateRow.remove();
    }

    // Sync the export footer count after any row visibility / checked-state changes
    toggleExportFooter();
}

/**
 * Vector Search panel querying and grounded Q&A rendering.
 */
function initializeRAGSearch() {
    const ragQuery = document.getElementById('rag-query');
    const ragBtn = document.getElementById('rag-btn');
    const ragLoader = document.getElementById('rag-loader');
    const ragResults = document.getElementById('rag-results-container');
    const ragAnswer = document.getElementById('rag-answer');
    const ragSourcesList = document.getElementById('rag-sources-list');
    const ragSearchForm = document.getElementById('rag-search-form');
    const errorSettingsTrigger = document.getElementById('error-settings-trigger');

    if (ragSearchForm) {
        ragSearchForm.addEventListener('submit', (e) => {
            e.preventDefault();
            runSemanticRAG().catch((err) => console.error('RAG search error:', err));
        });
    }

    if (errorSettingsTrigger) {
        errorSettingsTrigger.addEventListener('click', (e) => {
            e.preventDefault();
            const modal = document.getElementById('settings-modal');
            if (modal && !modal.open) modal.showModal();
        });
    }

    function renderRagSources(sources) {
        const ragSourcesWrap = document.getElementById('rag-sources');
        if (ragSourcesWrap) ragSourcesWrap.style.display = '';
        ragSourcesList.innerHTML = '';
        if (!sources || sources.length === 0) {
            const li = document.createElement('li');
            li.textContent = 'No sources linked';
            ragSourcesList.appendChild(li);
            return;
        }
        sources.forEach(src => {
            const li = document.createElement('li');
            li.style.marginBottom = '6px';
            if (src.uuid) {
                const a = document.createElement('a');
                a.href = `/document/${encodeURIComponent(src.uuid)}/`;
                a.style.color = 'var(--accent)';
                a.style.textDecoration = 'none';
                a.style.fontWeight = '600';
                a.textContent = src.title || 'Untitled Document';
                li.appendChild(a);
            } else {
                const spanTitle = document.createElement('span');
                spanTitle.style.fontWeight = '600';
                spanTitle.textContent = src.title || 'Untitled Document';
                li.appendChild(spanTitle);
            }
            const span = document.createElement('span');
            // Cached semantic hits deliberately arrive with chunk_index null
            // (rag_cache retains only source UUIDs — see _hydrate_source_from_uuid):
            // Number(null) is 0, so an unconditional render would fabricate a
            // phantom "Chunk: #1" coordinate the grounding never produced.
            // Only a genuine integer coordinate may be rendered; the citation
            // simply omits it otherwise.
            const sourceDetails = [`Lang: ${src.language || 'auto'}`];
            if (Number.isInteger(src.chunk_index)) {
                sourceDetails.push(`Chunk: #${src.chunk_index + 1}`);
            }
            span.textContent = ` (${sourceDetails.join(', ')})`;
            li.appendChild(span);
            ragSourcesList.appendChild(li);
        });
    }

    function getSelectedDocIds() {
        const checkedBoxes = document.querySelectorAll('.doc-selector:checked');
        // Hidden-by-filter rows keep their checked state (so clearing the
        // filter restores the user's full selection) but are excluded here —
        // export and RAG scoping act on what the user can see is selected.
        return Array.from(checkedBoxes).filter(isDocCheckboxVisible).map(cb => cb.value);
    }

    function buildRagUrl(query, streaming = false) {
        const docIds = getSelectedDocIds();
        // The server truncates document_ids at 50 (view_rag scope bound) —
        // without disclosure a 60-document selection silently grounds the
        // answer in only the first 50 while the user believes the whole
        // corpus was consulted. Bulk actions already reject over-limit
        // selections explicitly; RAG discloses rather than rejects because
        // the truncated scope is still a useful, safe answer.
        if (docIds.length > 50) {
            // Replace semantics, one notice per search: the streaming attempt
            // and the fallback both build URLs, and an unguarded alert per
            // build stacked duplicates — while a later within-cap search
            // inherited stale notices describing the wrong answer (CodeRabbit
            // review thread on PR #623).
            document.querySelectorAll('.rag-scope-cap-alert').forEach(el => el.remove());
            const notice = showClientSideAlert(`RAG scoping is limited to 50 documents — only the first 50 of your ${docIds.length}-document selection will ground this answer.`);
            if (notice?.classList) notice.classList.add('rag-scope-cap-alert');
        } else {
            // A within-cap search invalidates any prior cap notice — the
            // answer it described is no longer the one on screen.
            document.querySelectorAll('.rag-scope-cap-alert').forEach(el => el.remove());
        }
        let url = `${streaming ? '/api/v1/stream-query/' : '/rag-search/'}?q=${encodeURIComponent(query)}`;
        if (docIds.length > 0) {
            url += `&document_ids=${docIds.map(encodeURIComponent).join(',')}`;
        }
        return url;
    }

    function _setRagSearchBusy(isBusy) {
        ragLoader.style.display = isBusy ? 'block' : 'none';
        ragBtn.disabled = isBusy;
        if (isBusy) {
            ragResults.style.display = 'none';
            ragBtn.setAttribute('title', 'Searching...');
        } else {
            ragBtn.removeAttribute('title');
        }
    }

    function _renderFallbackRagAnswer(data) {
        ragAnswer.innerHTML = getRagAnswerHtml(data);
        renderRagSources(data?.sources);
    }

    async function runStrictLibrarianSearch(query, librarianUrl) {
        // Same-origin guard, matching the compile-KB fetch hardening above.
        const librarianBase = new URL(librarianUrl, globalThis.location.origin);
        if (librarianBase.origin !== globalThis.location.origin) {
            throw new Error('Strict Librarian endpoint must be same-origin.');
        }
        const csrfToken = document.querySelector('input[name="csrfmiddlewaretoken"]')?.value || '';
        const { response: resp, data } = await fetchJsonWithTimeout(librarianBase.pathname + librarianBase.search, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                ...(csrfToken ? { 'X-CSRFToken': csrfToken } : {}),
            },
            body: JSON.stringify({ query }),
        });
        if (!resp.ok) throw new Error(data?.error || 'Strict Librarian search failed.');
        // Round-17 F-AUT-2: null-data success here is the login page, not an
        // empty corpus — rendering it as "No verbatim anchor matches found"
        // fabricates an authoritative negative over a dead session.
        if (isSessionExpiryResponse(resp, data)) {
            notifySessionExpired();
            throw new Error(SESSION_EXPIRY_COPY);
        }
        const evidence = Array.isArray(data?.evidence) ? data.evidence : [];
        const ragSourcesWrap = document.getElementById('rag-sources');
        ragAnswer.textContent = evidence.length
            ? `Strict Librarian (${evidence.length} verbatim matches, zero LLM):`
            : 'No verbatim anchor matches found.';
        ragSourcesList.replaceChildren();
        if (ragSourcesWrap) ragSourcesWrap.style.display = evidence.length ? 'block' : 'none';
        evidence.forEach(ev => {
            const li = document.createElement('li');
            const label = document.createElement('label');
            label.className = 'rag-source-label';
            if (ev.anchor_id) {
                const cb = document.createElement('input');
                cb.type = 'checkbox';
                cb.className = 'korda-anchor-select';
                cb.value = String(ev.anchor_id);
                cb.dataset.docSlug = String(ev.doc_slug || '');
                label.appendChild(cb);
            }
            const textSpan = document.createElement('span');
            textSpan.textContent = `[${ev.doc_slug || ev.source_id || 'source'} | ${ev.coord || ''}] ${ev.quote || ''}`;
            label.appendChild(textSpan);
            li.appendChild(label);
            ragSourcesList.appendChild(li);
        });
    }

    document.querySelectorAll('.btn-compile-kb').forEach(btn => {
        btn.addEventListener('click', async () => {
            const rawCompileUrl = btn.dataset.compileUrl;
            if (!rawCompileUrl) return;
            const baseUrl = new URL(rawCompileUrl, globalThis.location.origin);
            if (baseUrl.origin !== globalThis.location.origin) return;
            btn.disabled = true;
            try {
                const { response: resp, data } = await fetchJsonWithTimeout(baseUrl.pathname + baseUrl.search);
                if (!resp.ok) throw new Error(data?.error || 'Failed to compile knowledge base.');
                // Round-17 F-AUT-2: a dead session reads as zero bundles —
                // "no verified crystals" would be a fabricated inventory.
                if (isSessionExpiryResponse(resp, data)) {
                    notifySessionExpired();
                    throw new Error(SESSION_EXPIRY_COPY);
                }
                const count = Number(data?.bundle_count || 0);
                if (count < 1) {
                    showClientSideAlert('No verified crystals available to compile yet. Synthesize a crystal first.', 'warning');
                    return;
                }
                // Multi-part bundles download as one zip archive: a loop of
                // synchronous programmatic clicks trips the browser's
                // automatic-multiple-download protection, silently dropping
                // parts ≥2 for exactly the heavy users multi-part exists for.
                // A single-part bundle keeps the plain markdown download.
                const dlUrl = new URL(baseUrl.pathname, globalThis.location.origin);
                dlUrl.searchParams.set('download', '1');
                dlUrl.searchParams.set('part', count > 1 ? 'all' : '1');
                const link = document.createElement('a');
                link.href = dlUrl.pathname + dlUrl.search;
                link.download = count > 1 ? 'korda_kb_bundle.zip' : 'korda_kb_part_1.md';
                document.body.appendChild(link);
                link.click();
                link.remove();
            } catch (err) {
                showClientSideAlert(err.message || 'Markdown compilation failed.', 'error');
            } finally {
                btn.disabled = false;
            }
        });
    });

    const crystalDialog = document.getElementById('crystal-synth-dialog');
    const crystalForm = document.getElementById('crystal-synth-form');
    const openCrystalBtn = document.getElementById('btn-open-crystal-dialog');
    const closeCrystalBtn = document.getElementById('btn-close-crystal-dialog');
    const cancelCrystalBtn = document.getElementById('btn-cancel-crystal-dialog');
    if (crystalDialog && crystalForm && openCrystalBtn) {
        openCrystalBtn.addEventListener('click', () => {
            const checkedAnchors = Array.from(document.querySelectorAll('.korda-anchor-select:checked'));
            const anchorInput = document.getElementById('crystal-anchor-ids');
            const slugInput = document.getElementById('crystal-doc-slug');
            if (anchorInput) {
                // Always sync: a stale value from a previous open would submit
                // anchor ids the user can no longer see or uncheck.
                anchorInput.value = checkedAnchors.map(el => el.value).join(', ');
            }
            if (slugInput && !slugInput.value && checkedAnchors[0]?.dataset?.docSlug) {
                slugInput.value = checkedAnchors[0].dataset.docSlug;
            }
            // A previous submission's outcome string must not survive into the
            // fresh dialog — "Saved crystal (…)" over an untouched form reads
            // as if the new input were already submitted.
            const synthStatus = document.getElementById('crystal-synth-status');
            if (synthStatus) synthStatus.textContent = '';
            if (typeof crystalDialog.showModal === 'function' && !crystalDialog.open) crystalDialog.showModal();
        });
        [closeCrystalBtn, cancelCrystalBtn].forEach(el => {
            if (el) el.addEventListener('click', () => crystalDialog.close());
        });
        const _readCsvInput = id => (document.getElementById(id)?.value || '')
            .split(',').map(s => s.trim()).filter(Boolean);

        const _readTextInput = (id, fallback = '') => document.getElementById(id)?.value || fallback;

        const _buildCrystalPayload = () => ({
            title: _readTextInput('crystal-title'),
            doc_slug: _readTextInput('crystal-doc-slug', 'general'),
            summary: _readTextInput('crystal-summary'),
            anchor_ids: _readCsvInput('crystal-anchor-ids'),
            tags: _readCsvInput('crystal-tags'),
        });

        const _postCrystalSynthesis = async (synthUrl, payload) => {
            const csrfToken = document.querySelector('input[name="csrfmiddlewaretoken"]')?.value || '';
            const headers = { 'Content-Type': 'application/json' };
            if (csrfToken) headers['X-CSRFToken'] = csrfToken;
            const { response: resp, data } = await fetchJsonWithTimeout(synthUrl, { method: 'POST', headers, body: JSON.stringify(payload) });
            if (!resp.ok) throw new Error(data?.error || 'Failed to save crystal.');
            // Round-17 F-AUT-1: a dead session answers this POST with the
            // login page seen through the redirect — success-shaped, no JSON.
            // The pre-fix lane returned 'ok' for that shape and announced
            // "Saved crystal (ok)." over a write the server never performed.
            // Legitimate success carries the crystal envelope unconditionally.
            if (isSessionExpiryResponse(resp, data)) {
                notifySessionExpired();
                throw new Error(SESSION_EXPIRY_COPY);
            }
            if (!data?.crystal) throw new Error('Save was not confirmed by the server — the crystal was not persisted. Please retry.');
            return data.crystal.status || 'ok';
        };

        const _submitCrystalSynthesis = async () => {
            const statusEl = document.getElementById('crystal-synth-status');
            const submitBtn = document.getElementById('btn-submit-crystal');
            const synthUrl = crystalForm.dataset.synthesizeUrl;
            if (!synthUrl) return;
            if (submitBtn) submitBtn.disabled = true;
            if (statusEl) statusEl.textContent = 'Saving verified crystal...';
            try {
                const status = await _postCrystalSynthesis(synthUrl, _buildCrystalPayload());
                if (statusEl) statusEl.textContent = `Saved crystal (${status}).`;
                crystalForm.reset();
                setTimeout(() => crystalDialog.close(), 500);
            } catch (err) {
                if (statusEl) statusEl.textContent = err.message || 'Crystal synthesis failed.';
            } finally {
                if (submitBtn) submitBtn.disabled = false;
            }
        };

        crystalForm.addEventListener('submit', e => {
            e.preventDefault();
            return _submitCrystalSynthesis();
        });
    }

    async function _executeStreamingOrFallbackRag(query) {
        let streamedSources = [];
        ragAnswer.textContent = '';
        ragResults.style.display = 'block';
        // Per-token mutation inside an aria-live region re-announces the whole
        // answer hundreds of times on screen readers — effectively unlistenable.
        // Mute the live region while tokens stream, then restore it and announce
        // completion once through the dedicated status node.
        const liveRegion = ragAnswer.closest('[aria-live]');
        const hadPolite = liveRegion?.getAttribute('aria-live') === 'polite';
        if (hadPolite) liveRegion.setAttribute('aria-live', 'off');
        // The server emits a terminal {done:true} event only after the final
        // token. Transport-level cuts (worker timeout, proxy reset, scale-down)
        // end the reader without it — without tracking, a truncated answer is
        // indistinguishable from a complete one.
        const truncationNote = '[This answer may be incomplete — the response stream ended early. Please retry if needed.]';
        let sawDoneEvent = false;
        try {
            await executeRagStream(buildRagUrl(query, true), event => {
                // First live event means output is rendering in the results
                // pane — keeping the "running vector search" loader visible
                // alongside it contradicts the stream. The busy state
                // (disabled button) persists until completion regardless.
                ragLoader.style.display = 'none';
                if (event.error) {
                    // Clear partial tokens before surfacing the error: leftover
                    // fragments read as a complete short answer otherwise.
                    ragAnswer.textContent = '';
                    throw new Error(event.error);
                }
                if (event.done) sawDoneEvent = true;
                if (event.sources) {
                    streamedSources = event.sources;
                    renderRagSources(streamedSources);
                }
                if (event.token) ragAnswer.textContent += event.token;
            });
            if (!sawDoneEvent) {
                // The terminal done sentinel is the only clean-termination
                // signal; its absence means truncation regardless of how much
                // text arrived — including none (a cut after the sources frame
                // would otherwise show a bare source list with no error sign).
                ragAnswer.textContent = ragAnswer.textContent ? `${ragAnswer.textContent}\n\n${truncationNote}` : truncationNote;
            }
            _announceRagAnswerComplete();
        } catch (streamError) {
            if (!(streamError instanceof RagStreamUnavailableError)) {
                // Transport failure mid-stream (stall timeout, reset, offline):
                // tokens already appended are truncated output, yet nothing in
                // the pane marks them — the clean-close path appends the note,
                // and the server-error path clears partials, so a stall was
                // the only outcome leaving fragments reading as a complete
                // short answer. Annotate rather than clear: partial content
                // may still be useful, and the error alert communicates the
                // failure itself.
                if (!sawDoneEvent && ragAnswer.textContent) {
                    ragAnswer.textContent += `\n\n${truncationNote}`;
                }
                throw streamError;
            }
            // The fallback is a silent up-to-30s fetch — restore the loader
            // for its duration so the user is not staring at a static pane.
            ragLoader.style.display = 'block';
            const data = await executeRagFetch(buildRagUrl(query));
            ragLoader.style.display = 'none';
            _renderFallbackRagAnswer(data);
            // Completion parity with the SSE path: the live region was muted
            // for the fetch, so without this the fallback answer arrives in
            // silence for screen-reader users.
            _announceRagAnswerComplete();
        } finally {
            if (hadPolite) liveRegion.setAttribute('aria-live', 'polite');
        }
    }

    function _announceRagAnswerComplete() {
        const statusNode = document.getElementById('rag-sr-status');
        if (statusNode) statusNode.textContent = 'Answer received.';
    }

    let ragSearchInFlight = false;

    // Round-18 RAG-F3: the previous answer's citations survived the answer
    // clear — a failed or in-flight new query left stale sources reading as
    // if they grounded whatever state the pane showed. Both generation paths
    // re-render sources only on completion, so the list must empty at
    // submission time.
    function _clearRagCitations() {
        ragSourcesList.innerHTML = '';
        const ragSourcesWrap = document.getElementById('rag-sources');
        if (ragSourcesWrap) ragSourcesWrap.style.display = 'none';
    }

    async function runSemanticRAG() {
        if (!ragQuery || !ragBtn || !ragLoader || !ragResults || !ragAnswer || !ragSourcesList) return;
        // Re-entrant submissions (Enter inside the query input re-fires the
        // form even while the button is disabled) would start a second SSE
        // stream whose tokens interleave into the same answer element.
        if (ragSearchInFlight) return;
        const query = ragQuery.value.trim();
        if (!query) {
            ragQuery.focus();
            if (typeof globalThis.showClientSideAlert === 'function') {
                globalThis.showClientSideAlert('Please enter a search query first.', 'error');
            }
            return;
        }

        ragSearchInFlight = true;
        _setRagSearchBusy(true);
        _clearRagCitations();

        try {
            const strictToggle = document.getElementById('strict-librarian-toggle');
            if (strictToggle?.checked && strictToggle.dataset.librarianUrl) {
                await runStrictLibrarianSearch(query, strictToggle.dataset.librarianUrl);
            } else {
                await _executeStreamingOrFallbackRag(query);
            }
            ragResults.style.display = 'block';
        } catch (err) {
            const translated = translateRagTransportError(err);
            showClientSideAlert(translated.message || 'An error occurred during vector search.');
            console.error(err);
        } finally {
            ragSearchInFlight = false;
            _setRagSearchBusy(false);
        }
    }


    globalThis.addEventListener('pageshow', (event) => {
        if (event.persisted) {
            if (ragLoader) ragLoader.style.display = 'none';
            if (ragBtn) {
                ragBtn.disabled = false;
                ragBtn.removeAttribute('title');
            }
        }
    });
}

/**
 * Initial global Chart instance pointer for smooth live token updates.
 */
let tokensChartInstance = null;

function initializeTokensChart() {
    const tokensChartEl = document.getElementById('tokensChart');
    if (!tokensChartEl || typeof Chart === 'undefined' || typeof tokensChartEl.getContext !== 'function') return;

    const ctx = tokensChartEl.getContext('2d');
    if (!ctx) return;

    const prompt_tokens = Number.parseInt(tokensChartEl.dataset.prompt || '0', 10);
    const candidates_tokens = Number.parseInt(tokensChartEl.dataset.candidates || '0', 10);
    // Zero usage must never render as a full ring: the pre-fix seed faked a
    // 1-token input slice, so a fresh account's chart claimed spend that never
    // happened. The placeholder slice is honestly labeled instead.
    const hasUsage = (prompt_tokens + candidates_tokens) > 0;

    tokensChartInstance = new Chart(ctx, {
            type: 'doughnut',
            data: {
                labels: hasUsage ? ['Input Prompt', 'Output Reason'] : ['No usage yet'],
                datasets: [{
                    data: hasUsage ? [prompt_tokens, candidates_tokens] : [1],
                    backgroundColor: hasUsage ? ['#6366f1', '#a855f7'] : ['#3f3f46'],
                    borderWidth: 0,
                    hoverOffset: 4
                }]
            },
            options: {
                cutout: '75%',
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        callbacks: {
                            label: function(context) {
                                if (tokensChartInstance?._kordaPlaceholder) {
                                    return ' No token usage yet';
                                }
                                return ` ${context.label}: ${context.raw.toLocaleString()} tokens`;
                            }
                        }
                    }
                }
            }
        });
    tokensChartInstance._kordaPlaceholder = !hasUsage;
}

/**
 * Compact helper to format numbers (e.g. 15000 -> 15.0K, 1500000 -> 1.5M).
 */
function formatCompact(num) {
    const val = Number(num) || 0;
    if (val >= 1000000) {
        return (val / 1000000).toFixed(1).replace(/\.0$/, '') + 'M';
    }
    if (val >= 1000) {
        return (val / 1000).toFixed(1).replace(/\.0$/, '') + 'K';
    }
    return val.toString();
}

/**
 * Asynchronous Background Status Poller (Fallback).
 * Periodically queries `/api/documents/status/` and updates indicators dynamically.
 */
function _statusPollQuery() {
    // Detail pages poll this same endpoint, and their document can sit
    // arbitrarily deep in the corpus ordering — outside the windowed
    // snapshot the server now returns. Pass it explicitly so the server
    // unions it in through the authorized read (round-17 review thread on
    // #629). Extracted: runPoller sits at the complexity ceiling.
    const detailMatch = /\/document\/([^/]+)\//.exec(globalThis.location.pathname);
    let statusQuery = globalThis.location.search;
    if (detailMatch && !statusQuery.includes('detail_doc=')) {
        statusQuery += (statusQuery ? '&' : '?') + `detail_doc=${encodeURIComponent(detailMatch[1])}`;
    }
    return statusQuery;
}

function initializeStatusPoller() {
    let activePoll = false;
    let pending = false;
    let stopped = false;
    let suspended = false;
    let controller;
    let consecutiveFailures = 0;
    let intervalTimer;
    // Self-scheduling cadence instead of a fixed interval: a backend that is
    // down must not be hammered at 5s forever. Success keeps the 5s cadence;
    // failures back off exponentially to a 60s ceiling and reset on the first
    // healthy response. Manual refresh() and visibility-triggered polls are
    // unaffected — they are user-signal-driven, not cadence-driven.
    const POLL_BASE_MS = 5000;
    const POLL_MAX_MS = 60000;
    // The poller is inert when permanently stopped or bfcache-suspended —
    // one predicate keeps every gate site at a single branch (complexity
    // budget) and reads as the lifecycle semantic it is.
    const inert = () => stopped || suspended;
    const scheduleNext = () => {
        if (inert()) return;
        // Re-arm exactly one timer: manual refresh() calls re-anchor the
        // cadence, and without clearing, each would spawn a parallel chain.
        clearTimeout(intervalTimer);
        const delay = consecutiveFailures === 0
            ? POLL_BASE_MS
            : Math.min(POLL_BASE_MS * 2 ** consecutiveFailures, POLL_MAX_MS);
        intervalTimer = setTimeout(() => {
            if (document.visibilityState !== 'hidden') void runPoller();
            else scheduleNext();
        }, delay);
    };
    const onVisibilityChange = () => {
        if (document.visibilityState === 'visible') void runPoller();
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    const stop = () => {
        stopped = true;
        clearTimeout(intervalTimer);
        controller?.abort();
        document.removeEventListener('visibilitychange', onVisibilityChange);
        globalThis.removeEventListener('pagehide', suspend);
        globalThis.removeEventListener('pageshow', resumeIfPersisted);
    };
    // bfcache contract (round-15 REALTIME-F1): pagehide freezes the page into
    // the browser's page cache on Safari/modern Chrome — it is not a death.
    // Latching the permanent stopped flag there made every Back-navigation
    // restore a frozen pre-navigation dashboard forever: no cadence, no
    // hints, no error. Suspend releases the timer and the in-flight fetch
    // (the resources a frozen page must not hold) while staying resumable;
    // the visibility listener survives because it is exactly what a resumed
    // page needs and a frozen page never fires it.
    const suspend = () => {
        if (stopped) return;
        suspended = true;
        clearTimeout(intervalTimer);
        controller?.abort();
    };
    const resumeIfPersisted = (event) => {
        if (!event.persisted || stopped || !suspended) return;
        suspended = false;
        void runPoller();
    };
    globalThis.addEventListener('pagehide', suspend);
    globalThis.addEventListener('pageshow', resumeIfPersisted);

    async function runPoller() {
        if (inert()) return;
        if (activePoll) {
            pending = true;
            return;
        }
        activePoll = true;
        pending = false;
        controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 15000);
        let succeeded = false;
        try {
            const res = await fetch(`/api/documents/status/${_statusPollQuery()}`, { signal: controller.signal });
            const data = await _adjudicatePollResponse(res);
            // Session-expired, skipped, and malformed outcomes all degrade to
            // the same early return — the helper owns their distinctions.
            if (!data) return;
            updateDashboardStats(data.stats);
            if (stopped) return;
            updateDocumentsTable(data.documents, data.documents_complete === true, data.dashboard_document_ids);
            updateDocumentDetailScreen(data);
            succeeded = true;
        } catch (err) {
            if (err?.name !== 'AbortError' && !err?.message?.includes('abort')) {
                console.error('[Poller] Fetch error:', err);
            }
        } finally {
            clearTimeout(timeout);
            activePoll = false;
            consecutiveFailures = succeeded ? 0 : consecutiveFailures + 1;
            scheduleNext();
            if (pending && !inert()) void runPoller();
        }
    }
    void runPoller();
    return { refresh: runPoller, stop };
}

// Round-17 F-AUT-6 extraction: poll-response adjudication in one place.
// Before this decomposition existed, a dead session froze the dashboard
// forever — a 401 fell into the generic skip, and a redirect-followed login
// page threw inside res.json() with the same silence. Rows looked live
// while nothing updated. Returns the parsed payload, 'session-expired',
// 'skip', or null for malformed-but-not-auth shapes.
async function _adjudicatePollResponse(res) {
    if (res.status === 401 || res.status === 403) {
        notifySessionExpired();
        return null;
    }
    if (!res.ok) {
        console.warn(`[Poller] Status endpoint returned HTTP ${res.status}. Skipping update.`);
        return null;
    }
    try {
        return await res.json();
    } catch (parseErr) {
        // A redirect-followed login page is success-shaped HTML — the parse
        // failure is the session-expiry signature.
        if (res.redirected) {
            notifySessionExpired();
            return null;
        }
        throw parseErr;
    }
}

/**
 * Supabase Realtime Subscription Integration.
 * Upgrades background polling to instant, native WebSockets when credentials are configured.
 */
function initializeSupabaseRealtime() {
    if (!document.querySelector('.files-panel, .timeline-container')) return;
    // Poll even with a healthy socket: broadcasts are hints, not durable delivery.
    const poller = initializeStatusPoller();
    const supabaseUrl = document.body.dataset.supabaseUrl;
    const supabaseKey = document.body.dataset.supabaseKey;

    if (!supabaseUrl || !supabaseKey || typeof supabase === 'undefined') {
        console.debug("[Realtime] Realtime websocket channel unavailable. Falling back to background AJAX polling.");
        return poller;
    }

    console.debug("[Realtime] Upgrading to Supabase Realtime WebSockets...");
    try {
        const client = supabase.createClient(supabaseUrl, supabaseKey);

    // Gap D-7: Subscribe to broadcast events. The backend scopes topics per
    // owner because the channel is public; the shared topic carries only
    // unowned public-corpus documents. The owner token arrives as an opaque
    // server-derived digest (round-11 F1) — the raw subject-UUID never
    // appears in topic names, so knowing a victim's identity no longer
    // reveals their activity-timing channel.
    const ownerTopicToken = document.body.dataset.realtimeOwnerTopic || '';
    const topics = ['document-updates:shared'];
    if (ownerTopicToken && ownerTopicToken !== 'shared') topics.unshift(`document-updates:${ownerTopicToken}`);
    let channels = [];
    let channelsLive = false;
    const subscribeChannels = () => {
        channels = topics.map((topic) =>
            client
                .channel(topic)
                .on(
                    'broadcast',
                    { event: 'status-changed' },
                    () => {
                        console.debug('[Realtime] Received document update broadcast event');
                        // Payloads are intentionally content-free hints. Tenancy is
                        // represented by the subscribed topic, so every received hint
                        // is already scoped to this viewer or the shared public corpus.
                        void poller.refresh();
                    }
                )
                .subscribe((status) => {
                    console.debug('[Realtime] Subscription status:', status);
                    if (status === 'SUBSCRIBED') void poller.refresh();
                })
        );
        channelsLive = true;
    };
    subscribeChannels();
    globalThis.addEventListener('pagehide', () => {
        for (const ch of channels) {
            try {
                void client.removeChannel(ch);
            } catch (teardownErr) {
                console.debug('[Realtime] Teardown error on pagehide:', teardownErr);
            }
        }
        channelsLive = false;
    });
        globalThis.addEventListener('pageshow', (event) => {
            // bfcache restore (round-15 REALTIME-F1): the poller resumes its
            // own cadence — the refresh this handler used to fire was dead
            // code against the permanently-stopped poller and is now redundant
            // — but the realtime channels torn down on pagehide do NOT come
            // back by themselves, and half a freshness contract (cadence
            // without hints) is exactly the degradation the freeze hid.
            if (event.persisted && !channelsLive) {
                subscribeChannels();
            }
        });
    } catch (err) {
        console.warn('[Realtime] Subscription unavailable; polling remains active.', err);
    }
    return poller;
}

/**
 * Shared DOM Update Helpers for Polling and Realtime Channels.
 */

function _updateTokenMetricCard(stats) {
    const tokenContainer = document.querySelector('.metrics-row .metric-card:nth-child(4)');
    if (tokenContainer) {
        const tokenValue = tokenContainer.querySelector('.token-value-text');
        if (tokenValue) tokenValue.textContent = formatCompact(stats.total_tokens);
        const tokenSub = tokenContainer.querySelector('.token-sub-text');
        if (tokenSub) {
            tokenSub.innerHTML = `In: ${formatCompact(stats.prompt_tokens)}<br>Out: ${formatCompact(stats.candidates_tokens)}`;
        }
    }
    if (tokensChartInstance && stats.total_tokens > 0) {
        if (tokensChartInstance._kordaPlaceholder) {
            tokensChartInstance.data.labels = ['Input Prompt', 'Output Reason'];
            tokensChartInstance.data.datasets[0].backgroundColor = ['#6366f1', '#a855f7'];
            tokensChartInstance._kordaPlaceholder = false;
        }
        const promptTokens = Number(stats.prompt_tokens) || 0;
        const candidatesTokens = Number(stats.candidates_tokens) || 0;
        tokensChartInstance.data.datasets[0].data = [promptTokens, candidatesTokens];
        tokensChartInstance.update();
    }
}

function _updateBudgetCard(stats) {
    const spendVal = document.querySelector('.metrics-row .metric-card:first-child .metric-value');
    if (spendVal) spendVal.textContent = stats.formatted_monthly_spent ?? '';

    const budgetSub = document.querySelector('.metrics-row .metric-card:first-child .metric-sub');
    if (!budgetSub) return;
    const pct = Math.min(100, Math.max(0, Number(stats.percent_spent) || 0));
    const fillBar = budgetSub.querySelector('.budget-bar-fill');
    if (fillBar) fillBar.style.width = `${pct}%`;
    const progressBar = budgetSub.querySelector('[role="progressbar"], progress');
    if (progressBar) {
        progressBar.setAttribute('aria-valuenow', String(pct));
        if (progressBar.tagName === 'PROGRESS') progressBar.value = pct;
    }
    const spendNote = document.querySelector('.metrics-row .metric-card:first-child .spend-incomplete-note');
    if (spendNote) spendNote.hidden = !stats.spend_read_incomplete;
}

function updateDashboardStats(stats) {
    if (!stats) return;

    _updateBudgetCard(stats);

    const pagesVal = document.querySelector('.metrics-row .metric-card:nth-child(2) .metric-value');
    if (pagesVal) pagesVal.textContent = stats.total_pages ?? 0;

    const activeCount = document.getElementById('active-tasks-count');
    if (activeCount) {
        activeCount.textContent =
            (Number(stats.PENDING) || 0) + (Number(stats.EXTRACTING) || 0) +
            (Number(stats.REFINING) || 0) + (Number(stats.EMBEDDING) || 0);
    }

    _updateTokenMetricCard(stats);

    _syncBillingBanner(stats);
}

function _syncBillingBanner(stats) {
    const billingAlert = document.querySelector('.billing-cap-alert') || document.querySelector('.alert-error');
    const isBillingBanner = billingAlert?.textContent.includes('Monthly API Billing Cap Triggered');
    if (isBillingBanner) {
        if (!stats.budget_exceeded) billingAlert.remove();
        return;
    }
    if (!stats.budget_exceeded || globalThis._reloadTriggered) return;
    // The reload re-renders the server-side billing banner, but it must
    // never fire while the editor form exists: a hard reload silently
    // discards unsaved refined_markdown edits (the terminal-state reload
    // is guarded the same way). The banner renders naturally on the
    // user's next navigation.
    if (document.getElementById('editor-form')) return;
    globalThis._reloadTriggered = true;
    globalThis.location.reload();
}


// Round-17 DASHPOLL-F4 vocabulary: the processing-boundary crossing that
// forces a row reload. Terminal entry was always covered; a terminal→in-flight
// transition (retry/restart issued from another tab or device) must reload too
// or the row shows the new badge with the terminal action set — no cancel
// affordance on a processing document.
const POLL_IN_FLIGHT_STATUSES = new Set(['PENDING', 'EXTRACTING', 'REFINING', 'EMBEDDING']);

function _crossesActionBoundary(previousStatus, nextStatus) {
    if (!previousStatus || previousStatus === nextStatus) return false;
    if (nextStatus === 'COMPLETED' || nextStatus === 'FAILED') return true;
    return POLL_IN_FLIGHT_STATUSES.has(nextStatus) && !POLL_IN_FLIGHT_STATUSES.has(previousStatus);
}

function _indexRowsByDocId(tbody) {
    // Round-17 DASHPOLL-F1: the per-doc scan cost the pass rows×docs
    // comparisons — a 2,000-document corpus against 501 rendered rows burned
    // over a million dataset reads every five seconds, plus a second full
    // anchor pass per unmatched doc. The identity map is built once per
    // poll; the fallback legs below stay per-doc because they only execute
    // for rows the primary index cannot resolve.
    const index = new Map();
    for (const row of tbody.querySelectorAll('tr[data-doc-id]')) {
        if (row.dataset.docId) index.set(row.dataset.docId, row);
    }
    return index;
}

function _findTableRowForDoc(tbody, doc, rowIndex) {
    // Iterate rows instead of building attribute selectors: doc.id is
    // server/poll-supplied and CSS.escape() targets identifiers, not string
    // literals — a malformed id could throw and abort the whole update pass
    // (AUD-273).
    const docIdStr = String(doc.id);
    if (rowIndex) {
        const hit = rowIndex.get(docIdStr);
        if (hit) return hit;
    } else {
        for (const row of tbody.querySelectorAll('tr[data-doc-id]')) {
            if (row.dataset.docId === docIdStr) return row;
        }
    }

    const chk = document.getElementById(`chk-doc-${docIdStr}`);
    if (chk) return chk.closest('tr');

    const hrefKey = doc.uuid ? `/document/${doc.uuid}/` : `/document/${doc.id}/`;
    for (const link of tbody.querySelectorAll('a[href]')) {
        if (link.getAttribute('href')?.includes(hrefKey)) return link.closest('tr');
    }
    return null;
}

function updateDocumentsTable(documents, complete = false, visibleIds = []) {
    if (!documents) return;
    const tbody = document.querySelector('.files-panel table tbody');
    if (!tbody) return;

    let newVisibleDocument = false;
    const rowIndex = _indexRowsByDocId(tbody);
    documents.forEach(doc => {
        const row = _findTableRowForDoc(tbody, doc, rowIndex);
        if (!row) {
            // Render new documents through the server template, including actions.
            // Round-17 DASHPOLL-F7 correction: the `complete` conjunction was
            // inert while the poll read unbounded (completeness was structural)
            // and became actively wrong once the poll bounded to the probe
            // window — window membership, not completeness, is the correct
            // new-document test: visible_ids is the exact set of ids the
            // render window would contain NOW, so an id inside it belongs in
            // the visible table regardless of whether rows exist beyond the
            // window. Ordering is created_at DESC: anything genuinely new
            // prepends and is always in-window. `complete` remains the correct
            // gate ONLY for pruning, where absence is ambiguous under capping.
            if (visibleIds.includes(String(doc.id))) newVisibleDocument = true;
            return;
        }

        const previousStatus = row.dataset.status;
        row.dataset.docId = doc.id;
        row.dataset.status = doc.status;

        if (_crossesActionBoundary(previousStatus, doc.status)) {
            // A background transition hard-reloads the page to refresh the
            // row's available actions — preserve filter text and checkbox
            // selections first or the user's export/RAG scoping work is
            // silently destroyed (recurring on busy pipelines). Round-17
            // DASHPOLL-F3: this path bypassed the once-per-page latch every
            // sibling reload honors — a batch completing in one poll window
            // fired redundant reloads in a single tick.
            if (!globalThis._reloadTriggered) {
                globalThis._reloadTriggered = true;
                _preservelibraryStateAcrossReload();
                globalThis.location.reload();
            }
            return;
        }

        const badgeTd = row.querySelector('td:nth-child(5)');
        if (badgeTd) {
            badgeTd.innerHTML = getStatusBadgeHTML(doc.status, doc.status_display);
        }

        const costTd = row.querySelector('td:nth-child(4)');
        if (costTd) {
            const costVal = costTd.querySelector('div');
            if (costVal) costVal.textContent = doc.formatted_cost ?? '';
            const costSub = costTd.querySelector('.doc-cost-sub');
            if (costSub && doc.input_tokens !== undefined && doc.output_tokens !== undefined) {
                costSub.textContent = `In: ${formatCompact(doc.input_tokens)} / Out: ${formatCompact(doc.output_tokens)}`;
            }
        }
    });

    // BUG-06: Prune rows for documents no longer returned by the status API.
    if (newVisibleDocument && !globalThis._reloadTriggered) {
        globalThis._reloadTriggered = true;
        _preservelibraryStateAcrossReload();
        globalThis.location.reload();
    }
    // Previously, deleted documents stayed visible until a hard page reload.
    const activeIds = new Set(documents.map(d => String(d.id)));
    const allRows = complete ? tbody.querySelectorAll('tr[data-doc-id]') : [];
    allRows.forEach(row => {
        if (!activeIds.has(String(row.dataset.docId))) {
            row.style.transition = 'opacity 0.3s ease';
            row.style.opacity = '0';
            setTimeout(() => {
                if (row.parentNode) row.remove();
                // A pruned row takes its checkbox out of the DOM with it, so
                // the selection affordance must resync here — deferred, not
                // synchronously, because the faded row still counts until the
                // removal above lands. applyLibraryFilter cannot cover this:
                // it only runs on the non-empty-filter path and even there it
                // executes before the deferred removal.
                toggleExportFooter();
                // The poll path owes the same empty-state guarantee as the
                // explicit-delete path: when the pruned row was the LAST one
                // (deleted from another tab or window), the table otherwise
                // silently blanks instead of rendering the empty library.
                const remaining = document.querySelectorAll(
                    '.files-panel table tbody tr[data-doc-id]'
                );
                if (remaining.length === 0) globalThis.location.reload();
            }, 300);
        }
    });

    if (typeof lucide !== 'undefined') {
        lucide.createIcons();
    }

    const filterInput = document.getElementById('table-filter');
    if (filterInput && filterInput.value.trim() !== '') {
        applyLibraryFilter(filterInput.value);
    }
}

function _updateDetailMetaFields(currentDoc, currentStatus) {
    const detailCost = document.getElementById('detail-cost');
    if (detailCost) detailCost.textContent = currentDoc.formatted_cost ?? '';

    // Editable-state guard: on a completed/refined document the template renders
    // the editor-form's language/author INPUTS inside these containers. A
    // textContent/innerHTML assignment here would destroy the input element on
    // the first poll — wiping unsaved edits mid-typing and silently dropping
    // the fields from editor-form submission. Post-completion the server values
    // are stable (they change only through the user's own save, which reloads),
    // so a poll that finds an input has nothing of value to write anyway.
    const detailLang = document.getElementById('detail-lang');
    if (detailLang && !detailLang.querySelector('input')) {
        if (currentStatus === 'FAILED') detailLang.innerHTML = '<span class="text-danger">Failed</span>';
        else if (currentStatus === 'PENDING') detailLang.innerHTML = '<span class="text-muted">Queued...</span>';
        else if (currentDoc.language === 'Unknown') detailLang.innerHTML = '<span class="detecting-pulse"><i data-lucide="loader" class="spinner ic-12"></i> Detecting...</span>';
        else detailLang.textContent = currentDoc.language;
    }

    const detailAuthor = document.getElementById('detail-author');
    if (detailAuthor && !detailAuthor.querySelector('input')) {
        if (currentStatus === 'FAILED') detailAuthor.innerHTML = '<span class="text-danger">Failed</span>';
        else if (currentStatus === 'PENDING') detailAuthor.innerHTML = '<span class="text-muted">Queued...</span>';
        else if (currentDoc.author === 'Unknown') detailAuthor.innerHTML = '<span class="detecting-pulse"><i data-lucide="loader" class="spinner ic-12"></i> Detecting...</span>';
        else detailAuthor.textContent = currentDoc.author;
    }
}

/**
 * Persistent, non-dismissible deletion notice for the detail page. Renders
 * through the shared alert-card visual language but deliberately omits the
 * close button and never attaches the auto-dismiss wiring: the notice must
 * survive for the life of the page because the mutation controls it explains
 * stay disabled. Idempotent — the poller re-delivers the same deletion truth
 * every cycle.
 */
function _showDocumentRemovedNotice() {
    if (document.getElementById('document-removed-notice')) return;
    const container = getOrCreateAlertContainer();
    const card = document.createElement('div');
    card.className = 'alert-card alert-error';
    card.id = 'document-removed-notice';
    card.setAttribute('role', 'alert');
    card.innerHTML = `
        <i data-lucide="alert-triangle"></i>
        <span class="alert-msg-span"></span>
    `;
    // Round-15 REALTIME-F3: absence from the complete visibility snapshot is
    // scope truth, not deletion truth. For the owner the cases coincide —
    // owners always see their own rows, so absence really is deletion. For a
    // shared viewer absence also covers the owner unpublishing the document,
    // and calling that "deleted" was a factually wrong, irreversible-looking
    // alarm. Mutation controls render only for owners, so their presence is
    // the ownership evidence the honest message keys on.
    const isOwner = Boolean(document.querySelector('.btn-retry-doc, .btn-delete-doc, #editor-form'));
    card.querySelector('.alert-msg-span').textContent = isOwner
        ? 'This document was deleted — it no longer exists in the workspace. Save, restart, and delete actions are disabled; copy any unsaved edits somewhere safe before leaving this page.'
        : 'This document is no longer visible to you — it was deleted or its owner stopped sharing it. Copy any notes you need before leaving this page.';
    container.appendChild(card);
    if (typeof lucide !== 'undefined' && lucide.createIcons) {
        lucide.createIcons();
    }
}

/**
 * Close every mutation commit-path on the detail page once the document is
 * known to be deleted: saving would 404 mid-edit, and retry/cancel/delete
 * have no row to act on. The editor textarea itself stays fully editable so
 * the user can still select and copy unsaved work out — only the commit
 * buttons close, and nothing is reloaded or navigated away.
 */
function _disableDetailMutationControls() {
    document.querySelectorAll(
        '.btn-save-curation, .btn-retry-doc, .btn-cancel-doc, #delete-document-form button[type="submit"]'
    ).forEach(btn => {
        btn.disabled = true;
        btn.setAttribute('aria-disabled', 'true');
    });
    // Disabling the button does not close the keyboard path — Ctrl+S calls
    // editor-form.requestSubmit() without consulting button state, and the
    // missing-document handler then redirects away despite the deletion
    // notice. Mark the form so the editor script can refuse the submission
    // while keeping the textarea available for copying unsaved work.
    const editorForm = document.getElementById('editor-form');
    if (editorForm) editorForm.dataset.deletionConfirmed = 'true';
}

/**
 * Adjudicates an absent current document against the snapshot's completeness
 * contract. The status API is a complete user-scoped snapshot where absence
 * implies deletion — but only when the response declares completeness. A
 * capped/partial snapshot is not authoritative, so absence there must stay
 * a silent no-op rather than a false deletion alarm.
 */
function _handleAbsentDetailDocument(data) {
    if (data.documents_complete === true) {
        _showDocumentRemovedNotice();
        _disableDetailMutationControls();
    }
}

function _syncPolledFailureBanner(currentStatus, hasEditorForm) {
    // Round-15 REALTIME-F2: the terminal-state reload is deliberately
    // suppressed whenever the editor form is present — reloading would
    // discard unsaved refined_markdown. Pre-fix that suppression was the
    // entire failure surface: the timeline reverted to all-pending, the
    // failure board never rendered, and nothing told the user a retry was
    // needed. This banner is the non-destructive surface: persistent (error
    // alerts never auto-dismiss per the alert contract), idempotent across
    // polls, and cleared the moment the status recovers.
    const existing = document.getElementById('polled-failure-banner');
    if (currentStatus !== 'FAILED' || !hasEditorForm) {
        existing?.remove();
        return;
    }
    if (existing) return;
    const banner = document.createElement('div');
    banner.id = 'polled-failure-banner';
    banner.className = 'glass-card failed-pipeline-card polled-failure-banner';
    banner.setAttribute('role', 'alert');
    const message = document.createElement('p');
    message.textContent = 'Processing failed for this document. Your edits are safe — save any unsaved work, then reload to review the error details and retry options.';
    const reloadBtn = document.createElement('button');
    reloadBtn.type = 'button';
    reloadBtn.className = 'btn-secondary';
    reloadBtn.textContent = 'Reload for details';
    reloadBtn.addEventListener('click', () => {
        if (!globalThis._reloadTriggered && typeof globalThis.location?.reload === 'function') {
            globalThis._reloadTriggered = true;
            globalThis.location.reload();
        }
    });
    banner.appendChild(message);
    banner.appendChild(reloadBtn);
    const anchorEl = document.getElementById('editor-form');
    anchorEl.parentNode.insertBefore(banner, anchorEl);
}

function updateDocumentDetailScreen(data) {
    const detailTimelineContainer = document.querySelector('.timeline-container');
    if (!detailTimelineContainer) return;

    const match = /\/document\/([^/]+)\//.exec(globalThis.location.pathname);
    if (!match) return;

    const targetId = match[1];
    const currentDoc = data.documents.find(d => String(d.uuid) === targetId || String(d.id) === targetId);
    if (!currentDoc) {
        _handleAbsentDetailDocument(data);
        return;
    }

    _updateDetailMetaFields(currentDoc, currentDoc.status);

    const currentStatus = currentDoc.status;

    // Keep the retry/restart buttons' rendered status snapshot synchronized
    // with the polled truth. The terminal-state reload below is suppressed
    // whenever the editor form is present (reloading would discard unsaved
    // edits), so without this sync a page rendered mid-re-embed keeps
    // data-status="PENDING" after completion — and the restart confirmation
    // that protects manual edits keys off exactly that attribute. Updating
    // the dataset is non-disruptive: no reload, no editor state loss.
    document.querySelectorAll('.btn-retry-doc').forEach((btn) => {
        btn.dataset.status = currentStatus;
    });


    // Update active timeline steps
    const steps = detailTimelineContainer.querySelectorAll('.timeline-step');
    if (steps.length >= 4) {
        // Step 2: OCR
        updateTimelineStep(steps[1], ['EXTRACTING'].includes(currentStatus), ['REFINING', 'EMBEDDING', 'COMPLETED'].includes(currentStatus));
        // Step 3: Reasoning
        updateTimelineStep(steps[2], ['REFINING'].includes(currentStatus), ['EMBEDDING', 'COMPLETED'].includes(currentStatus));
        // Step 4: Embedding
        updateTimelineStep(steps[3], ['EMBEDDING'].includes(currentStatus), ['COMPLETED'].includes(currentStatus));
    }

    // Check if finished or failed. If so, reload once to render the rich SFT Q&A + Markdown textareas or the failure board
    const isCurrentlyProcessing = ['PENDING', 'EXTRACTING', 'REFINING', 'EMBEDDING'].includes(currentStatus);
    const hasEditorForm = document.getElementById('editor-form');
    const hasFailureBoard = document.querySelector('.timeline-step.failed')
        || document.querySelector('[data-doc-status="FAILED"]')
        || document.querySelector('.failed-pipeline-card');

    // Both terminal legs exclude the editor form: the template renders the
    // editor whenever refined_markdown is truthy — including for FAILED docs,
    // where the failure board is then absent — so without the exclusion the
    // reload fires mid-edit and discards unsaved refined_markdown changes,
    // the exact loss the COMPLETED leg already guards against.
    const shouldReloadForTerminalState = !isCurrentlyProcessing
        && !hasEditorForm
        && ((currentStatus === 'COMPLETED')
            || (currentStatus === 'FAILED' && !hasFailureBoard));

    _syncPolledFailureBanner(currentStatus, hasEditorForm);

    if (shouldReloadForTerminalState) {
        if (globalThis._reloadTriggered) return;
        globalThis._reloadTriggered = true;
        if (typeof globalThis.location?.reload === 'function') {
            globalThis.location.reload();
        }
    }
}

function _renderTimelineStepNode(stepEl, node, state) {
    if (!node) return;
    const icons = {
        completed: '<i data-lucide="check" class="ic-14"></i>',
        active: '<i data-lucide="loader" class="spinner ic-14"></i>'
    };
    if (icons[state]) {
        node.innerHTML = icons[state];
        return;
    }
    const labelText = stepEl.querySelector('.step-label')?.textContent || '';
    const matchingStep = [['Reasoning', '3'], ['Vector', '4']].find(([label]) => labelText.includes(label));
    node.textContent = matchingStep?.[1] || '2';
}

function updateTimelineStep(stepEl, isActive, isCompleted) {
    let state = 'pending';
    if (isCompleted) state = 'completed';
    else if (isActive) state = 'active';
    stepEl.classList.remove('active', 'completed');
    stepEl.removeAttribute('aria-current');
    if (state !== 'pending') stepEl.classList.add(state);
    if (state === 'active') stepEl.setAttribute('aria-current', 'step');
    _renderTimelineStepNode(stepEl, stepEl.querySelector('.step-node'), state);
    if (typeof lucide !== 'undefined') {
        lucide.createIcons();
    }
}


function getStatusBadgeHTML(status, display) {
    const label = document.createElement('span');
    label.textContent = String(display ?? '');
    const safeDisplay = label.innerHTML;
    if (status === 'COMPLETED') {
        return `<span class="badge badge-completed"><i data-lucide="check-circle-2" class="ic-12"></i> ${safeDisplay}</span>`;
    }
    if (status === 'FAILED') {
        return `<span class="badge badge-failed"><i data-lucide="x-circle" class="ic-12"></i> Failed</span>`;
    }
    if (status === 'PENDING') {
        return `<span class="badge badge-pending"><i data-lucide="clock" class="ic-12"></i> ${safeDisplay}</span>`;
    }
    // Processing status (EXTRACTING, REFINING, EMBEDDING)
    return `<span class="badge badge-processing"><i data-lucide="loader" class="spinner ic-12"></i> ${safeDisplay}</span>`;
}


/**
 * Returns HTML safe for innerHTML insertion: the server's nh3-sanitized
 * answer_html when present, otherwise the plain answer entity-encoded via
 * the DOM text-node roundtrip (same idiom as getStatusBadgeHTML).
 * @param {object} data - Parsed /rag-search/ JSON response.
 * @returns {string} Sanitized or entity-encoded HTML.
 */
function getRagAnswerHtml(data) {
    const serverHtml = data?.answer_html;
    if (typeof serverHtml === 'string' && serverHtml) {
        return serverHtml;
    }
    const tn = document.createTextNode(String(data?.answer || ''));
    const div = document.createElement('div');
    div.appendChild(tn);
    return div.innerHTML;
}


function _setButtonLoading(btn, isLoading) {
    const icon = btn?.querySelector?.('[data-lucide]') || btn?.querySelector?.('i');
    if (icon) {
        if (isLoading) {
            icon.classList.add('spinner');
        } else {
            icon.classList.remove('spinner');
        }
    }
    if (btn) {
        btn.disabled = isLoading;
    }
}

function _preservelibraryStateAcrossReload() {
    // The status-transition reload is unavoidable (row actions differ per
    // terminal state), but losing the user's filter text and checkbox
    // selections is not. sessionStorage survives exactly the reload and no
    // longer — no stale state haunts later visits.
    try {
        const filterInput = document.getElementById('table-filter');
        const checked = [...document.querySelectorAll('.doc-selector:checked')].map(cb => cb.value);
        sessionStorage.setItem('libraryReloadState', JSON.stringify({
            filter: filterInput ? filterInput.value : '',
            checked,
        }));
    } catch {
        // Storage unavailable (private mode quota) — the reload still works,
        // just without state restoration.
    }
}

function _restoreLibraryStateAfterReload() {
    let state = null;
    try {
        const raw = sessionStorage.getItem('libraryReloadState');
        if (raw) {
            sessionStorage.removeItem('libraryReloadState');
            state = JSON.parse(raw);
        }
    } catch {
        return;
    }
    if (!state) return;
    const filterInput = document.getElementById('table-filter');
    if (filterInput && state.filter) {
        filterInput.value = state.filter;
        filterInput.dispatchEvent(new Event('input'));
    }
    if (Array.isArray(state.checked)) {
        for (const cb of document.querySelectorAll('.doc-selector')) {
            if (state.checked.includes(cb.value)) {
                cb.checked = true;
                cb.dispatchEvent(new Event('change'));
            }
        }
    }
}

function _removeDeletedRow(btn) {
    const row = btn.closest('tr');
    if (!row) {
        globalThis.location.reload();
        return;
    }
    row.style.transition = 'opacity 0.25s ease';
    row.style.opacity = '0';
    setTimeout(() => {
        if (row.parentNode) row.remove();
        toggleExportFooter();
        const remaining = document.querySelectorAll(
            '.files-panel table tbody tr[data-doc-id]'
        );
        if (remaining.length === 0) globalThis.location.reload();
    }, 250);
}

async function _postDocumentAction(docId, endpointSuffix) {
    if (typeof fetch !== 'function') {
        // Never fabricate success: the delete continuation removes the row
        // from the UI, and a fabricated ok would erase it with zero
        // server-side mutation — an irreconcilable optimistic lie.
        throw new TypeError('This browser cannot perform document actions (fetch unavailable).');
    }
    if (!/^[0-9a-zA-Z_-]{1,64}$/.test(String(docId))) {
        throw new Error('Invalid document identifier.');
    }
    const csrfTokenEl = document.querySelector('[name=csrfmiddlewaretoken]');
    const csrfToken = csrfTokenEl ? csrfTokenEl.value : '';
    // The retry/cancel/delete mutation must stay stall-bounded like every
    // other control: a hung connection would otherwise pin the row's button
    // in its loading state until the browser-level TCP timeout with no
    // visible error. The body is consumed inside the timeout window.
    return fetchJsonWithTimeout(`/document/${docId}/${endpointSuffix}/`, {
        method: 'POST',
        headers: {
            'X-CSRFToken': csrfToken,
            'X-Requested-With': 'XMLHttpRequest',
            'Accept': 'application/json'
        }
    });
}

async function _processDocumentActionResponse(btn, response, data, endpointSuffix, defaultErrorMsg) {
    if (!response.ok) {
        throw new Error(data?.error || data?.message || defaultErrorMsg);
    }
    // Round-17 F-AUT-3: a dead session funnels here as ok+null-data — the
    // pre-fix fall-through showed the generic failure copy, misattributing an
    // auth problem to the document action. The envelope guard already
    // prevents false success; this makes the failure honest.
    if (isSessionExpiryResponse(response, data)) {
        // The persistent session notification is the surfacing — a second
        // action-level alert over it would be noise.
        notifySessionExpired();
        _releaseDocumentActionButton(btn);
        return;
    }
    if (data?.status === 'success') {
        if (endpointSuffix === 'delete') {
            _removeDeletedRow(btn);
        } else {
            // Retry/requeue keeps the row: preserve the user's library filter
            // and checkbox selection across the reload exactly as the poller's
            // transition reload does — silently dropping them loses work.
            _preservelibraryStateAcrossReload();
            globalThis.location.reload();
        }
    } else if (data?.status === 'noop') {
        // A terminal state won the race (e.g. cancel after completion): the
        // document is fine, so refresh instead of surfacing an error.
        _preservelibraryStateAcrossReload();
        globalThis.location.reload();
    } else {
        _resetDocumentActionControl(btn, data, defaultErrorMsg);
    }
}

function _releaseDocumentActionButton(btn) {
    delete btn.dataset.loading;
    _setButtonLoading(btn, false);
}

function _resetDocumentActionControl(btn, data, defaultErrorMsg) {
    showClientSideAlert(data?.message || data?.error || defaultErrorMsg);
    _releaseDocumentActionButton(btn);
}

/**
 * Helper to bind document state modifying actions (retry, cancel, delete).
 */
function _handleDocumentStateAction({ buttonClass, confirmMsg, endpointSuffix, defaultErrorMsg }) {
    if (!document._initializedDocActions) {
        document._initializedDocActions = new Set();
    }
    if (document._initializedDocActions.has(buttonClass)) {
        return;
    }
    document._initializedDocActions.add(buttonClass);

    document.addEventListener('click', async (event) => {
        const btn = event.target.closest(buttonClass);
        if (!btn) return;
        if (btn.disabled || btn.dataset.loading === 'true') return;

        event.preventDefault();
        const docId = btn.dataset.docId;
        if (!docId) return;

        const resolvedConfirmMsg = typeof confirmMsg === 'function' ? confirmMsg(btn) : confirmMsg;
        if (resolvedConfirmMsg && !confirm(resolvedConfirmMsg)) {
            return;
        }

        btn.dataset.loading = 'true';
        _setButtonLoading(btn, true);

        try {
            const { response, data } = await _postDocumentAction(docId, endpointSuffix);
            await _processDocumentActionResponse(btn, response, data, endpointSuffix, defaultErrorMsg);
        } catch (err) {
            console.error('Error executing document action:', err);
            showClientSideAlert(err.message || defaultErrorMsg);
            delete btn.dataset.loading;
            _setButtonLoading(btn, false);
        }
    });

    globalThis.addEventListener('pageshow', (event) => {
        if (event.persisted) {
            document.querySelectorAll(buttonClass).forEach(b => {
                delete b.dataset.loading;
                _setButtonLoading(b, false);
            });
        }
    });
}

/**
 * Handle manual curation retry actions for failed documents.
 */
function initializeRetryActions() {
    _handleDocumentStateAction({
        buttonClass: '.btn-retry-doc',
        // Restarting a COMPLETED document re-runs the full paid extraction
        // pipeline and overwrites its curated content — including any manual
        // refined_markdown edits, which have no undo. Every other destructive
        // action on the surface confirms (delete, cancel, purge, even bulk
        // restart); a completed-row restart must not be the silent exception.
        confirmMsg: (btn) => {
            const host = btn.closest('[data-status]');
            const status = (btn.dataset.status || host?.dataset.status || '').toUpperCase();
            return status === 'COMPLETED'
                ? 'Restarting curation re-runs the full extraction pipeline (provider cost applies) and overwrites the current curated content, including any manual edits. Continue?'
                : '';
        },
        endpointSuffix: 'retry',
        defaultErrorMsg: 'Failed to re-enqueue document.'
    });
}

/**
 * Handle manual cancellation / stopping of in-flight or stuck curation tasks.
 */
function initializeCancelActions() {
    _handleDocumentStateAction({
        buttonClass: '.btn-cancel-doc',
        confirmMsg: 'Are you sure you want to stop processing this document?',
        endpointSuffix: 'cancel',
        defaultErrorMsg: 'Failed to stop document processing.'
    });
}

/**
 * Handle single document deletion from the dashboard actions column.
 */
function initializeDeleteActions() {
    _handleDocumentStateAction({
        buttonClass: '.btn-delete-doc',
        confirmMsg: 'Are you sure you want to delete this document? This cannot be undone.',
        endpointSuffix: 'delete',
        defaultErrorMsg: 'Failed to delete document.'
    });
}



/**
 * Renders UTC datetimes in the user's browser timezone. The semantic datetime
 * attribute is the primary source; data-utc keeps compatibility with old markup.
 */
function initializeLocalTimezones() {
    const timeElements = document.querySelectorAll('.local-datetime');
    timeElements.forEach(el => {
        const utcStr = el.dateTime || el.dataset.utc;
        if (!utcStr) return;

        try {
            const date = new Date(utcStr);
            if (Number.isNaN(date.getTime())) return;

            const options = {
                year: 'numeric',
                month: '2-digit',
                day: '2-digit',
                hour: '2-digit',
                minute: '2-digit',
                second: '2-digit',
                hour12: false,
                timeZoneName: 'short'
            };

            el.textContent = new Intl.DateTimeFormat(undefined, options).format(date);
            el.setAttribute('title', `UTC: ${date.toISOString()}`);
        } catch (e) {
            console.error('Timezone conversion failed:', e);
        }
    });
}

function trapFocus(dialog, event) {
    if (event.key !== 'Tab' || !dialog) return;
    const focusables = Array.from(
        dialog.querySelectorAll('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')
    ).filter(el => !el.closest('[hidden]') && globalThis.getComputedStyle(el).display !== 'none' && !el.closest('[style*="display: none"]'));
    if (focusables.length === 0) return;
    const first = focusables[0];
    const last = focusables.at(-1);
    if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
    }
}

if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
        filterUploadFiles,
        formatCompact,
        getStatusBadgeHTML,
        getRagAnswerHtml,
        showClientSideAlert,
        dismissCard,
        initializeAlerts,
        initializeDragAndDrop,
        updateTimelineStep,
        selectAllCheckbox,
        toggleExportFooter,
        applyLibraryFilter,
        initializeLibraryFilter,
        initializeSettingsModal,
        trapFocus,
        cancelResetConfirmation,
        initializeRetryActions,
        initializeCancelActions,
        initializeDeleteActions,
        initializeRAGSearch,
        initializeExportActions,
        initializeLocalTimezones,
        initializePasswordToggles,
        initializeCapsLockDetector,
        initializePasswordMatchFeedback,
        initializeAuditSearch,
        initializeSearchShortcuts,
        setFormSubmitLoadingState,
        initializeFormSubmitSpinners,
        initializeTokensChart,
        _updateTokenMetricCard,
        updateDashboardStats,
        updateDocumentsTable,
        updateDocumentDetailScreen,
        _updateDetailMetaFields,
        initializeSupabaseRealtime,
        initializeDeleteDocumentConfirm,
        wireAlertDismissal,
        isDocCheckboxVisible,
        fetchJsonWithTimeout,
        executeRagFetch,
        ragStreamSupported,
        executeRagStream,
        RagStreamUnavailableError,
        isSessionExpiryResponse,
        notifySessionExpired,
        SESSION_EXPIRY_COPY
    };
}
