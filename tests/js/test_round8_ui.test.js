/**
 * Audit round-8 batch regression pins.
 *
 * M5 — cached RAG citations carry chunk_index null by design; the renderer
 *      must omit the coordinate rather than fabricate a phantom "Chunk: #1".
 * M6 — a complete status snapshot lacking the open detail document means
 *      deletion: persistent non-dismissible notice + disabled mutation
 *      controls, without reloading away the user's unsaved edits.
 * M9 — poll-pruned library rows take their checkboxes with them; the
 *      selection affordance must resync after the deferred removal.
 * L4 — the quiz recall-rating fetch must be stall-bounded so a connection
 *      that never settles cannot latch the confidence buttons disabled.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';

import {
  initializeRAGSearch,
  toggleExportFooter,
  updateDocumentsTable,
  updateDocumentDetailScreen,
} from '../../static/js/main.js';

import { buildFsrsRatingBar } from '../../static/js/quiz_runner.js';

// Shared harness: SSE probe declines (body null) so the JSON fallback
// renders the given sources through renderRagSources.
async function submitJsonFallbackRag(sources) {
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce({ ok: true, body: null })
    .mockResolvedValueOnce({
      ok: true,
      json: async () => ({ answer_html: '<p>answer</p>', sources }),
    }));
  initializeRAGSearch();
  document.getElementById('rag-search-form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  await new Promise(resolve => setTimeout(resolve, 0));
}

function buildLibraryDom(filterValue) {
  document.body.innerHTML = `
    <div class="table-filter-wrapper">
      <input type="text" id="table-filter" value="${filterValue}">
    </div>
    <div id="export-actions-bar">
      <span id="selected-count">0</span>
    </div>
    <div class="files-panel">
      <table>
        <tbody>
          <tr data-doc-id="1" data-status="COMPLETED">
            <td><input type="checkbox" class="doc-selector" checked></td>
            <td>Document Alpha</td>
            <td>Author One</td>
            <td class="cost-cell"><div>$0.00</div></td>
            <td class="status-cell"></td>
          </tr>
        </tbody>
      </table>
    </div>
  `;
  // Establish the pre-poll truth: the row is selected, the bar counts it.
  toggleExportFooter();
}

function clickRating(bar, index) {
  const buttons = bar.querySelectorAll('button');
  buttons[index].click();
  return buttons;
}

// ---------------------------------------------------------------------------
// M5 — fabricated RAG citation coordinate
// ---------------------------------------------------------------------------
describe('M5: RAG citation coordinates', () => {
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
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });


  it('omits the chunk coordinate for cached citations carrying chunk_index null', async () => {
    // The backend deliberately emits null coordinates for cached semantic
    // hits (rag_cache retains only source UUIDs) — Number(null) is 0, so the
    // old unconditional render showed a phantom "Chunk: #1" the grounding
    // never produced.
    await submitJsonFallbackRag([
      { uuid: 'doc-uuid-1', title: 'Cached Doc', language: 'en', chunk_index: null },
    ]);

    const li = document.querySelector('#rag-sources-list li');
    expect(li.textContent).toContain('Cached Doc');
    expect(li.textContent).not.toContain('Chunk');
    // Formatting coherence: no dangling comma or stranded separator where
    // the coordinate used to sit — the parenthetical closes cleanly.
    expect(li.textContent).toBe('Cached Doc (Lang: en)');
  });

  it('omits the coordinate when chunk_index is absent from the payload entirely', async () => {
    await submitJsonFallbackRag([
      { uuid: 'doc-uuid-1', title: 'Sparse Doc', language: 'la' },
    ]);

    const li = document.querySelector('#rag-sources-list li');
    expect(li.textContent).not.toContain('Chunk');
    expect(li.textContent).toBe('Sparse Doc (Lang: la)');
  });

  it('still renders the coordinate for live hits carrying a genuine integer', async () => {
    await submitJsonFallbackRag([
      { uuid: 'doc-uuid-2', title: 'Live Doc', language: 'en', chunk_index: 4 },
    ]);

    const li = document.querySelector('#rag-sources-list li');
    expect(li.textContent).toContain('Chunk: #5');
    expect(li.textContent).toBe('Live Doc (Lang: en, Chunk: #5)');
  });

  it('renders mixed cached and live citations independently', async () => {
    await submitJsonFallbackRag([
      { uuid: 'doc-uuid-live', title: 'Live Hit', language: 'en', chunk_index: 0 },
      { uuid: 'doc-uuid-cached', title: 'Cached Hit', language: 'en', chunk_index: null },
    ]);

    const items = document.querySelectorAll('#rag-sources-list li');
    expect(items).toHaveLength(2);
    expect(items[0].textContent).toBe('Live Hit (Lang: en, Chunk: #1)');
    expect(items[1].textContent).toBe('Cached Hit (Lang: en)');
  });
});

// ---------------------------------------------------------------------------
// M6 — deleted-document detail page stays live indefinitely
// ---------------------------------------------------------------------------
describe('M6: detail page deletion adjudication', () => {
  let originalLocation;

  beforeEach(() => {
    originalLocation = globalThis.location;
    delete globalThis.location;
    globalThis.location = {
      reload: vi.fn(),
      pathname: '/document/doc-uuid-123/',
      search: '',
      href: 'http://localhost/document/doc-uuid-123/',
    };
    document.body.innerHTML = `
      <div class="timeline-container">
        <div class="timeline-step"></div><div class="timeline-step"></div>
        <div class="timeline-step"></div><div class="timeline-step"></div>
      </div>
      <button type="button" class="btn-retry-doc" data-doc-id="doc-uuid-123" data-status="COMPLETED">Restart Curation</button>
      <button type="button" class="btn-cancel-doc" data-doc-id="doc-uuid-123">Stop Processing</button>
      <form id="delete-document-form" action="/document/doc-uuid-123/delete/" method="post">
        <button type="submit" aria-label="Delete Document My Paper">Delete Document</button>
      </form>
      <form id="editor-form">
        <textarea id="markdown-input">unsaved user work</textarea>
        <button type="submit" class="btn-save-curation">Save Curation</button>
      </form>
    `;
  });

  afterEach(() => {
    delete globalThis.location;
    globalThis.location = originalLocation;
  });

  it('shows a persistent non-dismissible notice and disables mutation controls on a complete snapshot lacking the doc', () => {
    updateDocumentDetailScreen({ documents: [], documents_complete: true });

    const notice = document.getElementById('document-removed-notice');
    expect(notice).not.toBeNull();
    expect(notice.getAttribute('role')).toBe('alert');
    expect(notice.textContent).toContain('deleted');
    // Non-dismissible by construction: no close button and no data-dismiss
    // hook the delegated alert dismissal listener could resolve.
    expect(notice.querySelector('.alert-close-btn')).toBeNull();
    expect(notice.querySelector('[data-dismiss]')).toBeNull();

    // Every mutation commit-path is closed: save, restart, cancel, delete.
    expect(document.querySelector('.btn-save-curation').disabled).toBe(true);
    expect(document.querySelector('.btn-retry-doc').disabled).toBe(true);
    expect(document.querySelector('.btn-cancel-doc').disabled).toBe(true);
    expect(document.querySelector('#delete-document-form button[type="submit"]').disabled).toBe(true);

    // No hard redirect/reload — and the editor's unsaved content survives.
    expect(globalThis.location.reload).not.toHaveBeenCalled();
    const textarea = document.getElementById('markdown-input');
    expect(textarea.value).toBe('unsaved user work');
    expect(textarea.disabled).toBe(false);
  });

  it('does nothing on an incomplete (capped) snapshot lacking the doc', () => {
    // Partial data is not authoritative: a snapshot-capped response can omit
    // the open document without it being deleted, so absence there must
    // remain a silent no-op.
    updateDocumentDetailScreen({ documents: [], documents_complete: false });

    expect(document.getElementById('document-removed-notice')).toBeNull();
    expect(document.querySelector('.btn-save-curation').disabled).toBe(false);
    expect(document.querySelector('.btn-retry-doc').disabled).toBe(false);
    expect(document.querySelector('#delete-document-form button[type="submit"]').disabled).toBe(false);
  });

  it('does nothing when the snapshot omits the completeness key', () => {
    updateDocumentDetailScreen({ documents: [] });

    expect(document.getElementById('document-removed-notice')).toBeNull();
    expect(document.querySelector('.btn-save-curation').disabled).toBe(false);
  });

  it('raises the notice exactly once across repeated poll cycles', () => {
    updateDocumentDetailScreen({ documents: [], documents_complete: true });
    updateDocumentDetailScreen({ documents: [], documents_complete: true });

    expect(document.querySelectorAll('#document-removed-notice')).toHaveLength(1);
  });

  it('leaves the page untouched when the document is present in a complete snapshot', () => {
    updateDocumentDetailScreen({
      documents: [{ uuid: 'doc-uuid-123', status: 'COMPLETED', status_display: 'Completed', formatted_cost: '$0.10' }],
      documents_complete: true,
    });

    expect(document.getElementById('document-removed-notice')).toBeNull();
    expect(document.querySelector('.btn-save-curation').disabled).toBe(false);
    expect(globalThis.location.reload).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// M9 — stale selection count after poll-driven row removal
// ---------------------------------------------------------------------------
describe('M9: poll-pruned rows resync the selection affordance', () => {

  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('zeroes and hides the selection affordance when the poll prunes the last selected row (no filter)', () => {
    buildLibraryDom('');
    expect(document.getElementById('selected-count').textContent).toBe('1');
    expect(document.getElementById('export-actions-bar').classList.contains('visible')).toBe(true);

    // A complete snapshot that no longer contains the document: deletion.
    updateDocumentsTable([], true);
    vi.advanceTimersByTime(400);

    expect(document.querySelector('tr[data-doc-id="1"]')).toBeNull();
    expect(document.getElementById('selected-count').textContent).toBe('0');
    expect(document.getElementById('export-actions-bar').classList.contains('visible')).toBe(false);
  });

  it('resyncs under a non-empty filter that keeps the pruned row visible until removal', () => {
    // The filter matches the row's title, so applyLibraryFilter keeps it
    // visible — its synchronous toggleExportFooter still counts the faded
    // row because the removal is deferred. Only the deferred resync can
    // correct the count.
    buildLibraryDom('Alpha');

    updateDocumentsTable([], true);
    vi.advanceTimersByTime(400);

    expect(document.querySelector('tr[data-doc-id="1"]')).toBeNull();
    expect(document.getElementById('selected-count').textContent).toBe('0');
    expect(document.getElementById('export-actions-bar').classList.contains('visible')).toBe(false);
  });

  it('keeps the count honest when only the unselected row is pruned', () => {
    // Counterfactual control: pruning must not destroy legitimate counts.
    buildLibraryDom('');
    const tbody = document.querySelector('tbody');
    tbody.insertAdjacentHTML('beforeend', `
      <tr data-doc-id="2" data-status="COMPLETED">
        <td><input type="checkbox" class="doc-selector" checked></td>
        <td>Document Beta</td>
        <td>Author Two</td>
        <td class="cost-cell"><div>$0.00</div></td>
        <td class="status-cell"></td>
      </tr>
    `);
    toggleExportFooter();
    expect(document.getElementById('selected-count').textContent).toBe('2');

    // The snapshot retains document 2 — only row 1 is pruned.
    updateDocumentsTable([{ id: 2, uuid: 'u2', status: 'COMPLETED', status_display: 'Completed' }], true);
    vi.advanceTimersByTime(400);

    expect(document.querySelector('tr[data-doc-id="1"]')).toBeNull();
    expect(document.querySelector('tr[data-doc-id="2"]')).not.toBeNull();
    expect(document.getElementById('selected-count').textContent).toBe('1');
    expect(document.getElementById('export-actions-bar').classList.contains('visible')).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// L4 — quiz rating buttons permanently disabled by a stalled rating fetch
// ---------------------------------------------------------------------------
describe('L4: recall rating fetch is stall-bounded', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });


  it('times out a fetch that never settles, re-enables the buttons, and surfaces retryable copy', async () => {
    vi.useFakeTimers();
    try {
      // The stall shape: the connection accepts but never emits bytes. The
      // promise settles ONLY if the caller passes an abort signal that fires —
      // without timeout wiring it pends forever, which is exactly the wedge.
      const stalledFetch = vi.fn().mockImplementation((_url, init) => new Promise((_resolve, reject) => {
        if (init?.signal) {
          init.signal.addEventListener('abort', () => {
            const err = new Error('The operation was aborted');
            err.name = 'AbortError';
            reject(err);
          });
        }
      }));
      vi.stubGlobal('fetch', stalledFetch);

      const bar = buildFsrsRatingBar('sess-1', 'item-1', '/rate/');
      document.body.appendChild(bar);
      const buttons = clickRating(bar, 2); // '3 Good'

      // In flight: every confidence button is disabled.
      expect(stalledFetch).toHaveBeenCalledTimes(1);
      expect([...buttons].every(b => b.disabled)).toBe(true);

      // Just before the bound the stall must still be in flight — no copy yet.
      await vi.advanceTimersByTimeAsync(29000);
      const status = bar.querySelector('[aria-live]');
      expect(status.textContent).not.toContain('timed out');
      expect([...buttons].every(b => b.disabled)).toBe(true);

      // Crossing the 30s bound: the watchdog aborts, the buttons release,
      // and retryable timeout copy surfaces in the bar's live status.
      await vi.advanceTimersByTimeAsync(2000);
      expect([...buttons].every(b => b.disabled)).toBe(false);
      expect(status.textContent).toContain('timed out');
      expect(status.textContent).toContain('retry');
      expect(bar.hasAttribute('aria-busy')).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it('passes an abort signal to the rating fetch even on the fast path', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({ status: 'ok', item_id: 'item-1', rating: 3 }) }));

    const bar = buildFsrsRatingBar('sess-1', 'item-1', '/rate/');
    document.body.appendChild(bar);
    clickRating(bar, 0);
    await vi.waitFor(() => expect(bar.querySelector('[aria-live]').textContent).toContain('Scheduled'));

    const [, init] = fetch.mock.calls[0];
    expect(init.signal).toBeInstanceOf(AbortSignal);
    expect(init.signal.aborted).toBe(false);
  });

  it('rates successfully on a normal fast response', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({ status: 'ok', item_id: 'item-1', rating: 3 }) }));

    const bar = buildFsrsRatingBar('sess-1', 'item-1', '/rate/');
    document.body.appendChild(bar);
    const buttons = clickRating(bar, 3); // '4 Easy'

    await vi.waitFor(() => expect(bar.querySelector('[aria-live]').textContent).toBe('Scheduled (4 Easy)'));
    expect(buttons[3].getAttribute('aria-pressed')).toBe('true');
    expect(buttons[0].getAttribute('aria-pressed')).toBe('false');
    expect([...buttons].every(b => b.disabled)).toBe(false);
  });

  it('keeps the non-timeout failure copy for server rejections', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false }));

    const bar = buildFsrsRatingBar('sess-1', 'item-1', '/rate/');
    document.body.appendChild(bar);
    const buttons = clickRating(bar, 1);

    await vi.waitFor(() => expect(bar.querySelector('[aria-live]').textContent).toBe('Could not update recall rating.'));
    expect([...buttons].every(b => b.disabled)).toBe(false);
  });
});
