/**
 * document_detail.js unit tests — SFT preview modal fetch behavior.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';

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
    vi.stubGlobal('fetch', vi.fn().mockImplementation(async (_url, options) => {
      capturedSignal = options?.signal;
      return { ok: true, json: async () => ({ pairs: [] }) };
    }));

    await loadPairsIntoModal(previewBtn, modalBody);
    expect(capturedSignal).toBeInstanceOf(AbortSignal);
    expect(capturedSignal.aborted).toBe(false);
  });

  it('surfaces an error instead of wedging on a stalled connection', async () => {
    vi.stubGlobal('fetch', vi.fn().mockImplementation((_url, options) => new Promise((_resolve, reject) => {
      options?.signal?.addEventListener('abort', () => {
        const err = new Error('The operation was aborted');
        err.name = 'AbortError';
        reject(err);
      });
    })));

    const pending = loadPairsIntoModal(previewBtn, modalBody);
    await vi.advanceTimersByTimeAsync(30000);
    await pending;
    // The loading state must be replaced by the error surface.
    expect(modalBody.innerHTML).not.toContain('Loading dataset pairs');
    expect(modalBody.style.color).toBe('rgb(239, 68, 68)');
  });

  it('renders pair cards for a responsive fetch', async () => {
    vi.stubGlobal('fetch', vi.fn().mockImplementation(async () => ({
      ok: true,
      json: async () => ({ pairs: [{ prompt: 'q', completion: 'a', metadata: { page_number: 2 } }] }),
    })));

    await loadPairsIntoModal(previewBtn, modalBody);
    expect(modalBody.querySelector('.dd-pair-card')).not.toBeNull();
    expect(modalBody.textContent).toContain('PAIR #1');
  });
});
