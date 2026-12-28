/**
 * document_detail.js — SFT dataset-pairs preview modal on the document
 * detail page. The preview endpoint arrives as data-preview-url on the
 * trigger button (plumbed by the template before extraction).
 *
 * Pair cards are built with DOM construction + textContent rather than
 * escape-then-interpolate innerHTML: user-controlled document content
 * never enters an HTML parsing context at all.
 */

const MODAL_PROMPT_HTML = '<div class="js-empty-state">Click "Inspect Dataset Pairs" to load prompt-completion pairs.</div>';
const MODAL_LOADING_HTML = '<div class="js-empty-state">Loading dataset pairs...</div>';
const MODAL_EMPTY_HTML = '<div class="js-empty-state">No dataset pairs generated yet for this document.</div>';

function extractPairText(p) {
    const rawQ = p.prompt || (p.messages?.[1] ? p.messages[1].content : 'Question');
    const rawA = p.completion || (p.messages?.[2] ? p.messages[2].content : 'Answer');
    return { rawQ, rawA };
}

function buildPairCard(p, idx) {
    const { rawQ, rawA } = extractPairText(p);
    const page = Number(p.metadata?.page_number) || 1;
    const anchor = String(p.metadata?.anchor_id || `page-${page}`);

    const card = document.createElement('div');
    card.className = 'dd-pair-card';

    const head = document.createElement('div');
    head.className = 'dd-pair-head';

    const title = document.createElement('span');
    title.textContent = `PAIR #${idx + 1} (Page ${page})`;
    const anchorSpan = document.createElement('span');
    anchorSpan.className = 'dd-pair-anchor';
    anchorSpan.textContent = `#${anchor}`;
    head.appendChild(title);
    head.appendChild(anchorSpan);
    card.appendChild(head);

    const qDiv = document.createElement('div');
    qDiv.className = 'dd-pair-q';
    qDiv.textContent = String(rawQ ?? '');
    card.appendChild(qDiv);

    const aDiv = document.createElement('div');
    aDiv.className = 'dd-pair-a';
    aDiv.textContent = String(rawA ?? '');
    card.appendChild(aDiv);

    return card;
}

function announceModalOutcome(message) {
    const status = document.getElementById('sft-modal-status');
    if (!status) return;
    // Clear-then-set forces re-announcement when consecutive loads end with
    // identical copy (live regions dedupe unchanged textContent).
    status.textContent = '';
    status.textContent = message;
}

function showModalError(modalBody, err) {
    modalBody.textContent = `Failed to load preview: ${String(err?.message || 'Unexpected error')}`;
    announceModalOutcome(modalBody.textContent);
    // Targeted properties only — assigning cssText here would erase
    // the layout styles (max-height/overflow/flex) permanently,
    // because the close handler restores content but not styles.
    modalBody.style.textAlign = 'center';
    modalBody.style.padding = '24px';
    modalBody.style.color = '#ef4444';
}

async function loadPairsIntoModal(previewBtn, modalBody) {
    modalBody.innerHTML = MODAL_LOADING_HTML;
    announceModalOutcome('Loading dataset pairs.');
    // Stall-bounded like every other control: a connection that never delivers
    // would otherwise leave the modal on its loading state indefinitely with
    // no error surface. The body is consumed inside the timeout window.
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 30000);
    try {
        const url = previewBtn.dataset.previewUrl;
        const resp = await fetch(url, {
            signal: controller.signal,
            // Scripted-request marker: session-flush and password-gate
            // middleware answer JSON instead of a redirect that fetch()
            // would silently follow into login HTML misread as success.
            headers: { 'X-Requested-With': 'fetch' },
        });
        let data;
        try {
            data = await resp.json();
        } catch (parseErr) {
            // An aborting watchdog mid-body must not be mistranslated into an
            // HTTP artifact — rethrow and let the outer catch surface the
            // timeout copy. Mid-body network failures (non-SyntaxError
            // rejections) propagate the same way: only genuine non-JSON
            // bodies keep the HTTP fallback.
            if (controller.signal.aborted || !(parseErr instanceof SyntaxError)) throw parseErr;
            throw new Error(`Server returned HTTP ${resp.status}`);
        }
        if (!resp.ok) {
            throw new Error(data?.error || data?.message || `Server returned HTTP ${resp.status}`);
        }
        if (Array.isArray(data.pairs) && data.pairs.length) {
            modalBody.replaceChildren(...data.pairs.map((p, idx) => buildPairCard(p, idx)));
            announceModalOutcome(`Loaded ${data.pairs.length} prompt-completion pairs.`);
        } else {
            modalBody.innerHTML = MODAL_EMPTY_HTML;
            announceModalOutcome('No dataset pairs generated yet for this document.');
        }
    } catch (err) {
        // The controller is internal, so any abort — pre-headers or mid-body —
        // is the watchdog firing on a stalled server.
        if (controller.signal.aborted) {
            showModalError(modalBody, new Error('Preview timed out — the server stopped responding. Please retry.'));
        } else if (err instanceof TypeError) {
            // Mid-body network failures surface as TypeError in every browser
            // with vendor-specific text — translate to curated copy rather
            // than rendering transport jargon in the modal.
            showModalError(modalBody, new Error('Network unavailable — check your connection and retry.'));
        } else {
            showModalError(modalBody, err);
        }
    } finally {
        clearTimeout(timeoutId);
    }
}

function bindSftPreview() {
    const previewBtn = document.getElementById('btn-preview-sft');
    const modal = document.getElementById('sft-preview-modal');
    const closeBtn = document.getElementById('btn-close-sft-modal');
    const modalBody = document.getElementById('sft-modal-body');

    if (previewBtn && modal && modalBody) {
        previewBtn.addEventListener('click', async () => {
            // showModal throws InvalidStateError when the dialog is already
            // open — a rapid double-click before paint would otherwise surface
            // as an unhandled rejection in the async listener (audit round 13).
            if (!modal.open) {
                modal.showModal();
            }
            await loadPairsIntoModal(previewBtn, modalBody);
        });
    }

    if (closeBtn && modal) {
        closeBtn.addEventListener('click', () => modal.close());
        modal.addEventListener('click', (e) => {
            const rect = modal.getBoundingClientRect();
            const isInDialog = (
                rect.top <= e.clientY && e.clientY <= rect.top + rect.height &&
                rect.left <= e.clientX && e.clientX <= rect.left + rect.width
            );
            if (!isInDialog) {
                modal.close();
            }
        });

        modal.addEventListener('close', () => {
            if (modalBody) {
                modalBody.innerHTML = MODAL_PROMPT_HTML;
                modalBody.style.textAlign = '';
                modalBody.style.padding = '';
                modalBody.style.color = '';
            }
        });
    }
}

document.addEventListener('DOMContentLoaded', () => {
    bindSftPreview();
});

// NOTE: no delete-confirm handler here — initializeDeleteDocumentConfirm
// in main.js is the single authoritative confirm for this form; the
// inline handler previously stacked a second dialog behind the first.

if (typeof module !== 'undefined' && module.exports) {
    module.exports = { extractPairText, buildPairCard, showModalError, loadPairsIntoModal, bindSftPreview };
}
