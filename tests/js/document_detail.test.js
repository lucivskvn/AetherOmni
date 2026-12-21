/**
 * document_detail.js unit tests — SFT preview modal fetch behavior.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';

import { stubStalledFetch, stubJsonResponseFetch, stubMidBodyStallFetch } from './fetch_stall_helpers.js';

import {
  loadPairsIntoModal,
} from '../../static/js/document_detail.js';

describe('loadPairsIntoModal stall-bounded fetch', () => {
  let modalBody;
  let previewBtn;

  beforeEach(() => {
    vi.useFakeTimers();
    document.body.innerHTML = '<div id="modal-body"></div><button data-preview-url="/preview/x"></button>';
    modalBody = document.getElementById('modal-body');
    previewBtn = document.querySelector('button');
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('passes an abort signal to the preview fetch', async () => {
    let capturedSignal = null;
    stubJsonResponseFetch({ pairs: [] }, sig => { capturedSignal = sig; });

    await loadPairsIntoModal(previewBtn, modalBody);
    expect(capturedSignal).toBeInstanceOf(AbortSignal);
    expect(capturedSignal.aborted).toBe(false);
  });

  it('surfaces an error instead of wedging on a stalled connection', async () => {
    stubStalledFetch();

    const pending = loadPairsIntoModal(previewBtn, modalBody);
    await vi.advanceTimersByTimeAsync(30000);
    await pending;
    // The loading state must be replaced by the error surface.
    expect(modalBody.innerHTML).not.toContain('Loading dataset pairs');
    expect(modalBody.style.color).toBe('rgb(239, 68, 68)');
  });

  it('reports a mid-body stall as a timeout, not an HTTP artifact', async () => {
    // Headers arrive fine but the body stalls: the watchdog abort must surface
    // timeout copy, never the meaningless "Server returned HTTP 200" that a
    // swallowed abort would produce.
    stubMidBodyStallFetch();

    const pending = loadPairsIntoModal(previewBtn, modalBody);
    await vi.advanceTimersByTimeAsync(30000);
    await pending;
    expect(modalBody.textContent).toContain('timed out');
    expect(modalBody.textContent).not.toContain('HTTP 200');
  });

  it('renders pair cards for a responsive fetch', async () => {
    stubJsonResponseFetch({ pairs: [{ prompt: 'q', completion: 'a', metadata: { page_number: 2 } }] });

    await loadPairsIntoModal(previewBtn, modalBody);
    expect(modalBody.querySelector('.dd-pair-card')).not.toBeNull();
    expect(modalBody.textContent).toContain('PAIR #1');
  });
});
