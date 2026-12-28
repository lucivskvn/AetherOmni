/**
 * main.js unit tests
 *
 * Tests pure/utility functions from static/js/main.js that don't require
 * a live DOM or network. DOM-dependent initializers (initializeAlerts, etc.)
 * are tested via their side-effects using jsdom.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';

import { stubStalledFetch, stubJsonResponseFetch, stubMidBodyStallFetch, stubNonJsonBodyFetch, stubMidBodyNetworkErrorFetch } from './fetch_stall_helpers.js';

import {
  filterUploadFiles,
  formatCompact,
  getStatusBadgeHTML,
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
  trapFocus,
  initializeDeleteDocumentConfirm,
  isDocCheckboxVisible,
  fetchJsonWithTimeout,
  executeRagFetch,
  ragStreamSupported,
  executeRagStream,
  RagStreamUnavailableError,
  isSessionExpiryResponse,
  notifySessionExpired,
  SESSION_EXPIRY_COPY,
} from '../../static/js/main.js';

// Shared harness: submit one RAG query whose SSE body emits the given
// data payloads in order, then settle one microtask flush.
async function submitRagStream(query, payloads) {
  initializeRAGSearch();
  document.getElementById('rag-query').value = query;
  const encoder = new TextEncoder();
  const stream = new globalThis.ReadableStream({
    start(controller) {
      for (const payload of payloads) {
        controller.enqueue(encoder.encode(`data: ${payload}\n\n`));
      }
      controller.close();
    },
  });
  globalThis.fetch.mockResolvedValueOnce({ ok: true, body: stream });
  document.getElementById('rag-search-form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  await new Promise(resolve => setTimeout(resolve, 0));
}

// Shared harness: fetch stubbed to the given bundle metadata plus a click
// recorder on dynamically created anchors (the download mechanism).
async function clickCompileAndCaptureDownloads(bundleCount) {
  wireCompileButton();
  vi.stubGlobal('fetch', vi.fn().mockImplementation(async () => ({
    ok: true,
    status: 200,
    json: async () => ({ status: 'ok', bundle_count: bundleCount, bundles: [] }),
  })));
  const clicks = [];
  const realCreate = document.createElement.bind(document);
  vi.spyOn(document, 'createElement').mockImplementation((tag) => {
    const el = realCreate(tag);
    if (tag === 'a') {
      el.click = () => clicks.push({ href: el.href, download: el.download });
    }
    return el;
  });

  document.querySelector('.btn-compile-kb').click();
  await new Promise(r => setTimeout(r, 50));
  document.createElement.mockRestore();
  return clicks;
}

describe('Dashboard refresh recovery', () => {
  let poller;
  let subscriptionStatus;
  let broadcast;
  const response = () => ({
    ok: true,
    json: async () => ({ documents: [], documents_complete: true, stats: {} }),
  });

  beforeEach(() => {
    vi.useFakeTimers();
    delete globalThis._reloadTriggered;
    document.body.innerHTML = '<div class="files-panel"><table><tbody></tbody></table></div>';
    document.body.dataset.supabaseUrl = 'https://example.test';
    document.body.dataset.supabaseKey = 'public-placeholder';
    const channel = {
      on: vi.fn((_type, _filter, callback) => { broadcast = callback; return channel; }),
      subscribe: vi.fn(callback => { subscriptionStatus = callback; return channel; }),
    };
    vi.stubGlobal('supabase', {
      createClient: () => ({ channel: () => channel, removeChannel: vi.fn() }),
    });
    vi.stubGlobal('fetch', vi.fn().mockImplementation(async () => response()));
  });

  afterEach(() => {
    poller?.stop();
    globalThis.dispatchEvent(new Event('pagehide'));
    delete document.body.dataset.supabaseUrl;
    delete document.body.dataset.supabaseKey;
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('round-15 REALTIME-F1: bfcache restore resumes polling — pagehide is a suspend, not a death', async () => {
    // Safari/Chrome page-cache restore: the pre-navigation dashboard snapshot
    // frozen forever was the failure — the poller's stopped flag latched
    // permanently on pagehide and pageshow's refresh hit dead code.
    poller = initializeSupabaseRealtime();
    await vi.advanceTimersByTimeAsync(0);
    const callsBefore = fetch.mock.calls.length;
    expect(callsBefore).toBeGreaterThan(0);

    globalThis.dispatchEvent(new Event('pagehide'));
    const pageshow = new Event('pageshow');
    Object.defineProperty(pageshow, 'persisted', { value: true });
    globalThis.dispatchEvent(pageshow);
    await vi.advanceTimersByTimeAsync(0);
    expect(fetch.mock.calls.length).toBeGreaterThan(callsBefore);

    // And the cadence itself must be alive — not just the immediate resume ping.
    const afterResume = fetch.mock.calls.length;
    await vi.advanceTimersByTimeAsync(30000);
    expect(fetch.mock.calls.length).toBeGreaterThan(afterResume);
  });

  // Shared subscription-counting harness for the bfcache pins: a fresh
  // channel object per subscription with every subscribe callback captured.
  function setupChannelCounter() {
    const removeChannel = vi.fn();
    const subscribeCalls = [];
    const makeChannel = () => {
      const ch = {
        on: vi.fn((_t, _f, cb) => { broadcast = cb; return ch; }),
        subscribe: vi.fn(cb => { subscribeCalls.push(cb); return ch; }),
      };
      return ch;
    };
    vi.stubGlobal('supabase', {
      createClient: () => ({ channel: vi.fn(() => makeChannel()), removeChannel }),
    });
    return { removeChannel, subscribeCalls };
  }

  it('round-15 REALTIME-F1: bfcache restore re-subscribes the realtime channel', async () => {
    // Channels are torn down on pagehide; without re-subscription the resume
    // leaves polling alive but hints dead — half a freshness contract.
    const { removeChannel, subscribeCalls } = setupChannelCounter();
    poller = initializeSupabaseRealtime();
    await vi.advanceTimersByTimeAsync(0);
    const subscriptionsAtInit = subscribeCalls.length;
    expect(subscriptionsAtInit).toBeGreaterThan(0);

    globalThis.dispatchEvent(new Event('pagehide'));
    expect(removeChannel).toHaveBeenCalled();
    const pageshow = new Event('pageshow');
    Object.defineProperty(pageshow, 'persisted', { value: true });
    globalThis.dispatchEvent(pageshow);
    // Discriminating assertion: the restore must build NEW subscriptions,
    // not merely keep polling — the torn-down channels are gone for good.
    expect(subscribeCalls.length).toBeGreaterThan(subscriptionsAtInit);
  });

  it('round-15 REALTIME-F1: non-persisted pageshow does not double-subscribe', async () => {
    // Inverse pin: a fresh load's pageshow (persisted=false) must not stack
    // duplicate channels on the live ones.
    const { subscribeCalls } = setupChannelCounter();
    poller = initializeSupabaseRealtime();
    await vi.advanceTimersByTimeAsync(0);
    const atInit = subscribeCalls.length;
    globalThis.dispatchEvent(new Event('pageshow'));
    expect(subscribeCalls.length).toBe(atInit);
  });

  it('continues refreshing after a Realtime connection error', async () => {
    poller = initializeSupabaseRealtime();
    await vi.advanceTimersByTimeAsync(0);
    subscriptionStatus('CHANNEL_ERROR');
    await vi.advanceTimersByTimeAsync(5000);
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it('refreshes an idle dashboard even without Realtime credentials', async () => {
    delete document.body.dataset.supabaseKey;
    poller = initializeSupabaseRealtime();
    await vi.advanceTimersByTimeAsync(5000);
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it('F1: subscribes to the opaque owner topic token, never a raw identity', async () => {
    // Round-11 F1: topic names previously embedded the raw owner subject-UUID
    // — any anon-key holder learning a victim's identity could subscribe to
    // their activity-timing channel. The server now injects a keyed digest.
    const subscribedTopics = [];
    const channel = {
      on: vi.fn((_type, _filter, callback) => { broadcast = callback; return channel; }),
      subscribe: vi.fn(callback => { subscriptionStatus = callback; return channel; }),
    };
    vi.stubGlobal('supabase', {
      createClient: () => ({
        channel: (topic) => { subscribedTopics.push(topic); return channel; },
        removeChannel: vi.fn(),
      }),
    });
    document.body.dataset.realtimeOwnerTopic = 'o-abc123digest';

    poller = initializeSupabaseRealtime();
    expect(subscribedTopics).toContain('document-updates:o-abc123digest');
    expect(subscribedTopics).toContain('document-updates:shared');
    expect(subscribedTopics.every((t) => !t.includes('supabase-user-id') && !/document-updates:(?!o-|shared)/.test(t))).toBe(true);
  });

  it('coalesces broadcasts during a request into a follow-up fetch', async () => {
    let resolveInitial;
    fetch.mockImplementationOnce(() => new Promise(resolve => { resolveInitial = resolve; }));
    poller = initializeSupabaseRealtime();
    broadcast();
    broadcast();
    expect(fetch).toHaveBeenCalledTimes(1);
    resolveInitial(response());
    await vi.advanceTimersByTimeAsync(0);
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it('recovers after a status request times out', async () => {
    // The watchdog aborts the stalled request at 15s; failure backoff means
    // the retry lands one backoff step later (10s) rather than on the fixed
    // 5s cadence — recovery is slower by design, but it must arrive.
    fetch.mockImplementationOnce((_url, { signal }) => new Promise((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(new Error('Request aborted')));
    }));
    poller = initializeSupabaseRealtime();
    await vi.advanceTimersByTimeAsync(15000);
    expect(fetch.mock.calls.length).toBe(1);
    await vi.advanceTimersByTimeAsync(11000);
    expect(fetch.mock.calls.length).toBeGreaterThan(1);
  });

  it('backs off exponentially on consecutive failures and resets on success', async () => {
    // Two consecutive failures up front: cadence doubles per failure — second
    // poll at +10s, third at +30s — and the first success re-anchors to 5s.
    fetch
      .mockImplementationOnce(() => Promise.reject(new Error('backend down')))
      .mockImplementationOnce(() => Promise.reject(new Error('backend down')));
    poller = initializeSupabaseRealtime();
    await vi.advanceTimersByTimeAsync(0);
    expect(fetch).toHaveBeenCalledTimes(1);

    // Fixed-cadence behavior would repoll at +5s; backoff must not.
    await vi.advanceTimersByTimeAsync(5000);
    expect(fetch).toHaveBeenCalledTimes(1);
    // +10s: first backoff step fires and fails again.
    await vi.advanceTimersByTimeAsync(5000);
    expect(fetch).toHaveBeenCalledTimes(2);

    // Second consecutive failure: next poll at +30s, so nothing by +25s.
    await vi.advanceTimersByTimeAsync(15000);
    expect(fetch).toHaveBeenCalledTimes(2);
    // +30s: second backoff step fires — and succeeds (default mock).
    await vi.advanceTimersByTimeAsync(5000);
    expect(fetch).toHaveBeenCalledTimes(3);

    // Success re-anchors: the next poll fires exactly +5s later.
    await vi.advanceTimersByTimeAsync(5000);
    expect(fetch).toHaveBeenCalledTimes(4);
  });

  it('does not prune documents from an incomplete snapshot', () => {
    const tbody = document.querySelector('tbody');
    tbody.innerHTML = Array.from({ length: 101 }, (_, i) => `<tr data-doc-id="${i}"></tr>`).join('');
    updateDocumentsTable(Array.from({ length: 100 }, (_, id) => ({ id })), false);
    vi.advanceTimersByTime(500);
    expect(tbody.children).toHaveLength(101);
  });

  it('reloads only for new documents belonging to the visible dashboard page', () => {
    const reload = vi.fn();
    vi.stubGlobal('location', { reload, search: '' });
    updateDocumentsTable([{ id: 'off-page' }], true, []);
    expect(reload).not.toHaveBeenCalled();
    updateDocumentsTable([{ id: 'new-visible' }], true, ['new-visible']);
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it('pauses polling while hidden and refreshes when the page becomes visible', async () => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    poller = initializeSupabaseRealtime();
    await vi.advanceTimersByTimeAsync(5000);
    expect(fetch).toHaveBeenCalledTimes(1);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(0);
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it('removes deleted rows only from a complete snapshot', () => {
    const tbody = document.querySelector('tbody');
    tbody.innerHTML = '<tr data-doc-id="deleted"></tr>';
    updateDocumentsTable([], true);
    vi.advanceTimersByTime(500);
    expect(tbody.children).toHaveLength(0);
  });
});









// ---------------------------------------------------------------------------
// formatCompact — number formatter
// ---------------------------------------------------------------------------
describe('formatCompact', () => {
  it('returns raw string for numbers below 1000', () => {
    expect(formatCompact(0)).toBe('0');
    expect(formatCompact(999)).toBe('999');
    expect(formatCompact(1)).toBe('1');
  });

  it('formats thousands as K', () => {
    expect(formatCompact(1000)).toBe('1K');
    expect(formatCompact(1500)).toBe('1.5K');
    expect(formatCompact(10000)).toBe('10K');
    expect(formatCompact(999999)).toBe('1000K');
  });

  it('formats millions as M', () => {
    expect(formatCompact(1000000)).toBe('1M');
    expect(formatCompact(2500000)).toBe('2.5M');
    expect(formatCompact(10000000)).toBe('10M');
  });

  it('strips trailing .0 from K/M values', () => {
    expect(formatCompact(2000)).toBe('2K');
    expect(formatCompact(5000000)).toBe('5M');
  });
});

// ---------------------------------------------------------------------------
// getStatusBadgeHTML — badge HTML generator
// ---------------------------------------------------------------------------
describe('getStatusBadgeHTML', () => {
  it('returns completed badge for COMPLETED status', () => {
    const html = getStatusBadgeHTML('COMPLETED', 'Done');
    expect(html).toContain('badge-completed');
    expect(html).toContain('Done');
    expect(html).toContain('check-circle-2');
  });

  it('returns failed badge for FAILED status (ignores display arg)', () => {
    const html = getStatusBadgeHTML('FAILED', 'Something');
    expect(html).toContain('badge-failed');
    expect(html).toContain('Failed');
    expect(html).toContain('x-circle');
  });

  it('returns pending badge for PENDING status', () => {
    const html = getStatusBadgeHTML('PENDING', 'Queued');
    expect(html).toContain('badge-pending');
    expect(html).toContain('Queued');
    expect(html).toContain('clock');
  });

  it('returns processing badge for any other status', () => {
    const html = getStatusBadgeHTML('EXTRACTING', 'Extracting');
    expect(html).toContain('badge-processing');
    expect(html).toContain('Extracting');
    expect(html).toContain('loader');
  });

  it('returns processing badge for EMBEDDING status', () => {
    const html = getStatusBadgeHTML('EMBEDDING', 'Embedding');
    expect(html).toContain('badge-processing');
  });

  it('includes a <span> wrapper', () => {
    const html = getStatusBadgeHTML('COMPLETED', 'Done');
    expect(html.startsWith('<span')).toBe(true);
    expect(html.endsWith('</span>')).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// showClientSideAlert — DOM mutation
// ---------------------------------------------------------------------------
describe('showClientSideAlert', () => {
  beforeEach(() => {
    // Reset DOM before each test
    document.body.innerHTML = '';
  });

  it('injects an alert element into the body', () => {
    showClientSideAlert('Something went wrong');
    const alert = document.querySelector('[role="alert"], .alert, .client-alert');
    expect(alert).not.toBeNull();
  });

  it('includes the provided message text', () => {
    showClientSideAlert('Test error message');
    expect(document.body.textContent).toContain('Test error message');
  });

  it('defaults to error type', () => {
    showClientSideAlert('error msg');
    // Look for error styling class in the injected element
    const html = document.body.innerHTML;
    expect(html.toLowerCase()).toMatch(/error|danger/);
  });

  it('handles success alert type properly', () => {
    showClientSideAlert('Operation succeeded', 'success');
    const alert = document.querySelector('.alert-card');
    expect(alert).not.toBeNull();
    expect(alert.textContent).toContain('Operation succeeded');
  });
});

// ---------------------------------------------------------------------------
// dismissCard — Alert Card dismissal & container lifecycle
// ---------------------------------------------------------------------------
describe('dismissCard', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
    vi.useFakeTimers();
  });

  it('handles null/undefined card gracefully without throwing', () => {
    expect(() => dismissCard(null)).not.toThrow();
    expect(() => dismissCard(undefined)).not.toThrow();
  });

  it('adds fade-out class and cleans up on transitionend', () => {
    const container = document.createElement('div');
    container.className = 'alert-container';
    const card = document.createElement('div');
    card.className = 'alert-card';
    container.appendChild(card);
    document.body.appendChild(container);

    dismissCard(card);
    expect(card.classList.contains('fade-out')).toBe(true);

    // Simulate transitionend event
    const event = new Event('transitionend');
    Object.defineProperty(event, 'propertyName', { value: 'opacity' });
    card.dispatchEvent(event);

    expect(document.querySelector('.alert-card')).toBeNull();
    expect(document.querySelector('.alert-container')).toBeNull();
  });

  it('cleans up card and container via safety timeout when transitions are skipped', () => {
    const container = document.createElement('div');
    container.className = 'alert-container';
    const card = document.createElement('div');
    card.className = 'alert-card';
    container.appendChild(card);
    document.body.appendChild(container);

    dismissCard(card);
    expect(card.classList.contains('fade-out')).toBe(true);

    // Advance past safety timeout (400ms)
    vi.advanceTimersByTime(450);

    expect(document.querySelector('.alert-card')).toBeNull();
    expect(document.querySelector('.alert-container')).toBeNull();
  });

  it('keeps alert-container if other cards remain', () => {
    const container = document.createElement('div');
    container.className = 'alert-container';
    const card1 = document.createElement('div');
    card1.className = 'alert-card';
    const card2 = document.createElement('div');
    card2.className = 'alert-card';
    container.appendChild(card1);
    container.appendChild(card2);
    document.body.appendChild(container);

    dismissCard(card1);
    vi.advanceTimersByTime(450);

    expect(document.body.contains(card1)).toBe(false);
    expect(document.body.contains(card2)).toBe(true);
    expect(document.querySelector('.alert-container')).not.toBeNull();
  });

  afterEach(() => {
    vi.useRealTimers();
  });
});


// ---------------------------------------------------------------------------
// initializeDragAndDrop — Keyboard and click accessibility
// ---------------------------------------------------------------------------
describe('initializeDragAndDrop', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('triggers fileInput.click() on dropZone click', () => {
    document.body.innerHTML = `
      <form id="upload-form">
        <input type="file" id="file-input" />
        <button type="button" id="drop-zone"></button>
      </form>
    `;
    const fileInput = document.getElementById('file-input');
    const dropZone = document.getElementById('drop-zone');
    let clicked = false;
    fileInput.click = () => { clicked = true; };

    initializeDragAndDrop();
    dropZone.click();

    expect(clicked).toBe(true);
  });

  it('triggers fileInput.click() on Enter keydown on dropZone', () => {
    document.body.innerHTML = `
      <form id="upload-form">
        <input type="file" id="file-input" />
        <button type="button" id="drop-zone"></button>
      </form>
    `;
    const fileInput = document.getElementById('file-input');
    const dropZone = document.getElementById('drop-zone');
    let clicked = false;
    fileInput.click = () => { clicked = true; };

    initializeDragAndDrop();
    const event = new globalThis.KeyboardEvent('keydown', { key: 'Enter', bubbles: true });
    dropZone.dispatchEvent(event);

    expect(clicked).toBe(true);
  });

  it('triggers fileInput.click() on Space keydown on dropZone', () => {
    document.body.innerHTML = `
      <form id="upload-form">
        <input type="file" id="file-input" />
        <button type="button" id="drop-zone"></button>
      </form>
    `;
    const fileInput = document.getElementById('file-input');
    const dropZone = document.getElementById('drop-zone');
    let clicked = false;
    fileInput.click = () => { clicked = true; };

    initializeDragAndDrop();
    const event = new globalThis.KeyboardEvent('keydown', { key: ' ', bubbles: true });
    dropZone.dispatchEvent(event);

    expect(clicked).toBe(true);
  });
});

function setupUploadDom() {
  document.body.innerHTML = `
    <form id="upload-form">
      <input type="file" id="file-input" />
      <button type="button" id="drop-zone"></button>
    </form>
    <button type="button" class="js-upload-trigger">Upload</button>
    <div id="client-alerts"></div>
  `;
  const form = document.getElementById('upload-form');
  form.submit = vi.fn();
  return form;
}

describe('upload re-entry latch (C1)', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('does not open the picker or resubmit while an upload is in flight', () => {
    const form = setupUploadDom();
    const fileInput = document.getElementById('file-input');
    const dropZone = document.getElementById('drop-zone');
    let clicks = 0;
    fileInput.click = () => { clicks += 1; };

    initializeDragAndDrop();
    // Simulate the in-flight state the first submission establishes.
    form.dataset.uploadInFlight = 'true';

    dropZone.click();
    const event = new globalThis.KeyboardEvent('keydown', { key: 'Enter', bubbles: true });
    dropZone.dispatchEvent(event);
    expect(clicks).toBe(0);
  });

  it('clears the latch and re-enables triggers on persisted pageshow', () => {
    const form = setupUploadDom();
    const trigger = document.querySelector('.js-upload-trigger');
    initializeDragAndDrop();
    form.dataset.uploadInFlight = 'true';
    trigger.disabled = true;

    const pageshow = new Event('pageshow');
    Object.defineProperty(pageshow, 'persisted', { value: true });
    globalThis.dispatchEvent(pageshow);

    expect(form.dataset.uploadInFlight).toBeUndefined();
    expect(trigger.disabled).toBe(false);
  });

  it('warns that the original upload may still be processing when the watchdog re-arms (round-12 A2)', () => {
    vi.useFakeTimers();
    try {
      const form = setupUploadDom();
      const fileInput = document.getElementById('file-input');
      initializeDragAndDrop();

      // Drive the genuine submission path: a valid file selection engages the
      // latch, mocks the navigation (jsdom never commits it), and schedules
      // the 60s aborted-navigation watchdog. Nothing is filtered out, so the
      // DataTransfer-absent branch still submits (established C8 behavior).
      const file = new globalThis.File(['x'.repeat(128)], 'notes.txt', { type: 'text/plain' });
      Object.defineProperty(fileInput, 'files', {
        value: [file],
        writable: true,
        configurable: true
      });
      fileInput.dispatchEvent(new Event('change', { bubbles: true }));
      expect(form.dataset.uploadInFlight).toBe('true');
      expect(document.querySelectorAll('.alert-card.alert-warning').length).toBe(0);

      // The watchdog firing in a still-alive page means the navigation never
      // completed — the re-arm must tell the user the original may still be
      // processing rather than silently resetting (a silent reset invites a
      // double submission the user thinks is the first).
      vi.advanceTimersByTime(60000);
      const warnings = document.querySelectorAll('.alert-card.alert-warning');
      expect(warnings.length).toBe(1);
      expect(warnings[0].textContent).toMatch(/still be processing/);
      expect(form.dataset.uploadInFlight).toBeUndefined();
      // Persistent per CodeRabbit on #595: the warning exists for the user
      // who returns to the tab LATER — auto-dismissing after the standard
      // 5s would retract exactly the transparency it provides.
      vi.advanceTimersByTime(30000);
      expect(document.querySelectorAll('.alert-card.alert-warning').length).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });
});

// ---------------------------------------------------------------------------
// updateTimelineStep — Accessibility and DOM State Synchronization
// ---------------------------------------------------------------------------
describe('updateTimelineStep', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('sets aria-current="step" and active class when active', () => {
    const step = document.createElement('div');
    step.className = 'timeline-step';
    const node = document.createElement('div');
    node.className = 'step-node';
    step.appendChild(node);

    updateTimelineStep(step, true, false);

    expect(step.classList.contains('active')).toBe(true);
    expect(step.getAttribute('aria-current')).toBe('step');
  });

  it('removes aria-current and sets completed class when isCompleted is true', () => {
    const step = document.createElement('div');
    step.className = 'timeline-step active';
    step.setAttribute('aria-current', 'step');
    const node = document.createElement('div');
    node.className = 'step-node';
    step.appendChild(node);

    updateTimelineStep(step, false, true);

    expect(step.classList.contains('completed')).toBe(true);
    expect(step.classList.contains('active')).toBe(false);
    expect(step.hasAttribute('aria-current')).toBe(false);
  });

  it('resets to index number and cleans up aria-current when inactive', () => {
    const step = document.createElement('div');
    step.className = 'timeline-step active';
    step.setAttribute('aria-current', 'step');
    const node = document.createElement('div');
    node.className = 'step-node';
    const label = document.createElement('div');
    label.className = 'step-label';
    label.textContent = 'Reasoning Analysis';
    step.appendChild(node);
    step.appendChild(label);

    updateTimelineStep(step, false, false);

    expect(step.classList.contains('active')).toBe(false);
    expect(step.classList.contains('completed')).toBe(false);
    expect(step.hasAttribute('aria-current')).toBe(false);
    expect(node.textContent).toBe('3');
  });
});

// ---------------------------------------------------------------------------
// selectAllCheckbox — Table Batch Selection & Filter Coordination
// ---------------------------------------------------------------------------
describe('selectAllCheckbox', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <div id="export-actions-bar">
        <span id="selected-count">0</span>
      </div>
      <table class="files-panel">
        <tbody>
          <tr data-doc-id="doc-1">
            <td><input type="checkbox" class="doc-selector" value="doc-1"></td>
          </tr>
          <tr data-doc-id="doc-2" style="display: none;">
            <td><input type="checkbox" class="doc-selector" value="doc-2"></td>
          </tr>
          <tr data-doc-id="doc-3">
            <td><input type="checkbox" class="doc-selector" value="doc-3"></td>
          </tr>
        </tbody>
      </table>
    `;
  });

  it('selects only visible checkboxes when select=true', () => {
    selectAllCheckbox(true);

    const cbs = document.querySelectorAll('.doc-selector');
    expect(cbs[0].checked).toBe(true);
    expect(cbs[1].checked).toBe(false); // Hidden row ignored
    expect(cbs[2].checked).toBe(true);

    const countLabel = document.getElementById('selected-count');
    expect(countLabel.textContent).toBe('2');
  });

  it('unchecks all checkboxes when select=false', () => {
    const cbs = document.querySelectorAll('.doc-selector');
    cbs[0].checked = true;
    cbs[1].checked = true;

    selectAllCheckbox(false);

    expect(cbs[0].checked).toBe(false);
    expect(cbs[1].checked).toBe(false);
    expect(cbs[2].checked).toBe(false);

    const countLabel = document.getElementById('selected-count');
    expect(countLabel.textContent).toBe('0');
  });
});

// ---------------------------------------------------------------------------
// applyLibraryFilter — Instant Client-Side Library Search & Desync Guard
// ---------------------------------------------------------------------------
describe('applyLibraryFilter', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <div id="export-actions-bar">
        <span id="selected-count">0</span>
      </div>
      <div class="files-panel">
        <table>
          <tbody>
            <tr data-doc-id="doc-1">
              <td><input type="checkbox" class="doc-selector" value="doc-1" checked></td>
              <td>Financial Quarterly Report</td>
              <td>John Doe</td>
            </tr>
            <tr data-doc-id="doc-2">
              <td><input type="checkbox" class="doc-selector" value="doc-2" checked></td>
              <td>Legal Agreement 2026</td>
              <td>Jane Smith</td>
            </tr>
          </tbody>
        </table>
      </div>
    `;
  });

  it('hides non-matching rows and unchecks hidden checkboxes', () => {
    applyLibraryFilter('Financial');

    const rows = document.querySelectorAll('.files-panel table tbody tr[data-doc-id]');
    expect(rows[0].style.display).toBe('');
    expect(rows[1].style.display).toBe('none');

    const cb1 = rows[0].querySelector('.doc-selector');
    const cb2 = rows[1].querySelector('.doc-selector');
    expect(cb1.checked).toBe(true);
    expect(cb2.checked).toBe(true); // Selection preserved — hidden rows are excluded from counting, never unchecked

    const countLabel = document.getElementById('selected-count');
    expect(countLabel.textContent).toBe('1');
  });

  it('displays empty state row when no records match filter', () => {
    applyLibraryFilter('NonexistentTerm');

    const emptyRow = document.getElementById('table-filter-empty-row');
    expect(emptyRow).not.toBeNull();
    const emptyText = document.getElementById('table-filter-empty-text');
    expect(emptyText.textContent).toContain('NonexistentTerm');
  });
});

// ---------------------------------------------------------------------------
// initializeSettingsModal & cancelResetConfirmation — Danger Zone Reset Flow
// ---------------------------------------------------------------------------
describe('initializeSettingsModal Danger Zone Reset Flow', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <dialog id="settings-modal">
        <button id="settings-close-btn">Close</button>
        <div id="reset-initial-state" style="display: block;">
          <button type="button" id="reset-trigger-btn">Reset All Memory</button>
        </div>
        <div id="reset-confirm-state" style="display: none;">
          <input type="text" id="reset_confirm_input" value="">
          <button type="button" id="reset-cancel-btn">Cancel</button>
          <button type="submit" id="final-reset-btn" disabled>Confirm Wipe</button>
        </div>
      </dialog>
      <button id="settings-trigger-btn">Open Settings</button>
    `;
    // Mock HTMLDialogElement showModal, close if not implemented in jsdom
    const modal = document.getElementById('settings-modal');
    if (!modal.showModal) {
      modal.showModal = vi.fn();
    }
    if (!modal.close) {
      modal.close = vi.fn();
    }
  });

  it('transitions from initial state to confirmation state when trigger clicked', () => {
    initializeSettingsModal();

    const triggerBtn = document.getElementById('reset-trigger-btn');
    triggerBtn.click();

    const initialState = document.getElementById('reset-initial-state');
    const confirmState = document.getElementById('reset-confirm-state');
    const confirmInput = document.getElementById('reset_confirm_input');
    const finalResetBtn = document.getElementById('final-reset-btn');

    expect(initialState.style.display).toBe('none');
    expect(confirmState.style.display).toBe('flex');
    expect(confirmInput.value).toBe('');
    expect(finalResetBtn.disabled).toBe(true);
    expect(finalResetBtn.getAttribute('aria-disabled')).toBe('true');
  });

  it('enables final reset button only when input matches "RESET"', () => {
    initializeSettingsModal();

    const triggerBtn = document.getElementById('reset-trigger-btn');
    triggerBtn.click();

    const confirmInput = document.getElementById('reset_confirm_input');
    const finalResetBtn = document.getElementById('final-reset-btn');

    confirmInput.value = 'res';
    confirmInput.dispatchEvent(new globalThis.Event('input'));
    expect(finalResetBtn.disabled).toBe(true);
    expect(finalResetBtn.getAttribute('aria-disabled')).toBe('true');

    confirmInput.value = 'reset';
    confirmInput.dispatchEvent(new globalThis.Event('input'));
    expect(finalResetBtn.disabled).toBe(false);
    expect(finalResetBtn.hasAttribute('aria-disabled')).toBe(false);

    confirmInput.value = 'RESET ';
    confirmInput.dispatchEvent(new globalThis.Event('input'));
    expect(finalResetBtn.disabled).toBe(false);
    expect(finalResetBtn.hasAttribute('aria-disabled')).toBe(false);
  });

  it('resets back to initial state when cancel button is clicked', () => {
    initializeSettingsModal();

    const triggerBtn = document.getElementById('reset-trigger-btn');
    triggerBtn.click();

    const cancelBtn = document.getElementById('reset-cancel-btn');
    cancelBtn.click();

    const initialState = document.getElementById('reset-initial-state');
    const confirmState = document.getElementById('reset-confirm-state');
    expect(initialState.style.display).toBe('block');
    expect(confirmState.style.display).toBe('none');
  });

  it('directly resets display state via cancelResetConfirmation()', () => {
    const initialState = document.getElementById('reset-initial-state');
    const confirmState = document.getElementById('reset-confirm-state');
    initialState.style.display = 'none';
    confirmState.style.display = 'flex';

    cancelResetConfirmation();

    expect(initialState.style.display).toBe('block');
    expect(confirmState.style.display).toBe('none');
  });

  it('prevents submission when globalThis.confirm is rejected on finalResetBtn click', () => {
    initializeSettingsModal();

    const finalResetBtn = document.getElementById('final-reset-btn');
    const confirmSpy = vi.spyOn(globalThis, 'confirm').mockReturnValue(false);

    const event = new globalThis.MouseEvent('click', { cancelable: true });
    finalResetBtn.dispatchEvent(event);

    expect(confirmSpy).toHaveBeenCalled();
    expect(event.defaultPrevented).toBe(true);
    confirmSpy.mockRestore();
  });
});

describe('Drag and Drop File Input Validation', () => {
  let dropZone, fileInput, uploadForm;

  beforeEach(() => {
    document.body.innerHTML = `
      <form id="upload-form">
        <div id="drop-zone" tabindex="0">Drop files here</div>
        <input type="file" id="file-input" name="file" multiple>
      </form>
      <div class="alerts-container"></div>
    `;
    dropZone = document.getElementById('drop-zone');
    fileInput = document.getElementById('file-input');
    uploadForm = document.getElementById('upload-form');
    uploadForm.submit = vi.fn();
  });

  it('triggers file-input on Enter and Space keypress', () => {
    initializeDragAndDrop();
    const clickSpy = vi.spyOn(fileInput, 'click');

    const enterEvent = new globalThis.KeyboardEvent('keydown', { key: 'Enter', cancelable: true });
    dropZone.dispatchEvent(enterEvent);
    expect(clickSpy).toHaveBeenCalledTimes(1);

    const spaceEvent = new globalThis.KeyboardEvent('keydown', { key: ' ', cancelable: true });
    dropZone.dispatchEvent(spaceEvent);
    expect(clickSpy).toHaveBeenCalledTimes(2);
  });

  it('filters out extensionless and unsupported files on change', () => {
    initializeDragAndDrop();

    const validFile = new globalThis.File(['content'], 'document.pdf', { type: 'application/pdf' });
    const extensionlessFile = new globalThis.File(['content'], 'notes', { type: 'text/plain' });
    const unsupportedFile = new globalThis.File(['content'], 'executable.exe', { type: 'application/x-msdownload' });

    Object.defineProperty(fileInput, 'files', {
      value: [validFile, extensionlessFile, unsupportedFile],
      writable: true,
      configurable: true
    });


    withDataTransfer(() => fileInput.dispatchEvent(new Event('change')));

    expect(uploadForm.submit).toHaveBeenCalled();
    expect(dropZone.innerHTML).toContain('Ingesting 1 File');
  });

  it('aborts rather than submitting the unfiltered set when DataTransfer is absent', () => {
    // C8 regression pin: without DataTransfer the filtered file list cannot
    // replace fileInput.files — submitting anyway uploads the very files the
    // user was told were skipped. The fallback must abort with an honest alert.
    initializeDragAndDrop();

    const validFile = new globalThis.File(['content'], 'document.pdf', { type: 'application/pdf' });
    const unsupportedFile = new globalThis.File(['content'], 'executable.exe', { type: 'application/x-msdownload' });
    Object.defineProperty(fileInput, 'files', {
      value: [validFile, unsupportedFile],
      writable: true,
      configurable: true
    });

    fileInput.dispatchEvent(new Event('change'));

    expect(uploadForm.submit).not.toHaveBeenCalled();
    expect(document.body.innerHTML).toContain('cannot filter files');
  });

  it('submits unfiltered batches normally when DataTransfer is absent but nothing was skipped', () => {
    // The complement: when no file was filtered out, the input set already IS
    // the valid set and the upload must proceed — DataTransfer is not needed.
    initializeDragAndDrop();

    const validFile = new globalThis.File(['content'], 'document.pdf', { type: 'application/pdf' });
    Object.defineProperty(fileInput, 'files', {
      value: [validFile],
      writable: true,
      configurable: true
    });

    fileInput.dispatchEvent(new Event('change'));

    expect(uploadForm.submit).toHaveBeenCalled();
  });

  const fileWithSize = (name, bytes) => {
    const f = new globalThis.File(['x'], name, { type: 'application/pdf' });
    Object.defineProperty(f, 'size', { value: bytes, configurable: true });
    return f;
  };

  // jsdom does not implement DataTransfer, so the production FileList
  // replacement branch never executes unless the test supplies one — without
  // it, payload assertions would silently inspect the original unfiltered
  // selection and pass vacuously.
  class MockDataTransfer {
    _files = [];
    items = { add: (f) => this._files.push(f) };
    get files() {
      return this._files;
    }
  }

  function withDataTransfer(fn) {
    const original = globalThis.DataTransfer;
    globalThis.DataTransfer = MockDataTransfer;
    try {
      fn();
    } finally {
      if (original === undefined) delete globalThis.DataTransfer;
      else globalThis.DataTransfer = original;
    }
  }

  it('drops files that push the batch aggregate past the platform ceiling', () => {
    // Regression pin: per-file caps alone cannot prevent the opaque Cloud Run
    // 413 — 2 x 20MB passes every per-file check but dies at the platform edge,
    // outside the app's error handling. The aggregate budget must bite first.
    initializeDragAndDrop();

    const first = fileWithSize('first.pdf', 20 * 1024 * 1024);
    const second = fileWithSize('second.pdf', 20 * 1024 * 1024);

    Object.defineProperty(fileInput, 'files', {
      value: [first, second],
      writable: true,
      configurable: true
    });

    withDataTransfer(() => fileInput.dispatchEvent(new Event('change')));

    expect(uploadForm.submit).toHaveBeenCalled();
    expect(dropZone.innerHTML).toContain('Ingesting 1 File');
    expect(document.body.textContent).toContain('batch limit');
    // Assert the submitted payload itself: the input's FileList at submit time
    // must contain ONLY the first file — the loading text alone cannot catch a
    // regression where the original two-file selection reaches submit().
    const submitted = Array.from(fileInput.files);
    expect(submitted).toHaveLength(1);
    expect(submitted[0].name).toBe('first.pdf');
  });

  it('caps batches at 20 files client-side with a skip alert', () => {
    // Regression pin: the server count cap used to reject the whole POST after
    // a full round-trip; the client now slices consistently with per-file skips.
    initializeDragAndDrop();

    const files = [];
    for (let i = 0; i < 21; i++) files.push(fileWithSize(`doc${i}.pdf`, 100));

    Object.defineProperty(fileInput, 'files', {
      value: files,
      writable: true,
      configurable: true
    });

    withDataTransfer(() => fileInput.dispatchEvent(new Event('change')));

    expect(uploadForm.submit).toHaveBeenCalled();
    expect(dropZone.innerHTML).toContain('Ingesting 20 File');
    expect(document.body.textContent).toContain('maximum 20');
    // The submitted payload must be exactly the first 20 files — the slice,
    // not just the copy around it.
    const submitted = Array.from(fileInput.files);
    expect(submitted).toHaveLength(20);
    expect(submitted[0].name).toBe('doc0.pdf');
    expect(submitted[19].name).toBe('doc19.pdf');
  });
});

describe('Detail Screen Polling Status Sync', () => {
  let originalLocation;

  beforeEach(() => {
    originalLocation = globalThis.location;
    delete globalThis.location;
    globalThis.location = { reload: vi.fn(), pathname: '/document/doc-uuid-123/', search: '', href: 'http://localhost/document/doc-uuid-123/' };
    document.body.innerHTML = `
      <div class="timeline-container">
        <div class="timeline-step"></div><div class="timeline-step"></div>
        <div class="timeline-step"></div><div class="timeline-step"></div>
      </div>
      <form id="editor-form"></form>
      <button class="btn btn-secondary btn-retry-doc" data-doc-id="doc-uuid-123" data-status="PENDING">Retry</button>
    `;
  });

  afterEach(() => {
    delete globalThis.location;
    globalThis.location = originalLocation;
    vi.restoreAllMocks();
  });

  it('synchronizes retry button data-status from polled truth without reloading', () => {
    // Regression pin: a detail page rendered mid-re-embed carries
    // data-status="PENDING"; the terminal-state reload is suppressed because
    // the editor form is present (reloading would discard unsaved edits).
    // Without dataset sync the restart confirmation — which protects manual
    // edits from silent overwrite — keys off the stale PENDING snapshot and
    // never fires after completion.
    updateDocumentDetailScreen({
      documents: [{ uuid: 'doc-uuid-123', status: 'COMPLETED' }],
    });

    const btn = document.querySelector('.btn-retry-doc');
    expect(btn.dataset.status).toBe('COMPLETED');
    expect(globalThis.location.reload).not.toHaveBeenCalled();
  });
});

describe('Document State Actions (Retry and Cancel)', () => {
  let originalLocation;

  beforeEach(() => {
    document.body.innerHTML = `
      <input type="hidden" name="csrfmiddlewaretoken" value="dummy-csrf-token">
      <button class="btn btn-secondary btn-retry-doc" data-doc-id="doc-uuid-123">
        <i data-lucide="refresh-cw"></i> Retry
      </button>
      <button class="btn btn-secondary btn-cancel-doc" data-doc-id="doc-uuid-456">
        <i data-lucide="square"></i> Stop
      </button>
      <div class="alerts-container"></div>
    `;
    globalThis.fetch = vi.fn();
    delete document._initializedDocActions;
    originalLocation = globalThis.location;
    delete globalThis.location;
    globalThis.location = { reload: vi.fn(), pathname: '/' };
  });

  afterEach(() => {
    delete globalThis.location;
    globalThis.location = originalLocation;
    vi.restoreAllMocks();
  });



  it('triggers POST to /document/:id/retry/ on retry button click', async () => {
    initializeRetryActions();

    globalThis.fetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ status: 'success', message: 'Re-enqueued' }),
    });

    const retryBtn = document.querySelector('.btn-retry-doc');
    retryBtn.click();

    expect(globalThis.fetch).toHaveBeenCalledWith(
      '/document/doc-uuid-123/retry/',
      expect.objectContaining({
        method: 'POST',
        headers: expect.objectContaining({
          'X-CSRFToken': 'dummy-csrf-token',
          'X-Requested-With': 'XMLHttpRequest',
        }),
      })
    );
  });

  it('triggers confirmation before POST to /document/:id/cancel/ on cancel button click', async () => {
    initializeCancelActions();

    const confirmSpy = vi.spyOn(globalThis, 'confirm').mockReturnValue(true);
    globalThis.fetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ status: 'success', message: 'Stopped' }),
    });

    const cancelBtn = document.querySelector('.btn-cancel-doc');
    cancelBtn.click();

    expect(confirmSpy).toHaveBeenCalled();
    expect(globalThis.fetch).toHaveBeenCalledWith(
      '/document/doc-uuid-456/cancel/',
      expect.objectContaining({
        method: 'POST',
      })
    );
    confirmSpy.mockRestore();
  });

  it('aborts cancel action when user rejects confirmation dialog', async () => {
    initializeCancelActions();

    const confirmSpy = vi.spyOn(globalThis, 'confirm').mockReturnValue(false);

    const cancelBtn = document.querySelector('.btn-cancel-doc');
    cancelBtn.click();

    expect(confirmSpy).toHaveBeenCalled();
    expect(globalThis.fetch).not.toHaveBeenCalled();
    confirmSpy.mockRestore();
  });

  it('requires confirmation before restarting a COMPLETED document', async () => {
    // Regression pin: restarting a completed document re-runs the full paid
    // extraction and overwrites curated content including manual edits — the
    // only destructive action on the surface that used to fire silently.
    document.body.innerHTML = `
      <input type="hidden" name="csrfmiddlewaretoken" value="dummy-csrf-token">
      <table><tbody>
        <tr data-doc-id="x" data-status="COMPLETED">
          <td><button class="btn btn-secondary btn-retry-doc" data-doc-id="doc-uuid-123">Retry</button></td>
        </tr>
      </tbody></table>
      <div class="alerts-container"></div>
    `;
    delete document._initializedDocActions;
    initializeRetryActions();

    const confirmSpy = vi.spyOn(globalThis, 'confirm').mockReturnValue(false);
    document.querySelector('.btn-retry-doc').click();
    expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining('overwrites'));
    expect(globalThis.fetch).not.toHaveBeenCalled();
    confirmSpy.mockRestore();
  });

  it('proceeds with completed-restart once confirmed, and skips confirm for failed rows', async () => {
    document.body.innerHTML = `
      <input type="hidden" name="csrfmiddlewaretoken" value="dummy-csrf-token">
      <table><tbody>
        <tr data-doc-id="x" data-status="COMPLETED">
          <td><button class="btn btn-secondary btn-retry-doc" data-doc-id="doc-done">Retry</button></td>
        </tr>
        <tr data-doc-id="y" data-status="FAILED">
          <td><button class="btn btn-secondary btn-retry-doc" data-doc-id="doc-failed">Retry</button></td>
        </tr>
      </tbody></table>
      <div class="alerts-container"></div>
    `;
    delete document._initializedDocActions;
    initializeRetryActions();

    const confirmSpy = vi.spyOn(globalThis, 'confirm').mockReturnValue(true);
    globalThis.fetch.mockResolvedValue({
      ok: true,
      json: async () => ({ status: 'success', message: 'Re-enqueued' }),
    });

    document.querySelector('[data-doc-id="doc-done"]').click();
    await new Promise(r => setTimeout(r, 0));
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(globalThis.fetch).toHaveBeenCalledWith('/document/doc-done/retry/', expect.objectContaining({ method: 'POST' }));

    // FAILED rows retry without friction — there is nothing curated to lose.
    confirmSpy.mockClear();
    document.querySelector('[data-doc-id="doc-failed"]').click();
    await new Promise(r => setTimeout(r, 0));
    expect(confirmSpy).not.toHaveBeenCalled();
    expect(globalThis.fetch).toHaveBeenCalledWith('/document/doc-failed/retry/', expect.objectContaining({ method: 'POST' }));
    confirmSpy.mockRestore();
  });

  it('reloads without an error alert when cancel returns noop', async () => {
    initializeCancelActions();

    vi.spyOn(globalThis, 'confirm').mockReturnValue(true);
    globalThis.fetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ status: 'noop', document_status: 'COMPLETED', message: 'Already finished' }),
    });

    const cancelBtn = document.querySelector('.btn-cancel-doc');
    cancelBtn.click();
    await new Promise(resolve => setTimeout(resolve, 0));

    expect(globalThis.location.reload).toHaveBeenCalled();
    expect(document.querySelector('.alert-container')).toBeNull();
  });

  it('clears the loading guard when an action returns an unexpected status', async () => {
    initializeCancelActions();

    vi.spyOn(globalThis, 'confirm').mockReturnValue(true);
    globalThis.fetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ status: 'unexpected', message: 'Odd state' }),
    });

    const cancelBtn = document.querySelector('.btn-cancel-doc');
    cancelBtn.click();
    await new Promise(resolve => setTimeout(resolve, 0));

    expect(cancelBtn.dataset.loading).toBeUndefined();
    expect(cancelBtn.disabled).toBe(false);
    expect(document.querySelector('.alert-container')).not.toBeNull();
  });

  it('triggers confirmation before POST to /document/:id/delete/ on delete button click', async () => {
    document.body.innerHTML += `
      <button class="btn btn-secondary btn-delete-doc" data-doc-id="doc-uuid-789">
        <i data-lucide="trash-2"></i> Delete
      </button>
    `;
    initializeDeleteActions();

    const confirmSpy = vi.spyOn(globalThis, 'confirm').mockReturnValue(true);
    globalThis.fetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ status: 'success', message: 'Deleted' }),
    });

    const deleteBtn = document.querySelector('.btn-delete-doc');
    deleteBtn.click();

    expect(confirmSpy).toHaveBeenCalled();
    expect(globalThis.fetch).toHaveBeenCalledWith(
      '/document/doc-uuid-789/delete/',
      expect.objectContaining({
        method: 'POST',
      })
    );
    confirmSpy.mockRestore();
  });
});


// ---------------------------------------------------------------------------
// initializeRAGSearch — Semantic Spotlight Search Flow
// ---------------------------------------------------------------------------
describe('initializeRAGSearch Flow', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <form id="rag-search-form">
        <input type="text" id="rag-query" value="" />
        <button type="submit" id="rag-btn">Search</button>
      </form>
      <div id="rag-loader" style="display: none;">Searching...</div>
      <div id="rag-results-container" style="display: none;">
        <div id="rag-answer"></div>
        <ul id="rag-sources-list"></ul>
      </div>
      <input type="checkbox" class="doc-selector" value="doc-1" checked />
      <input type="checkbox" class="doc-selector" value="doc-2" />
    `;
    globalThis.fetch = vi.fn();
  });

  it('alerts when submitting empty search query', () => {
    initializeRAGSearch();
    const queryInput = document.getElementById('rag-query');
    queryInput.value = '   ';

    const form = document.getElementById('rag-search-form');
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));

    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  const submitRagWithCheckedSelectors = (lastIndex) => {
    // Shared arrangement for the scope-cap pins: the harness starts with
    // doc-1 checked; the caller picks the last additional index so the total
    // selection size is exact. One owner — the duplication gate correctly
    // rejected the copy-pasted arrangement on the first pass.
    initializeRAGSearch();
    for (let i = 3; i <= lastIndex; i += 1) {
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.className = 'doc-selector';
      cb.value = `doc-${i}`;
      cb.checked = true;
      document.body.appendChild(cb);
    }
    document.getElementById('rag-query').value = 'epigraphy';
    globalThis.fetch.mockResolvedValue({ ok: true, json: async () => ({ answer_html: '<p>x</p>', sources: [] }) });
    document.getElementById('rag-search-form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    return Array.from(document.querySelectorAll('.alert-card')).map((el) => el.textContent);
  };

  it('discloses the 50-document scope cap when the selection exceeds it', () => {
    // Round-16 APICON-F4: the server truncates document_ids at 50 — pre-fix a
    // larger selection silently grounded the answer in only the first 50
    // while the user believed the whole corpus was consulted.
    const alerts = submitRagWithCheckedSelectors(55);
    expect(alerts.some((text) => text.includes('limited to 50 documents'))).toBe(true);
  });

  it('replaces rather than stacks scope-cap notices across searches', () => {
    // Streaming build plus fallback build both fire the disclosure — the
    // pre-fix shape appended one card per build, and a later within-cap
    // search inherited stale notices describing the wrong answer (review
    // thread correction on PR #623).
    const first = submitRagWithCheckedSelectors(55);
    expect(first.some((text) => text.includes('limited to 50 documents'))).toBe(true);
    submitRagWithCheckedSelectors(55);
    const capCards = document.querySelectorAll('.rag-scope-cap-alert');
    expect(capCards.length).toBeLessThanOrEqual(1);
  });

  it('stays silent on the scope cap at exactly 50 selected documents', () => {
    const alerts = submitRagWithCheckedSelectors(51);
    expect(alerts.some((text) => text.includes('limited to 50 documents'))).toBe(false);
  });

  it('renders grounded answer and sources upon successful search', async () => {
    initializeRAGSearch();
    const queryInput = document.getElementById('rag-query');
    queryInput.value = 'What is ancient epigraphy?';

    globalThis.fetch
      .mockResolvedValueOnce({ ok: true, body: null })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
        answer_html: '<p>Epigraphy is the study of inscriptions.</p>',
        sources: [
          {
            uuid: 'doc-uuid-1',
            title: 'Epigraphy Handbook',
            language: 'en',
            chunk_index: 0,
          },
          {
            title: 'Anonymous Manuscript',
            language: 'la',
            chunk_index: 1,
          },
        ],
        }),
      });

    const form = document.getElementById('rag-search-form');
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));

    // Wait for promise chain and microtask resolution
    await new Promise(resolve => setTimeout(resolve, 0));

    expect(globalThis.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/stream-query/?q=What%20is%20ancient%20epigraphy%3F&document_ids=doc-1'),
      expect.objectContaining({
        headers: { Accept: 'text/event-stream', 'X-Requested-With': 'fetch' },
        signal: expect.anything(),
      })
    );
    expect(globalThis.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/rag-search/?q=What%20is%20ancient%20epigraphy%3F&document_ids=doc-1'),
      expect.objectContaining({ signal: expect.anything() })
    );



    const results = document.getElementById('rag-results-container');
    const answer = document.getElementById('rag-answer');
    const sourcesList = document.getElementById('rag-sources-list');

    expect(results.style.display).toBe('block');
    expect(answer.innerHTML).toContain('Epigraphy is the study of inscriptions.');
    expect(sourcesList.children.length).toBe(2);
    expect(sourcesList.innerHTML).toContain('Epigraphy Handbook');
    expect(sourcesList.innerHTML).toContain('Anonymous Manuscript');
  });

  it('renders SSE tokens as text and retains the grounded sources', async () => {
    initializeRAGSearch();
    document.getElementById('rag-query').value = 'Stream the answer';
    const encoder = new TextEncoder();
    const stream = new globalThis.ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode('data: {"sources":[{"title":"Streaming Source","chunk_index":0}]}\n\n'));
        controller.enqueue(encoder.encode('data: {"token":"Safe <answer>"}\n\n'));
        controller.enqueue(encoder.encode('data: {"done":true}\n\n'));
        controller.close();
      },
    });
    globalThis.fetch.mockResolvedValueOnce({ ok: true, body: stream });

    document.getElementById('rag-search-form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await new Promise(resolve => setTimeout(resolve, 0));

    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    expect(document.getElementById('rag-answer').textContent).toBe('Safe <answer>');
    expect(document.getElementById('rag-answer').innerHTML).toBe('Safe &lt;answer&gt;');
    expect(document.getElementById('rag-sources-list').textContent).toContain('Streaming Source');
  });

  it('aborts a pre-headers SSE stall instead of wedging the search UI', async () => {
    vi.useFakeTimers();
    try {
      initializeRAGSearch();
      document.getElementById('rag-query').value = 'never-resolving fetch';
      // The stall shape: the connection never delivers headers, so fetch()
      // pends forever without an abort signal — and because the busy state
      // is latched until the stream logic settles, the search button would
      // stay disabled for the life of the page. The header timeout must fire.
      globalThis.fetch.mockImplementationOnce(
        (url, opts) =>
          new Promise((resolve, reject) => {
            opts.signal.addEventListener('abort', () => {
              const err = new Error('The operation was aborted.');
              err.name = 'AbortError';
              reject(err);
            });
          })
      );

      document.getElementById('rag-search-form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await vi.advanceTimersByTimeAsync(31000);

      // The abort surfaces as the translated timeout message, and the search
      // button is no longer latched busy.
      expect(document.querySelector('.alert-container')?.textContent).toContain('timed out');
    } finally {
      vi.useRealTimers();
    }
  });

  it('aborts an idle SSE stream instead of hanging the search UI forever', async () => {
    vi.useFakeTimers();
    try {
      initializeRAGSearch();
      document.getElementById('rag-query').value = 'stalled stream';
      const encoder = new TextEncoder();
      const stream = new globalThis.ReadableStream({
        start(controller) {
          controller.enqueue(encoder.encode('data: {"token":"partial"}\n\n'));
          // The stall shape: bytes stop arriving but the connection never
          // closes — a hung server or idle proxy. Without the idle timeout
          // reader.read() pends forever and the loader never clears.
        },
      });
      globalThis.fetch.mockResolvedValueOnce({ ok: true, body: stream });

      document.getElementById('rag-search-form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await vi.advanceTimersByTimeAsync(61000);

      expect(document.querySelector('.alert-container')?.textContent).toContain('stalled');
      expect(document.getElementById('rag-loader').style.display).not.toBe('block');
      // Truncation symmetry (T13-U1): the partial token must not read as a
      // complete short answer — the stall path annotates fragments exactly
      // like the clean-close-without-done path does, rather than clearing
      // them (they may still be useful) or leaving them bare.
      expect(document.getElementById('rag-answer').textContent).toContain('partial');
      expect(document.getElementById('rag-answer').textContent).toContain('may be incomplete');
    } finally {
      vi.useRealTimers();
    }
  });


  it('surfaces server-sent SSE error events instead of swallowing them', async () => {
    await submitRagStream('Stream the failure', ['{"error":"provider failed"}']);

    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    expect(document.querySelector('.alert-container')?.textContent).toContain('provider failed');
    expect(document.getElementById('rag-loader').style.display).not.toBe('block');
  });

  it('clears partial tokens when a server-sent error event arrives mid-stream', async () => {
    await submitRagStream('failing stream', ['{"token":"partial answer"}', '{"error":"provider died"}']);

    // The partial fragment must not survive as a plausible-looking short answer.
    expect(document.getElementById('rag-answer').textContent).toBe('');
    expect(document.querySelector('.alert-container')?.textContent).toContain('provider died');
  });

  it('flags answers whose stream ends without the done sentinel as incomplete', async () => {
    // Transport-level cut: the connection closes without the terminal done
    // event — the answer must not present as complete.
    await submitRagStream('cut stream', ['{"token":"truncated text"}']);

    expect(document.getElementById('rag-answer').textContent).toContain('truncated text');
    expect(document.getElementById('rag-answer').textContent).toContain('may be incomplete');
  });

  it('does not flag answers whose stream completed with the done sentinel', async () => {
    await submitRagStream('clean stream', ['{"token":"full answer"}', '{"done":true}']);

    expect(document.getElementById('rag-answer').textContent).toBe('full answer');
    expect(document.getElementById('rag-answer').textContent).not.toContain('may be incomplete');
  });
});

// ---------------------------------------------------------------------------
// initializeExportActions Flow — Bulk and single deletion actions
// ---------------------------------------------------------------------------
describe('initializeExportActions Flow', () => {
  let exportForm, deleteForm, bulkRestartBtn, bulkDeleteBtn;

  beforeEach(() => {
    document.body.innerHTML = `
      <form id="export-form" method="post" action="/export/">
        <input type="checkbox" class="doc-selector" value="1" checked>
      </form>
      <form id="delete-form" method="post" action="">
      </form>
      <button type="button" id="btn-bulk-restart" data-action-url="/bulk-action/">Bulk Restart</button>
      <button type="button" id="btn-bulk-delete" data-action-url="/bulk-action/">Bulk Delete</button>
      <table>
        <tbody>
          <tr>
            <td>
              <button type="button" class="btn-delete-doc" data-doc-id="doc-999">Delete</button>
            </td>
          </tr>
        </tbody>
      </table>
    `;
    exportForm = document.getElementById('export-form');
    deleteForm = document.getElementById('delete-form');
    bulkRestartBtn = document.getElementById('btn-bulk-restart');
    bulkDeleteBtn = document.getElementById('btn-bulk-delete');

    exportForm.submit = vi.fn();
    deleteForm.submit = vi.fn();
  });

  it('submits bulk restart with action=restart when confirmed', () => {
    const confirmSpy = vi.spyOn(globalThis, 'confirm').mockReturnValue(true);
    initializeExportActions();

    bulkRestartBtn.click();

    expect(confirmSpy).toHaveBeenCalled();
    expect(exportForm.action).toContain('/bulk-action/');
    const actionInput = exportForm.querySelector('input[name="action"]');
    expect(actionInput).not.toBeNull();
    expect(actionInput.value).toBe('restart');
    expect(exportForm.submit).toHaveBeenCalled();
    confirmSpy.mockRestore();
  });

  it('blocks export submission when every selected document is shared-owned', () => {
    // All-shared selections can never produce export content: the submission
    // is blocked client-side with the ownership explanation rather than
    // round-tripping into the server error.
    document.body.innerHTML = `
      <form id="export-form" method="post" action="/export/">
        <input type="checkbox" class="doc-selector" value="a" checked data-exportable="false">
        <input type="checkbox" class="doc-selector" value="b" checked data-exportable="false">
      </form>
    `;
    const form = document.getElementById('export-form');
    initializeExportActions();

    const evt = new Event('submit', { bubbles: true, cancelable: true });
    form.dispatchEvent(evt);

    expect(evt.defaultPrevented).toBe(true);
    expect(document.body.textContent).toContain('Only your own uploads can be exported');
  });

  it('never submits when the all-shared block fires', () => {
    document.body.innerHTML = `
      <form id="export-form" method="post" action="/export/">
        <input type="checkbox" class="doc-selector" value="a" checked data-exportable="false">
      </form>
    `;
    const form = document.getElementById('export-form');
    const submitSpy = vi.fn();
    form.submit = submitSpy;
    initializeExportActions();

    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    expect(submitSpy).not.toHaveBeenCalled();
  });

  it('accepted exports activate the loading lifecycle', () => {
    // The manual orchestration bypasses the spinner listener's submit event —
    // the loading lifecycle must be invoked directly or accepted exports
    // silently lose the "Preparing Export" feedback they had before scoping.
    document.body.innerHTML = `
      <form id="export-form" method="post" action="/export/">
        <input type="checkbox" class="doc-selector" value="a" checked>
        <button type="submit">Export</button>
      </form>
    `;
    const form = document.getElementById('export-form');
    form.submit = vi.fn();
    initializeExportActions();

    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));

    const btn = form.querySelector('button[type="submit"]');
    expect(btn.disabled).toBe(true);
    expect(btn.getAttribute('aria-disabled')).toBe('true');
    expect(btn.innerHTML).toContain('svg');
  });

  it('all-shared rejections leave the submit button idle', () => {
    document.body.innerHTML = `
      <form id="export-form" method="post" action="/export/">
        <input type="checkbox" class="doc-selector" value="a" checked data-exportable="false">
        <button type="submit">Export</button>
      </form>
    `;
    const form = document.getElementById('export-form');
    form.submit = vi.fn();
    initializeExportActions();

    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));

    const btn = form.querySelector('button[type="submit"]');
    expect(btn.disabled).toBe(false);
    expect(btn.innerHTML).not.toContain('svg');
  });

  it('warns but proceeds when only some selected documents are shared-owned', () => {
    document.body.innerHTML = `
      <form id="export-form" method="post" action="/export/">
        <input type="checkbox" class="doc-selector" value="a" checked>
        <input type="checkbox" class="doc-selector" value="b" checked data-exportable="false">
      </form>
    `;
    const form = document.getElementById('export-form');
    // The handler orchestrates submission manually (visible-row scoping), so
    // the event is always prevented and the real submit goes through
    // form.submit() — jsdom cannot navigate, so the pin observes the call.
    const submitSpy = vi.fn();
    form.submit = submitSpy;
    initializeExportActions();

    const evt = new Event('submit', { bubbles: true, cancelable: true });
    form.dispatchEvent(evt);

    expect(evt.defaultPrevented).toBe(true);
    expect(submitSpy).toHaveBeenCalled();
    expect(document.body.textContent).toContain('1 shared document');
    expect(document.body.textContent).toContain('will be excluded');
  });

  it('excludes hidden-by-filter checked rows from the export submission', () => {
    // Checked rows hidden by the library filter are preserved for restoration
    // but must not ghost into the export scope — the same scoping RAG
    // collection and the footer count already apply.
    // The template nests the library table inside the export form, so the
    // checkboxes are form descendants — the pin mirrors that structure.
    document.body.innerHTML = `
      <form id="export-form" method="post" action="/export/">
        <table><tbody>
          <tr data-doc-id="vis"><td><input type="checkbox" class="doc-selector" value="a" checked></td></tr>
          <tr data-doc-id="hid" style="display:none"><td><input type="checkbox" class="doc-selector" value="b" checked></td></tr>
        </tbody></table>
      </form>
    `;
    const form = document.getElementById('export-form');
    const visibleCb = document.querySelector('tr[data-doc-id="vis"] .doc-selector');
    const hiddenCb = document.querySelector('tr[data-doc-id="hid"] .doc-selector');
    const serialization = [];
    form.submit = () => {
      serialization.push({ hiddenDisabled: hiddenCb.disabled, visibleDisabled: visibleCb.disabled });
    };
    initializeExportActions();

    const evt = new Event('submit', { bubbles: true, cancelable: true });
    form.dispatchEvent(evt);

    expect(serialization).toEqual([{ hiddenDisabled: true, visibleDisabled: false }]);
    // The suppression is lifted synchronously after serialization: download
    // responses never navigate, so the user's selection state must survive.
    expect(hiddenCb.disabled).toBe(false);
    expect(visibleCb.disabled).toBe(false);
  });

  it('raises no exclusion copy for own-only selections', () => {
    document.body.innerHTML = `
      <form id="export-form" method="post" action="/export/">
        <input type="checkbox" class="doc-selector" value="a" checked>
      </form>
    `;
    const form = document.getElementById('export-form');
    form.submit = vi.fn();
    initializeExportActions();

    const evt = new Event('submit', { bubbles: true, cancelable: true });
    form.dispatchEvent(evt);

    expect(evt.defaultPrevented).toBe(true);
    expect(form.submit).toHaveBeenCalled();
    expect(document.body.textContent).not.toContain('will be excluded');
  });

  it('submits bulk delete with action=delete when confirmed', () => {
    const confirmSpy = vi.spyOn(globalThis, 'confirm').mockReturnValue(true);
    initializeExportActions();

    bulkDeleteBtn.click();

    expect(confirmSpy).toHaveBeenCalled();
    expect(exportForm.action).toContain('/bulk-action/');
    const actionInput = exportForm.querySelector('input[name="action"]');
    expect(actionInput).not.toBeNull();
    expect(actionInput.value).toBe('delete');
    expect(exportForm.submit).toHaveBeenCalled();
    confirmSpy.mockRestore();
  });

  it('rejects external or protocol-relative action URLs in dataset', () => {
    const confirmSpy = vi.spyOn(globalThis, 'confirm').mockReturnValue(true);
    bulkDeleteBtn.dataset.actionUrl = 'https://malicious.test/api';
    initializeExportActions();

    bulkDeleteBtn.click();

    expect(confirmSpy).toHaveBeenCalled();
    // exportForm.action should not be changed to https://malicious.test/api
    expect(exportForm.action).not.toContain('malicious.test');
    confirmSpy.mockRestore();
  });

  it('scopes bulk delete to visible rows — hidden checked rows survive', () => {
    // Delete is destructive and irreversible: its scope must be exactly what
    // the footer count presents as selected, never ghost rows the filter hid.
    document.body.innerHTML = `
      <form id="export-form" method="post" action="/export/">
        <table><tbody>
          <tr data-doc-id="vis"><td><input type="checkbox" class="doc-selector" value="a" checked></td></tr>
          <tr data-doc-id="hid" style="display:none"><td><input type="checkbox" class="doc-selector" value="b" checked></td></tr>
        </tbody></table>
        <button type="button" id="btn-bulk-delete" data-action-url="/bulk-action/">Delete</button>
      </form>
    `;
    const visibleCb = document.querySelector('tr[data-doc-id="vis"] .doc-selector');
    const hiddenCb = document.querySelector('tr[data-doc-id="hid"] .doc-selector');
    const form = document.getElementById('export-form');
    const serialization = [];
    form.submit = () => {
      serialization.push({ hiddenDisabled: hiddenCb.disabled, visibleDisabled: visibleCb.disabled });
    };
    const confirmSpy = vi.spyOn(globalThis, 'confirm').mockReturnValue(true);
    initializeExportActions();

    document.getElementById('btn-bulk-delete').click();

    expect(serialization).toEqual([{ hiddenDisabled: true, visibleDisabled: false }]);
    expect(hiddenCb.disabled).toBe(false);
    confirmSpy.mockRestore();
  });
});


// ---------------------------------------------------------------------------
// initializeLocalTimezones — Client-Side Datetime Conversion
// ---------------------------------------------------------------------------
describe('initializeLocalTimezones', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <time class="local-datetime" datetime="2026-08-24T12:00:00Z"></time>
      <span class="local-datetime" data-utc="2026-08-24T15:30:00Z"></span>
      <time class="local-datetime" datetime="invalid-date-string"></time>
    `;
  });

  it('formats semantic datetime attribute and sets UTC title', () => {
    initializeLocalTimezones();

    const timeEl = document.querySelector('time.local-datetime[datetime="2026-08-24T12:00:00Z"]');
    expect(timeEl.textContent).not.toBe('');
    expect(timeEl.getAttribute('title')).toContain('UTC: 2026-08-24T12:00:00.000Z');
  });

  it('formats data-utc attribute fallback and sets UTC title', () => {
    initializeLocalTimezones();

    const spanEl = document.querySelector('span.local-datetime[data-utc="2026-08-24T15:30:00Z"]');
    expect(spanEl.textContent).not.toBe('');
    expect(spanEl.getAttribute('title')).toContain('UTC: 2026-08-24T15:30:00.000Z');
  });

  it('gracefully handles invalid date string without throwing or mutating', () => {
    const invalidEl = document.querySelector('time.local-datetime[datetime="invalid-date-string"]');
    initializeLocalTimezones();

    expect(invalidEl.textContent).toBe('');
    expect(invalidEl.getAttribute('title')).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// initializePasswordToggles
// ---------------------------------------------------------------------------
describe('initializePasswordToggles', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <input type="password" id="test-pwd" value="secret123">
    `;
  });

  it('wraps password input and toggles visibility on button click', () => {
    initializePasswordToggles();

    const input = document.getElementById('test-pwd');
    const btn = document.querySelector('.password-toggle-btn');
    expect(btn).not.toBeNull();
    expect(btn.getAttribute('aria-label')).toBe('Show password');
    expect(input.type).toBe('password');

    btn.click();
    expect(input.type).toBe('text');
    expect(btn.getAttribute('aria-label')).toBe('Hide password');
    expect(btn.getAttribute('aria-expanded')).toBe('true');

    btn.click();
    expect(input.type).toBe('password');
    expect(btn.getAttribute('aria-label')).toBe('Show password');
  });
});

// ---------------------------------------------------------------------------
// initializeCapsLockDetector
// ---------------------------------------------------------------------------
describe('initializeCapsLockDetector', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <input type="password" id="caps-pwd">
    `;
  });

  it('displays warning when CapsLock modifier is active', () => {
    initializeCapsLockDetector();

    const input = document.getElementById('caps-pwd');
    const warning = document.querySelector('.caps-lock-warning');
    expect(warning).not.toBeNull();
    expect(warning.style.display).toBe('none');

    const keyEvent = new globalThis.KeyboardEvent('keydown', { bubbles: true });
    keyEvent.getModifierState = (key) => key === 'CapsLock';
    input.dispatchEvent(keyEvent);

    expect(warning.style.display).toBe('inline-flex');

    input.dispatchEvent(new Event('blur'));
    expect(warning.style.display).toBe('none');
  });
});

// ---------------------------------------------------------------------------
// initializePasswordMatchFeedback
// ---------------------------------------------------------------------------
describe('initializePasswordMatchFeedback', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <form>
        <input type="password" id="id_password" value="">
        <input type="password" id="id_confirm_password" value="">
      </form>
    `;
  });

  it('renders match and mismatch state dynamically', () => {
    initializePasswordMatchFeedback();

    const pwd = document.getElementById('id_password');
    const confirmPwd = document.getElementById('id_confirm_password');
    const feedback = document.querySelector('.password-match-status');
    expect(feedback).not.toBeNull();

    pwd.value = 'password123';
    confirmPwd.value = 'password999';
    confirmPwd.dispatchEvent(new Event('input'));
    expect(feedback.textContent).toContain('Passwords do not match');

    confirmPwd.value = 'password123';
    confirmPwd.dispatchEvent(new Event('input'));
    expect(feedback.textContent).toContain('Passwords match');
  });
});

// ---------------------------------------------------------------------------
// initializeAuditSearch & initializeSearchShortcuts
// ---------------------------------------------------------------------------
describe('initializeAuditSearch & initializeSearchShortcuts', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <div class="search-input-container">
        <input type="text" id="search-input" value="">
        <span id="audit-search-hint">Press /</span>
      </div>
      <div class="search-box">
        <input type="text" id="rag-query" value="">
        <div class="search-kbd-hint"><span>/</span></div>
      </div>
    `;
  });

  it('focuses audit search on slash keypress and clears on escape', () => {
    initializeAuditSearch();

    const input = document.getElementById('search-input');
    const clearBtn = document.querySelector('.search-clear-btn');
    expect(clearBtn).not.toBeNull();

    document.dispatchEvent(new globalThis.KeyboardEvent('keydown', { key: '/' }));
    expect(document.activeElement).toBe(input);

    input.value = 'query';
    input.dispatchEvent(new Event('input'));
    expect(clearBtn.style.display).toBe('inline-flex');

    input.dispatchEvent(new globalThis.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    expect(input.value).toBe('query');
  });

  it('focuses RAG search on slash keypress and handles clear button', () => {
    document.body.innerHTML = `
      <div class="search-input-container">
        <input type="text" id="rag-query" value="">
        <span id="search-hint">Press /</span>
      </div>
    `;

    initializeSearchShortcuts();

    const input = document.getElementById('rag-query');
    const clearBtn = document.querySelector('.search-clear-btn');
    expect(clearBtn).not.toBeNull();

    document.dispatchEvent(new globalThis.KeyboardEvent('keydown', { key: '/' }));
    expect(document.activeElement).toBe(input);

    input.value = 'test semantic query';
    input.dispatchEvent(new Event('input'));
    expect(clearBtn.style.display).toBe('inline-flex');

    clearBtn.click();
    expect(input.value).toBe('');
    expect(clearBtn.style.display).toBe('none');
  });
});

// ---------------------------------------------------------------------------
// setFormSubmitLoadingState & initializeFormSubmitSpinners
// ---------------------------------------------------------------------------
describe('setFormSubmitLoadingState & initializeFormSubmitSpinners', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <div class="login-card">
        <form id="test-login-form">
          <button type="submit" class="btn-login-submit">Login</button>
        </form>
      </div>
    `;
  });

  it('attaches spinner and disables pointer events on submit', () => {
    const form = document.getElementById('test-login-form');
    const btn = form.querySelector('button');

    setFormSubmitLoadingState(form);
    expect(btn.innerHTML).toContain('Unlocking Dashboard...');
    expect(btn.style.pointerEvents).toBe('none');
    expect(btn.dataset.originalHtml).toBe('Login');
  });

  it('wires submit event and pageshow restoration with initializeFormSubmitSpinners', () => {
    initializeFormSubmitSpinners();

    const form = document.getElementById('test-login-form');
    const btn = form.querySelector('button');

    form.dispatchEvent(new Event('submit', { cancelable: true }));
    expect(btn.innerHTML).toContain('Unlocking Dashboard...');

    const pageShowEvent = new Event('pageshow');
    pageShowEvent.persisted = true;
    globalThis.dispatchEvent(pageShowEvent);

    expect(btn.innerHTML).toBe('Login');
    expect(btn.style.pointerEvents).toBe('');
  });

  it('wires the deploy-scaling form with its provisioning copy and bfcache restore', () => {
    // Regression pin: deployment_controller.js once carried a duplicate
    // spinner that captured no originalHtml and sat outside this pageshow
    // restore, so a bfcache revisit left the deploy button wedged. The form
    // is now owned by the shared spinner system like every other surface.
    document.body.innerHTML = `
      <form id="deploy-scaling-form" method="post" action="/deployment/">
        <button type="submit">Apply Scaling Mode</button>
      </form>
    `;
    initializeFormSubmitSpinners();

    const form = document.getElementById('deploy-scaling-form');
    const btn = form.querySelector('button');

    form.dispatchEvent(new Event('submit', { cancelable: true }));
    expect(btn.innerHTML).toContain('Provisioning Cluster Revision...');
    expect(btn.disabled).toBe(true);

    const pageShowEvent = new Event('pageshow');
    pageShowEvent.persisted = true;
    globalThis.dispatchEvent(pageShowEvent);

    expect(btn.innerHTML).toBe('Apply Scaling Mode');
    expect(btn.disabled).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// initializeLibraryFilter & toggleExportFooter
// ---------------------------------------------------------------------------
describe('initializeLibraryFilter & toggleExportFooter', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <div class="table-filter-wrapper">
        <input type="text" id="table-filter" value="">
      </div>
      <div id="export-actions-bar">
        <span id="selected-count">0</span>
      </div>
      <div class="files-panel">
        <table>
          <tbody>
            <tr data-doc-id="1">
              <td><input type="checkbox" class="doc-selector" checked></td>
              <td>Document Alpha</td>
              <td>Author One</td>
            </tr>
            <tr data-doc-id="2">
              <td><input type="checkbox" class="doc-selector"></td>
              <td>Document Beta</td>
              <td>Author Two</td>
            </tr>
          </tbody>
        </table>
      </div>
    `;
  });

  it('toggles export actions bar visibility based on selected checkboxes', () => {
    toggleExportFooter();

    const footer = document.getElementById('export-actions-bar');
    const count = document.getElementById('selected-count');
    expect(count.textContent).toBe('1');
    expect(footer.classList.contains('visible')).toBe(true);

    const cb = document.querySelector('.doc-selector:checked');
    cb.checked = false;
    toggleExportFooter();

    expect(count.textContent).toBe('0');
    expect(footer.classList.contains('visible')).toBe(false);
  });

  it('wires library filter input, clear button and escape key', () => {
    initializeLibraryFilter();

    const input = document.getElementById('table-filter');
    const clearBtn = document.querySelector('.table-filter-clear-btn');
    const row2 = document.querySelector('tr[data-doc-id="2"]');

    input.value = 'Alpha';
    input.dispatchEvent(new Event('input'));
    expect(row2.style.display).toBe('none');
    expect(clearBtn.style.display).toBe('inline-flex');

    clearBtn.click();
    expect(input.value).toBe('');
    expect(row2.style.display).toBe('');
  });
});

// ---------------------------------------------------------------------------
// ---------------------------------------------------------------------------
describe('Live Realtime & Status DOM Updaters', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <div class="metrics-row">
        <div class="metric-card"><span class="metric-value">$0.00</span><div class="metric-sub"><div class="budget-bar-fill" style="width:0%"></div></div></div>
        <div class="metric-card"><span class="metric-value">0</span></div>
        <div class="metric-card"><span id="active-tasks-count">0</span></div>
        <div class="metric-card"><span class="token-value-text">0</span><span class="token-sub-text"></span></div>
      </div>
      <canvas id="tokensChart" data-prompt="100" data-candidates="200"></canvas>
      <div class="files-panel">
        <table>
          <tbody>
            <tr data-doc-id="10" data-status="PENDING">
              <td><input type="checkbox" id="chk-doc-10"></td>
              <td>Document Title</td>
              <td>Author</td>
              <td class="cost-cell"><div>$0.00</div><span class="doc-cost-sub"></span></td>
              <td class="status-cell"><span class="badge-pending">Queued</span></td>
            </tr>
          </tbody>
        </table>
      </div>
    `;
  });

  it('updates dashboard stats metrics DOM elements cleanly', () => {
    const stats = {
      formatted_monthly_spent: '$12.50',
      percent_spent: 45,
      total_pages: '120',
      PENDING: 1,
      EXTRACTING: 0,
      REFINING: 0,
      EMBEDDING: 0,
      total_tokens: 15000,
      prompt_tokens: 10000,
      candidates_tokens: 5000,
      budget_exceeded: false
    };

    updateDashboardStats(stats);

    const spendVal = document.querySelector('.metrics-row .metric-card:first-child .metric-value');
    const fillBar = document.querySelector('.budget-bar-fill');
    const pagesVal = document.querySelector('.metrics-row .metric-card:nth-child(2) .metric-value');
    const activeTasks = document.getElementById('active-tasks-count');

    expect(spendVal.textContent).toBe('$12.50');
    expect(fillBar.style.width).toBe('45%');
    expect(pagesVal.textContent).toBe('120');
    expect(activeTasks.textContent).toBe('1');
  });

  it('updates documents table row status badge', () => {
    const docs = [
      { id: 10, uuid: 'doc-uuid-10', status: 'EXTRACTING', status_display: 'Extracting' }
    ];

    updateDocumentsTable(docs);

    const statusCell = document.querySelector('tr[data-doc-id="10"] .status-cell');
    expect(statusCell.innerHTML).toContain('badge-processing');
  });

  it('gracefully initialises tokens chart when Chart is undefined or defined', () => {
    expect(() => initializeTokensChart()).not.toThrow();
  });

  it('renders an honestly-labeled placeholder instead of a fake token slice at zero usage', () => {
    // Round-10: the pre-fix seed fabricated a 1-token input slice, so a fresh
    // account's doughnut rendered a full ring claiming spend that never happened.
    document.body.innerHTML = '<canvas id="tokensChart" data-prompt="0" data-candidates="0"></canvas>';
    let captured = null;
    const instance = { data: null, update: vi.fn() };
    vi.stubGlobal('Chart', vi.fn(function (ctx, config) {
      captured = config;
      instance.data = structuredClone(config.data);
      return instance;
    }));
    // jsdom canvas contexts are unavailable — the initializer must tolerate that.
    HTMLCanvasElement.prototype.getContext = vi.fn(() => ({}));

    initializeTokensChart();

    expect(captured).not.toBeNull();
    expect(captured.data.labels).toEqual(['No usage yet']);
    expect(captured.data.datasets[0].data).toEqual([1]);
    // The placeholder must not masquerade in usage colors.
    expect(captured.data.datasets[0].backgroundColor).not.toContain('#6366f1');
    vi.unstubAllGlobals();
  });

  it('seeds real slices without fabrication when usage exists', () => {
    document.body.innerHTML = '<canvas id="tokensChart" data-prompt="100" data-candidates="200"></canvas>';
    let captured = null;
    vi.stubGlobal('Chart', vi.fn(function (ctx, config) {
      captured = config;
      return { data: config.data, update: vi.fn() };
    }));
    HTMLCanvasElement.prototype.getContext = vi.fn(() => ({}));

    initializeTokensChart();

    expect(captured.data.labels).toEqual(['Input Prompt', 'Output Reason']);
    expect(captured.data.datasets[0].data).toEqual([100, 200]);
    vi.unstubAllGlobals();
  });

  it('updates document detail screen metadata, cost, and tokens cleanly', () => {
    document.body.innerHTML = `
      <div class="timeline-container">
        <div class="timeline-step"></div>
        <div class="timeline-step" data-step="EXTRACTING"></div>
        <div class="timeline-step" data-step="REFINING"></div>
        <div class="timeline-step" data-step="EMBEDDING"></div>
      </div>
      <div id="detail-cost">$0.00</div>
      <div id="detail-lang">Old Lang</div>
      <div id="detail-author">Old Author</div>
      <form id="editor-form"></form>
    `;

    delete globalThis.location;
    globalThis.location = { pathname: '/document/test-doc-uuid-123/', reload: vi.fn() };

    const doc = {
      uuid: 'test-doc-uuid-123',
      title: 'New Title',
      author: 'New Author',
      language: 'Arabic',
      page_count: 50,
      formatted_cost: '$0.15',
      input_tokens: 1200,
      output_tokens: 800,
      status: 'EXTRACTING',
      status_display: 'Extracting'
    };

    updateDocumentDetailScreen({ documents: [doc] });

    expect(document.getElementById('detail-cost').textContent).toBe('$0.15');
    expect(document.getElementById('detail-lang').textContent).toBe('Arabic');
    expect(document.getElementById('detail-author').textContent).toBe('New Author');

    _updateDetailMetaFields(doc, 'EXTRACTING');
    expect(document.getElementById('detail-cost').textContent).toBe('$0.15');
  });

  it('round-15 REALTIME-F2: FAILED with the editor present surfaces a non-destructive banner', () => {
    // The terminal reload is correctly suppressed to protect unsaved edits —
    // but pre-fix that suppression was the whole story: nothing told the user
    // the pipeline failed at all.
    delete globalThis.location;
    globalThis.location = { pathname: '/document/doc-1/', reload: vi.fn() };
    document.body.innerHTML = `
      <div class="timeline-container">
        <div class="timeline-step"></div><div class="timeline-step"></div>
        <div class="timeline-step"></div><div class="timeline-step"></div>
      </div>
      <form id="editor-form"><textarea>unsaved work</textarea></form>
      <span id="detail-cost"></span><span id="detail-lang"></span><span id="detail-author"></span>`;
    updateDocumentDetailScreen({
      documents: [{ uuid: 'doc-1', status: 'FAILED', title: 'T', author: 'A', language: 'en' }],
      documents_complete: true,
    });
    const banner = document.getElementById('polled-failure-banner');
    expect(banner).toBeTruthy();
    expect(banner.textContent).toMatch(/failed/i);
    // Non-destructive means exactly that: the editor and its unsaved content survive.
    expect(document.getElementById('editor-form')).toBeTruthy();
    expect(globalThis._reloadTriggered).toBeUndefined();
  });

  it('round-15 REALTIME-F2: the failure banner is idempotent across polls', () => {
    delete globalThis.location;
    globalThis.location = { pathname: '/document/doc-1/', reload: vi.fn() };
    document.body.innerHTML = `
      <div class="timeline-container">
        <div class="timeline-step"></div><div class="timeline-step"></div>
        <div class="timeline-step"></div><div class="timeline-step"></div>
      </div>
      <form id="editor-form"></form>
      <span id="detail-cost"></span><span id="detail-lang"></span><span id="detail-author"></span>`;
    const data = { documents: [{ uuid: 'doc-1', status: 'FAILED', title: 'T', author: 'A', language: 'en' }], documents_complete: true };
    updateDocumentDetailScreen(data);
    updateDocumentDetailScreen(data);
    expect(document.querySelectorAll('#polled-failure-banner').length).toBe(1);
  });

  it('round-15 REALTIME-F2: the banner clears when the status recovers', () => {
    // Retry requeued -> PENDING: a stale failure alarm must not outlive the
    // recovery it reports on.
    delete globalThis.location;
    globalThis.location = { pathname: '/document/doc-1/', reload: vi.fn() };
    document.body.innerHTML = `
      <div class="timeline-container">
        <div class="timeline-step"></div><div class="timeline-step"></div>
        <div class="timeline-step"></div><div class="timeline-step"></div>
      </div>
      <form id="editor-form"></form>
      <span id="detail-cost"></span><span id="detail-lang"></span><span id="detail-author"></span>`;
    updateDocumentDetailScreen({ documents: [{ uuid: 'doc-1', status: 'FAILED', title: 'T', author: 'A', language: 'en' }], documents_complete: true });
    expect(document.getElementById('polled-failure-banner')).toBeTruthy();
    updateDocumentDetailScreen({ documents: [{ uuid: 'doc-1', status: 'PENDING', title: 'T', author: 'A', language: 'en' }], documents_complete: true });
    expect(document.getElementById('polled-failure-banner')).toBeNull();
  });

  it('never reloads a FAILED document while the editor form is present', () => {
    // C3 regression pin: the template renders the editor whenever
    // refined_markdown is truthy — including for FAILED documents, where the
    // failure board is then absent. The terminal reload must not fire mid-edit:
    // it discards unsaved refined_markdown work, the exact loss the COMPLETED
    // leg already guards.
    document.body.innerHTML = `
      <div id="detail-timeline" class="timeline-container">
        <div class="timeline-step" data-step="EXTRACTING"></div>
        <div class="timeline-step" data-step="REFINING"></div>
        <div class="timeline-step" data-step="EMBEDDING"></div>
      </div>
      <div id="detail-cost"></div>
      <div id="detail-lang"></div>
      <div id="detail-author"></div>
      <form id="editor-form"><textarea id="markdown-input">unsaved edit</textarea></form>
    `;
    delete globalThis._reloadTriggered;
    delete globalThis.location;
    globalThis.location = { pathname: '/document/test-doc-uuid-123/', reload: vi.fn() };

    const doc = {
      uuid: 'test-doc-uuid-123',
      status: 'FAILED',
      status_display: 'Failed',
      formatted_cost: '$0.10',
    };
    updateDocumentDetailScreen({ documents: [doc] });
    expect(globalThis.location.reload).not.toHaveBeenCalled();
    expect(globalThis._reloadTriggered).toBeUndefined();
  });

  it('reloads a FAILED document when the failure board is absent and no editor exists', () => {
    // The complement: without the editor there is nothing to lose — the reload
    // must still fire so the failure board renders.
    document.body.innerHTML = `
      <div id="detail-timeline" class="timeline-container">
        <div class="timeline-step" data-step="EXTRACTING"></div>
        <div class="timeline-step" data-step="REFINING"></div>
        <div class="timeline-step" data-step="EMBEDDING"></div>
      </div>
      <div id="detail-cost"></div>
      <div id="detail-lang"></div>
      <div id="detail-author"></div>
    `;
    delete globalThis._reloadTriggered;
    delete globalThis.location;
    globalThis.location = { pathname: '/document/test-doc-uuid-123/', reload: vi.fn() };

    const doc = {
      uuid: 'test-doc-uuid-123',
      status: 'FAILED',
      status_display: 'Failed',
      formatted_cost: '$0.10',
    };
    updateDocumentDetailScreen({ documents: [doc] });
    expect(globalThis.location.reload).toHaveBeenCalledTimes(1);
  });

  it('preserves editable language/author inputs on completed documents across polls', () => {
    // Regression pin for the poll-destroyed-inputs bug: on a COMPLETED document
    // the template renders the editor-form inputs INSIDE #detail-lang/#detail-author.
    // The unguarded textContent assignment destroyed the input element on the
    // first poll — wiping unsaved edits and silently dropping the fields from
    // editor-form submission. The guard must leave input-holding containers
    // untouched regardless of what the status payload carries.
    document.body.innerHTML = `
      <div class="timeline-container">
        <div class="timeline-step"></div>
        <div class="timeline-step" data-step="EXTRACTING"></div>
        <div class="timeline-step" data-step="REFINING"></div>
        <div class="timeline-step" data-step="EMBEDDING"></div>
      </div>
      <div id="detail-cost">$0.00</div>
      <div id="detail-lang"><input type="text" id="doc-language-input" value="UserEditedLang"></div>
      <div id="detail-author"><input type="text" id="doc-author-input" value="UserEditedAuthor"></div>
      <form id="editor-form"></form>
    `;

    delete globalThis.location;
    globalThis.location = { pathname: '/document/test-doc-uuid-123/', reload: vi.fn() };

    const doc = {
      uuid: 'test-doc-uuid-123',
      author: 'Server Author',
      language: 'Server Lang',
      page_count: 50,
      formatted_cost: '$0.15',
      status: 'COMPLETED',
      status_display: 'Completed'
    };

    updateDocumentDetailScreen({ documents: [doc] });

    const langInput = document.getElementById('doc-language-input');
    const authorInput = document.getElementById('doc-author-input');
    expect(langInput).not.toBeNull();
    expect(authorInput).not.toBeNull();
    // The user's in-progress edit is authoritative locally — polls must not
    // even overwrite the input's value with the server echo.
    expect(langInput.value).toBe('UserEditedLang');
    expect(authorInput.value).toBe('UserEditedAuthor');

    // Sanity counterfactual: without an input present the rewrite still runs
    // (the pre-completion "Detecting..." transitions depend on it).
    document.getElementById('detail-lang').innerHTML = '';
    updateDocumentDetailScreen({ documents: [doc] });
    expect(document.getElementById('detail-lang').textContent).toBe('Server Lang');
  });
});

// ---------------------------------------------------------------------------
// initializeAlerts & initializeSupabaseRealtime
// ---------------------------------------------------------------------------
describe('UI a11y/ergonomics regression pins', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('delete-document-form requires confirmation and blocks when declined', () => {
    document.body.innerHTML = `
      <form id="delete-document-form" action="/x" method="post">
        <button type="submit" aria-label="Delete Document My Paper">Delete</button>
      </form>
    `;
    initializeDeleteDocumentConfirm();
    vi.spyOn(globalThis, 'confirm').mockReturnValue(false);
    const form = document.getElementById('delete-document-form');
    const blocked = !form.dispatchEvent(new Event('submit', { cancelable: true, bubbles: true }));
    expect(blocked).toBe(true);
    expect(globalThis.confirm).toHaveBeenCalledWith(expect.stringContaining('My Paper'));
  });

  it('delete-document-form submits when confirmed', () => {
    document.body.innerHTML = `
      <form id="delete-document-form" action="/x" method="post">
        <button type="submit" aria-label="Delete Document My Paper">Delete</button>
      </form>
    `;
    initializeDeleteDocumentConfirm();
    vi.spyOn(globalThis, 'confirm').mockReturnValue(true);
    const form = document.getElementById('delete-document-form');
    const allowed = form.dispatchEvent(new Event('submit', { cancelable: true, bubbles: true }));
    expect(allowed).toBe(true);
  });

  it('error alert cards never auto-dismiss', () => {
    document.body.innerHTML = `
      <div class="alert-card alert-error" id="alert-err" role="alert">
        <span>failure detail</span>
      </div>
    `;
    initializeAlerts();
    vi.advanceTimersByTime(30000);
    const card = document.getElementById('alert-err');
    expect(card.classList.contains('fade-out')).toBe(false);
  });

  it('success alert auto-dismiss pauses while focused', () => {
    document.body.innerHTML = `
      <div class="alert-card alert-success" id="alert-ok" role="alert" tabindex="-1">
        <span>saved</span>
        <button class="alert-close-btn" data-dismiss="alert-ok"></button>
      </div>
    `;
    initializeAlerts();
    const card = document.getElementById('alert-ok');
    card.dispatchEvent(new FocusEvent('focusin', { bubbles: true }));
    vi.advanceTimersByTime(30000);
    expect(card.classList.contains('fade-out')).toBe(false);
  });

  it('alert re-arm respects focus still inside the card on mouseleave', () => {
    // CodeRabbit #598 pin: a keyboard user focused on the dismiss button who
    // moves the pointer off the card is still reading — mouseleave must not
    // resume the dismissal clock while focus remains inside. Pre-fix the
    // handler armed unconditionally, so the card evaporated mid-read.
    document.body.innerHTML = `
      <div class="alert-card alert-warning" id="alert-w" role="alert">
        <span>read me carefully</span>
        <button class="alert-close-btn" data-dismiss="alert-w"></button>
      </div>
    `;
    initializeAlerts();
    const card = document.getElementById('alert-w');
    const btn = card.querySelector('.alert-close-btn');
    card.dispatchEvent(new FocusEvent('focusin', { bubbles: true }));
    btn.focus();
    expect(document.activeElement).toBe(btn);
    card.dispatchEvent(new MouseEvent('mouseleave', { bubbles: false }));
    vi.advanceTimersByTime(30000);
    expect(card.classList.contains('fade-out')).toBe(false);
  });

  it('persistent-class alert cards never auto-dismiss', () => {
    // Django messages with extra_tags="persistent" render the class server-side;
    // actionable failure guidance (retry-before-erasure) must survive until the
    // user reads it rather than evaporate on the passive clock (CodeRabbit #598).
    document.body.innerHTML = `
      <div class="alert-card alert-warning persistent" id="alert-p" role="alert">
        <span>retry before claiming full erasure</span>
      </div>
    `;
    initializeAlerts();
    vi.advanceTimersByTime(30000);
    expect(document.getElementById('alert-p').classList.contains('fade-out')).toBe(false);
  });

  it('filter does not uncheck hidden rows; collection scopes to visible', () => {
    document.body.innerHTML = `
      <div class="files-panel"><table><tbody>
        <tr data-doc-id="1"><td><input type="checkbox" class="doc-selector" value="a" checked></td><td>alpha</td><td>x</td></tr>
        <tr data-doc-id="2"><td><input type="checkbox" class="doc-selector" value="b" checked></td><td>beta</td><td>y</td></tr>
      </tbody></table></div>
    `;
    applyLibraryFilter('alpha');
    const betaBox = document.querySelectorAll('.doc-selector')[1];
    expect(betaBox.checked).toBe(true); // preserved, not silently discarded
    const betaRow = betaBox.closest('tr');
    expect(betaRow.style.display).toBe('none');
    expect(isDocCheckboxVisible(betaBox)).toBe(false);
    expect(isDocCheckboxVisible(document.querySelectorAll('.doc-selector')[0])).toBe(true);
  });
});

describe('initializeAlerts & initializeSupabaseRealtime', () => {
  it('dismisses alert card on close button click', () => {
    vi.useFakeTimers();
    try {
      document.body.innerHTML = `
        <div class="alert-card" id="alert-1" role="alert">
          <button class="alert-close-btn" data-dismiss="alert-1"></button>
        </div>
      `;

      initializeAlerts();

      const btn = document.querySelector('.alert-close-btn');
      btn.click();

      const card = document.getElementById('alert-1');
      expect(card.classList.contains('fade-out')).toBe(true);
      // Flush the fade-out fallback cleanup inside the fake-timer domain so no
      // real timer can outlive the jsdom environment and fire post-teardown.
      vi.runAllTimers();
    } finally {
      vi.useRealTimers();
    }
  });

  it('gracefully handles initializeSupabaseRealtime with missing credentials', () => {
    expect(() => initializeSupabaseRealtime()).not.toThrow();
  });

  it('renders accessible alert container and dismisses via direct close button click in showClientSideAlert', () => {
    document.body.innerHTML = '';
    showClientSideAlert('Test notification message', 'error');

    const container = document.querySelector('.alert-container');
    expect(container).not.toBeNull();
    // Round-11 U4: the container must NOT be a live region — aria-atomic on
    // it re-announced every prior alert per new arrival. The announcement
    // contract rides on each card's role="alert" implicit live region.
    expect(container.hasAttribute('aria-live')).toBe(false);
    expect(container.hasAttribute('aria-atomic')).toBe(false);

    const card = container.querySelector('.alert-card');
    expect(card).not.toBeNull();
    expect(card.getAttribute('role')).toBe('alert');
    expect(card.querySelector('.alert-msg-span').textContent).toBe('Test notification message');

    const closeBtn = card.querySelector('.alert-close-btn');
    expect(closeBtn).not.toBeNull();
    closeBtn.dispatchEvent(new globalThis.MouseEvent('click', { bubbles: false }));
    expect(card.classList.contains('fade-out')).toBe(true);
  });

  it('strips legacy live-region attributes from pre-rendered alert containers', () => {
    // Server-rendered containers from before the U4 correction may still
    // carry the blast-inducing attributes: acquisition must neutralize them
    // so a mixed-deployment page cannot re-introduce the atomic re-read.
    document.body.innerHTML = '<div class="alert-container" aria-live="polite" aria-atomic="true"></div>';
    const container = document.querySelector('.alert-container');

    showClientSideAlert('New warning', 'warning');
    expect(container.hasAttribute('aria-live')).toBe(false);
    expect(container.hasAttribute('aria-atomic')).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// trapFocus
// ---------------------------------------------------------------------------
describe('trapFocus', () => {
  it('cycles focus from last element to first on forward Tab', () => {
    document.body.innerHTML = `
      <dialog id="test-dialog" open>
        <button id="first-btn">First</button>
        <button id="last-btn">Last</button>
      </dialog>
    `;
    const dialog = document.getElementById('test-dialog');
    const first = document.getElementById('first-btn');
    const last = document.getElementById('last-btn');
    last.focus();

    const event = new globalThis.KeyboardEvent('keydown', { key: 'Tab', shiftKey: false, cancelable: true });
    trapFocus(dialog, event);

    expect(document.activeElement).toBe(first);
  });

  it('cycles focus from first element to last on reverse Shift+Tab', () => {
    document.body.innerHTML = `
      <dialog id="test-dialog" open>
        <button id="first-btn">First</button>
        <button id="last-btn">Last</button>
      </dialog>
    `;
    const dialog = document.getElementById('test-dialog');
    const first = document.getElementById('first-btn');
    const last = document.getElementById('last-btn');
    first.focus();

    const event = new globalThis.KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, cancelable: true });
    trapFocus(dialog, event);

    expect(document.activeElement).toBe(last);
  });
});

// ---------------------------------------------------------------------------
// _updateTokenMetricCard
// ---------------------------------------------------------------------------
describe('_updateTokenMetricCard', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <div class="metrics-row">
        <div class="metric-card"></div>
        <div class="metric-card"></div>
        <div class="metric-card"></div>
        <div class="metric-card">
          <div class="token-value-text">0</div>
          <div class="token-sub-text"></div>
        </div>
      </div>
    `;
  });

  it('safely handles non-numeric stats without throwing', () => {
    expect(() => _updateTokenMetricCard({
      total_tokens: 100,
      prompt_tokens: null,
      candidates_tokens: undefined,
    })).not.toThrow();

    const tokenValue = document.querySelector('.token-value-text');
    expect(tokenValue.textContent).toBe('100');
  });
});

// ---------------------------------------------------------------------------
// Budget-cap reload guard — must never destroy unsaved editor content
// ---------------------------------------------------------------------------
describe('budget_exceeded reload guard', () => {
  const metricScaffold = () => {
    document.body.innerHTML = `
      <div class="metrics-row">
        <div class="metric-card"><span class="metric-value">$0.00</span><div class="metric-sub"><div class="budget-bar-fill" style="width:0%"></div></div></div>
        <div class="metric-card"><span class="metric-value">0</span></div>
        <div class="metric-card"><span id="active-tasks-count">0</span></div>
        <div class="metric-card"><span class="token-value-text">0</span><span class="token-sub-text"></span></div>
      </div>
    `;
  };

  beforeEach(() => {
    delete globalThis._reloadTriggered;
    delete globalThis.location;
    globalThis.location = { reload: vi.fn() };
  });

  afterEach(() => {
    delete globalThis._reloadTriggered;
  });

  const exceededStats = () => ({
    formatted_monthly_spent: '$99.00',
    percent_spent: 100,
    total_pages: 0,
    PENDING: 0, EXTRACTING: 0, REFINING: 0, EMBEDDING: 0,
    total_tokens: 0, prompt_tokens: 0, candidates_tokens: 0,
    budget_exceeded: true,
  });

  it('reloads to render the billing banner when no editor form exists', () => {
    metricScaffold();
    updateDashboardStats(exceededStats());
    expect(globalThis.location.reload).toHaveBeenCalledTimes(1);
  });

  it('never reloads while the editor form exists — unsaved edits survive', () => {
    metricScaffold();
    document.body.insertAdjacentHTML('beforeend', '<form id="editor-form"><textarea id="markdown-input">unsaved work</textarea></form>');
    updateDashboardStats(exceededStats());
    expect(globalThis.location.reload).not.toHaveBeenCalled();
    expect(globalThis._reloadTriggered).toBeUndefined();
  });
});

// ---------------------------------------------------------------------------
// RAG search re-entrancy guard — concurrent streams must not interleave
// ---------------------------------------------------------------------------
describe('RAG search re-entrancy guard', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <form id="rag-search-form">
        <input type="text" id="rag-query" value="epigraphy" />
        <button type="submit" id="rag-btn">Search</button>
      </form>
      <div id="rag-loader" style="display: none;">Searching...</div>
      <div id="rag-results-container" style="display: none;">
        <div id="rag-answer"></div>
        <ul id="rag-sources-list"></ul>
      </div>
    `;
    globalThis.fetch = vi.fn();
  });

  const neverResolvingStream = () => new Promise(() => {});

  it('ignores re-entrant submits while a search is in flight', async () => {
    initializeRAGSearch();
    globalThis.fetch.mockImplementation(neverResolvingStream);

    const form = document.getElementById('rag-search-form');
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await new Promise(resolve => setTimeout(resolve, 0));

    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
  });

  it('accepts a new search after the previous one completes', async () => {
    initializeRAGSearch();
    const encoder = new TextEncoder();
    const completedStream = () => new globalThis.ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode('data: {"done":true}\n\n'));
        controller.close();
      },
    });
    globalThis.fetch.mockImplementation(async () => ({ ok: true, body: completedStream() }));

    const form = document.getElementById('rag-search-form');
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await new Promise(resolve => setTimeout(resolve, 20));
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await new Promise(resolve => setTimeout(resolve, 20));

    expect(globalThis.fetch).toHaveBeenCalledTimes(2);
  });
});
describe('Alert id uniqueness and dismissal targeting', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
    // Freeze the clock: with real time, DOM work between creations can advance
    // the tick and let a timestamp-only implementation false-pass the
    // uniqueness assertion — the frozen clock makes the counter the only
    // possible source of distinctness.
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('assigns distinct ids to alerts raised in the same millisecond tick', () => {
    showClientSideAlert('first rejection', 'warning');
    showClientSideAlert('second rejection', 'warning');
    showClientSideAlert('third rejection', 'warning');
    const cards = Array.from(document.querySelectorAll('.alert-card'));
    expect(cards.length).toBe(3);
    const ids = cards.map(c => c.id);
    expect(new Set(ids).size).toBe(3);
  });

  it('dismisses only the clicked alert when several share the same tick', () => {
    // The delegated document-level listener is what resolves dismissal by id;
    // install it explicitly so the pin exercises the lookup even when run in
    // isolation (repeated initialization is effect-idempotent here: every
    // listener resolves the same correct card).
    initializeAlerts();
    showClientSideAlert('alpha', 'warning');
    showClientSideAlert('beta', 'warning');
    const cards = Array.from(document.querySelectorAll('.alert-card'));
    expect(cards.length).toBe(2);
    const secondBtn = cards[1].querySelector('.alert-close-btn');
    secondBtn.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    // The clicked card fades out; the other must be untouched.
    expect(cards[1].classList.contains('fade-out')).toBe(true);
    expect(cards[0].classList.contains('fade-out')).toBe(false);
  });
});

describe('ragStreamSupported pre-flight probe', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('returns false when Response bodies lack streaming readers', () => {
    vi.stubGlobal('Response', class {
      body = null;
    });
    expect(ragStreamSupported()).toBe(false);
  });

  it('returns false when the Response constructor throws', () => {
    vi.stubGlobal('Response', function () {
      throw new Error('no construction');
    });
    expect(ragStreamSupported()).toBe(false);
  });

  it('returns true when streaming bodies are constructible', () => {
    expect(typeof globalThis.TextDecoder).toBe('function');
    expect(ragStreamSupported()).toBe(true);
  });
});

describe('executeRagStream post-headers capability failure', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('aborts the in-flight request before falling back', async () => {
    let capturedSignal = null;
    vi.stubGlobal('fetch', vi.fn().mockImplementation(async (_url, options) => {
      capturedSignal = options?.signal;
      // Headers arrived fine, but the environment exposes no stream reader —
      // the exact double-spend trap: spend has started server-side.
      return { ok: true, body: null };
    }));

    await expect(executeRagStream('/api/v1/stream-query/?q=x', () => {}))
      .rejects.toBeInstanceOf(RagStreamUnavailableError);
    expect(capturedSignal).not.toBeNull();
    expect(capturedSignal.aborted).toBe(true);
  });
});

describe('fetchJsonWithTimeout', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('passes an abort signal and resolves with parsed json', async () => {
    let capturedSignal = null;
    stubJsonResponseFetch({ status: 'success' }, sig => { capturedSignal = sig; });

    const { response, data } = await fetchJsonWithTimeout('/x', { method: 'POST' });
    expect(response.ok).toBe(true);
    expect(data).toEqual({ status: 'success' });
    expect(capturedSignal).toBeInstanceOf(AbortSignal);
    expect(capturedSignal.aborted).toBe(false);
  });

  it('aborts a stalled connection at the timeout boundary', async () => {
    stubStalledFetch();

    const pending = fetchJsonWithTimeout('/stall');
    const assertion = expect(pending).rejects.toThrow(/timed out/i);
    await vi.advanceTimersByTimeAsync(30000);
    await assertion;
  });

  it('does not abort responsive connections before the timeout', async () => {
    stubJsonResponseFetch({ pairs: [] }, sig => expect(sig?.aborted).toBe(false));
    const pending = fetchJsonWithTimeout('/slow-but-alive');
    await vi.advanceTimersByTimeAsync(29999);
    const { data } = await pending;
    expect(data).toEqual({ pairs: [] });
  });

  it('propagates the watchdog abort when json consumption stalls mid-body', async () => {
    // The sharpest stall shape: headers arrive (fetch resolves) but the body
    // never completes. Suppressing this abort would hand callers a
    // success-shaped HTTP 200 with null data — empty results rendered as truth.
    stubMidBodyStallFetch();
    const pending = fetchJsonWithTimeout('/headers-then-stall');
    const assertion = expect(pending).rejects.toThrow(/timed out/i);
    await vi.advanceTimersByTimeAsync(30000);
    await assertion;
  });

  it('treats genuine non-JSON bodies as null data without throwing', async () => {
    // The fallback the inner catch exists for: a live, responsive connection
    // whose body simply is not JSON must reach the caller's error path as
    // null data, not as a transport failure.
    stubNonJsonBodyFetch();
    const { response, data } = await fetchJsonWithTimeout('/not-json');
    expect(response.ok).toBe(true);
    expect(data).toBeNull();
  });

  it('propagates mid-body network errors instead of swallowing them as null data', async () => {
    // A connection reset during the body read rejects json() with a
    // non-SyntaxError while the watchdog has not fired. Swallowing it into
    // the non-JSON fallback would render a network failure as empty results
    // (success-shaped HTTP 200 with null data).
    stubMidBodyNetworkErrorFetch();
    await expect(fetchJsonWithTimeout('/reset-mid-body')).rejects.toThrow('terminated');
  });

  it('executeRagFetch propagates mid-body network errors rather than misreporting them', async () => {
    // Same narrowing in the RAG fallback: a mid-body reset must reach the
    // caller's transport-error translation (TypeError → network copy), not
    // degrade into the generic vector-search error as null data would.
    stubMidBodyNetworkErrorFetch();
    const err = await executeRagFetch('/rag').catch(e => e);
    expect(err).toBeInstanceOf(TypeError);
    expect(err.message).toBe('terminated');
  });

  it('executeRagFetch keeps the non-JSON fallback on the error path', async () => {
    // The SyntaxError-only fallback is preserved: a non-JSON body yields
    // null data, which the common error path reports as the generic search
    // failure rather than a transport error.
    stubNonJsonBodyFetch();
    await expect(executeRagFetch('/rag')).rejects.toThrow('An error occurred during vector search.');
  });
});

function wireCompileButton() {
  document.body.innerHTML = `
    <form id="rag-search-form"><input id="rag-query"></form>
    <div id="rag-results"></div>
    <button class="btn-compile-kb" data-compile-url="/api/v1/compile-markdown/">Compile</button>
  `;
  initializeRAGSearch();
}

describe('compile-KB multi-part download', () => {
  // Captured at module evaluation, before any suite runs: several suites
  // replace globalThis.location with incomplete fakes and the restore chain
  // is not airtight, so ambient location is not a safe dependency.
  const pristineLocation = globalThis.location;

  beforeEach(() => {
    // The stall-pin suites arm fake timers; the compile handler awaits a real
    // fetch round-trip, so this suite must pin real timers explicitly.
    vi.useRealTimers();
    delete globalThis.location;
    globalThis.location = pristineLocation;
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    document.body.innerHTML = '';
  });


  it('downloads a single zip archive for multi-part bundles', async () => {
    // Browser multi-download protection silently drops programmatic downloads
    // beyond the first — a multi-part bundle must be exactly one zip click.
    const clicks = await clickCompileAndCaptureDownloads(3);

    expect(clicks.length).toBe(1);
    expect(clicks[0].download).toBe('korda_kb_bundle.zip');
    expect(clicks[0].href).toContain('part=all');
  });

  it('keeps the plain markdown download for single-part bundles', async () => {
    const clicks = await clickCompileAndCaptureDownloads(1);

    expect(clicks.length).toBe(1);
    expect(clicks[0].download).toBe('korda_kb_part_1.md');
    expect(clicks[0].href).toContain('part=1');
    expect(clicks[0].href).not.toContain('part=all');
  });
});


describe('round-15 REALTIME-F3 absent-document messaging', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
    delete globalThis._reloadTriggered;
  });

  it('owners see the deletion truth; viewers see the scope truth', () => {
    // Exercise through the public surface: an empty complete snapshot puts
    // the detail page's document into the absent path.
    delete globalThis.location;
    globalThis.location = { pathname: '/document/doc-1/', reload: vi.fn() };
    // Owner: mutation control present -> deletion message
    document.body.innerHTML = '<div class="timeline-container"></div><button class="btn-retry-doc"></button>';
    updateDocumentDetailScreen({ documents: [], documents_complete: true });
    expect(document.getElementById('document-removed-notice').textContent).toMatch(/was deleted/);

    // Viewer: no mutation controls -> scope-honest message, no false deletion claim
    document.body.innerHTML = '<div class="timeline-container"></div>';
    updateDocumentDetailScreen({ documents: [], documents_complete: true });
    const notice = document.getElementById('document-removed-notice');
    expect(notice.textContent).toMatch(/no longer visible/);
    expect(notice.textContent).not.toMatch(/was deleted — it no longer exists/);
  });
});

describe('round-17 dashpoll reconciliation', () => {
  beforeEach(() => {
    document.body.innerHTML = '<div class="files-panel"><table><tbody></tbody></table></div>';
    delete globalThis._reloadTriggered;
  });

  const seedRow = (id, status) => {
    const tbody = document.querySelector('tbody');
    tbody.innerHTML = `<tr data-doc-id="${id}" data-status="${status}"><td></td><td></td><td></td><td><div></div></td><td></td><td></td></tr>`;
  };

  it('F3: batch terminal transitions fire at most one reload per page', () => {
    // Two rows go terminal in the same poll pass — the pre-fix path called
    // location.reload() once per row in a single tick.
    const reload = vi.fn();
    vi.stubGlobal('location', { reload, search: '' });
    const tbody = document.querySelector('tbody');
    tbody.innerHTML = [1, 2].map((i) => `<tr data-doc-id="${i}" data-status="EXTRACTING"><td></td><td></td><td></td><td><div></div></td><td></td><td></td></tr>`).join('');
    updateDocumentsTable([
      { id: '1', status: 'COMPLETED' },
      { id: '2', status: 'COMPLETED' },
    ], true, ['1', '2']);
    expect(reload.mock.calls.length).toBeLessThanOrEqual(1);
    expect(globalThis._reloadTriggered).toBe(true);
  });

  it('F4: terminal-to-inflight transition also reloads for the action set', () => {
    // A retry issued from another device flips FAILED back to PENDING: the
    // row must reload so the cancel affordance appears — the badge-only
    // update leaves a processing document without one.
    const reload = vi.fn();
    vi.stubGlobal('location', { reload, search: '' });
    seedRow('9', 'FAILED');
    updateDocumentsTable([{ id: '9', status: 'PENDING' }], true, ['9']);
    expect(reload).toHaveBeenCalled();
  });

  it('F4: in-flight to in-flight progression never reloads', () => {
    // EXTRACTING→REFINING is ordinary pipeline progress inside the same
    // action set — reloading for it would churn the page constantly.
    const reload = vi.fn();
    vi.stubGlobal('location', { reload, search: '' });
    seedRow('9', 'EXTRACTING');
    updateDocumentsTable([{ id: '9', status: 'REFINING' }], true, ['9']);
    expect(reload).not.toHaveBeenCalled();
  });

  it('F7: new-document detection fires even when the window is capped', () => {
    // complete=false means rows exist beyond the probe window — it must NOT
    // suppress detection of a genuinely new in-window document. Ordering is
    // created_at DESC: new uploads prepend, so they are always in-window.
    const reload = vi.fn();
    vi.stubGlobal('location', { reload, search: '' });
    updateDocumentsTable([{ id: 'brand-new' }], false, ['brand-new']);
    expect(reload).toHaveBeenCalled();
  });

  it('F1: indexed lookup resolves rows identically to the scan', () => {
    // Behavior-preservation pin: the Map-indexed path must resolve the same
    // row the iterative scan did, including the checkbox fallback leg.
    seedRow('42', 'PENDING');
    updateDocumentsTable([{ id: '42', status: 'PENDING' }], true, ['42']);
    const row = document.querySelector('tr[data-doc-id="42"]');
    expect(row.dataset.status).toBe('PENDING');
  });
});

describe('round-17 session-expiry adjudication', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('isSessionExpiryResponse detects the redirect-to-login chain', () => {
    const resp = { redirected: true, url: 'https://korda.fainko.my.id/login/?next=/document/x/save/', ok: true };
    expect(isSessionExpiryResponse(resp, null)).toBe(true);
  });

  it('isSessionExpiryResponse detects null-data success on JSON endpoints', () => {
    // The weaker signal: a 2xx whose body parsed to nothing is the login
    // HTML — legitimate success on these lanes is always JSON.
    const resp = { redirected: false, ok: true, url: 'https://korda.fainko.my.id/api/x' };
    expect(isSessionExpiryResponse(resp, null)).toBe(true);
  });

  it('isSessionExpiryResponse never convicts genuine JSON success', () => {
    const resp = { redirected: false, ok: true, url: 'https://korda.fainko.my.id/api/x' };
    expect(isSessionExpiryResponse(resp, { crystal: { status: 'active' } })).toBe(false);
    expect(isSessionExpiryResponse(resp, { evidence: [] })).toBe(false);
  });

  it('isSessionExpiryResponse never convicts honest errors', () => {
    const resp = { redirected: false, ok: false, url: 'https://korda.fainko.my.id/api/x' };
    expect(isSessionExpiryResponse(resp, null)).toBe(false);
  });

  it('notifySessionExpired surfaces the persistent dead-session alert', () => {
    // The dead-session UX contract: one persistent alert, error-tier, so a
    // frozen page is never mistaken for a live one.
    notifySessionExpired();
    const container = document.querySelector('.alert-container');
    expect(container).not.toBeNull();
    expect(container.textContent).toContain('Session expired');
  });

  it('notifySessionExpired dedupes repeated terminal notifications', () => {
    // Poller terminal-401 and heartbeat terminal-401 can both fire before
    // their stop-latches engage — each unguarded call appended another
    // permanent card (review thread correction on PR #627).
    notifySessionExpired();
    notifySessionExpired();
    notifySessionExpired();
    const cards = document.querySelectorAll('.session-expired-alert');
    expect(cards.length).toBe(1);
  });

  it('SESSION_EXPIRY_COPY is honest about persistence', () => {
    // The copy promises nothing was saved — the whole point of the lane is
    // that a dead session can never have persisted anything.
    expect(SESSION_EXPIRY_COPY).toContain('Nothing was saved');
  });

  it('isSessionExpiryResponse tolerates trailing-slash endpoint redirects', () => {
    // A legitimate same-endpoint redirect (slash normalization) must not
    // convict — only landing on the login path is evidence.
    const resp = { redirected: true, url: 'https://korda.fainko.my.id/api/documents/status/', ok: true };
    expect(isSessionExpiryResponse(resp, { documents: [] })).toBe(false);
  });
});

describe('round-18 upload filter parity', () => {
  function fileNamed(name, size = 100) {
    return { name, size };
  }

  it('UPLOAD-F6: punctuation-only stems are rejected client-side, mirroring the server rule', () => {
    // The pre-fix gap let ---.pdf pass the client gate and fail only after
    // the bytes crossed the wire. Underscores/hyphens become spaces server-
    // side, so a stem of pure separators is meaningless.
    const result = filterUploadFiles([fileNamed('---.pdf'), fileNamed('real-doc.pdf')]);
    expect(result.map((f) => f.name)).toEqual(['real-doc.pdf']);
  });

  it('UPLOAD-F6: punctuation that is NOT separator-normalized survives, matching the server', () => {
    // !!!.pdf does NOT empty under the underscore/hyphen transform — the
    // server accepts it, so the client must too (parity, not strictness).
    const result = filterUploadFiles([fileNamed('!!!.pdf')]);
    expect(result).toHaveLength(1);
  });

  it('UPLOAD-F7: the count cap is announced before byte accounting runs', () => {
    // Adjudication note: the acceptance SET is invariant under either
    // ordering (bytes accumulate in submission order either way) — the real
    // defect was alert noise: byte-budget rejection alerts fired for files
    // the count cap was going to drop anyway, misdirecting the user's
    // remediation. Count-cap precedence means the cap alert fires once and
    // byte alerts only concern files that will actually submit.
    document.body.innerHTML = '';
    const files = [];
    for (let i = 0; i < 21; i++) files.push(fileNamed(`doc-${i}.pdf`, 2 * 1024 * 1024));
    const result = filterUploadFiles(files);
    expect(result.length).toBe(15);
    expect(document.body.textContent).toContain('maximum 20 files per batch');
  });
});

describe('round-18 rag citation hygiene', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <form id="rag-search-form">
        <input type="text" id="rag-query" value="test query" />
        <button type="submit" id="rag-btn">Search</button>
      </form>
      <div id="rag-loader" style="display: none;">Searching...</div>
      <div id="rag-results-container" style="display: none;">
        <div id="rag-answer"></div>
        <div id="rag-sources"><ul id="rag-sources-list"><li>STALE CITATION</li></ul></div>
      </div>
      <input type="checkbox" class="doc-selector" value="doc-1" checked />
    `;
    globalThis.fetch = vi.fn().mockImplementation(() => new Promise(() => {}));
  });

  it('RAG-F3: submitting a new query clears the previous citations immediately', async () => {
    // Pre-fix the sources list survived the answer clear — a failed or
    // in-flight new query left the stale citations reading as if they
    // grounded whatever state the pane showed.
    initializeRAGSearch();
    const form = document.getElementById('rag-search-form');
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await new Promise((r) => setTimeout(r, 0));
    expect(document.getElementById('rag-sources-list').innerHTML).toBe('');
    expect(document.getElementById('rag-sources').style.display).toBe('none');
  });
});
