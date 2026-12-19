/**
 * document_detail.js — SFT dataset-pairs preview modal on the document
 * detail page. The preview endpoint arrives as data-preview-url on the
 * trigger button (plumbed by the template before extraction).
 *
 * Pair cards are built with DOM construction + textContent rather than
 * escape-then-interpolate innerHTML: user-controlled document content
 * never enters an HTML parsing context at all.
 */

const MODAL_PROMPT_HTML = '<div style="text-align: center; padding: 24px; color: var(--text-muted);">Click "Inspect Dataset Pairs" to load prompt-completion pairs.</div>';
const MODAL_LOADING_HTML = '<div style="text-align:center; padding:24px; color:var(--text-muted);">Loading dataset pairs...</div>';
const MODAL_EMPTY_HTML = '<div style="text-align:center; padding:24px; color:var(--text-muted);">No dataset pairs generated yet for this document.</div>';

function extractPairText(p) {
    const rawQ = p.prompt || (p.messages && p.messages[1] ? p.messages[1].content : 'Question');
    const rawA = p.completion || (p.messages && p.messages[2] ? p.messages[2].content : 'Answer');
    return { rawQ, rawA };
}

function buildPairCard(p, idx) {
    const { rawQ, rawA } = extractPairText(p);
    const page = Number(p.metadata?.page_number) || 1;
    const anchor = String(p.metadata?.anchor_id || `page-${page}`);

    const card = document.createElement('div');
    card.style.cssText = 'background:var(--surface-subtle); border:1px solid var(--border-glass); border-radius:8px; padding:12px; margin-bottom:8px;';

    const head = document.createElement('div');
    head.style.cssText = 'font-size:11px; color:var(--accent); font-weight:700; margin-bottom:4px; display:flex; justify-content:space-between;';

    const title = document.createElement('span');
    title.textContent = `PAIR #${idx + 1} (Page ${page})`;
    const anchorSpan = document.createElement('span');
    anchorSpan.style.cssText = 'color:var(--text-muted); font-family:monospace;';
    anchorSpan.textContent = `#${anchor}`;
    head.appendChild(title);
    head.appendChild(anchorSpan);
    card.appendChild(head);

    const qDiv = document.createElement('div');
    qDiv.style.cssText = 'font-size:13px; font-weight:600; color:var(--text-main); margin-bottom:6px; white-space:pre-wrap;';
    qDiv.textContent = String(rawQ ?? '');
    card.appendChild(qDiv);

    const aDiv = document.createElement('div');
    aDiv.style.cssText = 'font-size:12px; color:var(--text-muted); background:var(--surface-editor); padding:8px; border-radius:6px; white-space:pre-wrap;';
    aDiv.textContent = String(rawA ?? '');
    card.appendChild(aDiv);

    return card;
}

function showModalError(modalBody, err) {
    modalBody.textContent = `Failed to load preview: ${String(err?.message || 'Unexpected error')}`;
    // Targeted properties only — assigning cssText here would erase
    // the layout styles (max-height/overflow/flex) permanently,
    // because the close handler restores content but not styles.
    modalBody.style.textAlign = 'center';
    modalBody.style.padding = '24px';
    modalBody.style.color = '#ef4444';
}

async function loadPairsIntoModal(previewBtn, modalBody) {
    modalBody.innerHTML = MODAL_LOADING_HTML;
    try {
        const url = previewBtn.dataset.previewUrl;
        const resp = await fetch(url);
        let data;
        try {
            data = await resp.json();
        } catch {
            throw new Error(`Server returned HTTP ${resp.status}`);
        }
        if (!resp.ok) {
            throw new Error(data?.error || data?.message || `Server returned HTTP ${resp.status}`);
        }
        if (Array.isArray(data.pairs) && data.pairs.length) {
            modalBody.replaceChildren(...data.pairs.map((p, idx) => buildPairCard(p, idx)));
        } else {
            modalBody.innerHTML = MODAL_EMPTY_HTML;
        }
    } catch (err) {
        showModalError(modalBody, err);
    }
}

function bindSftPreview() {
    const previewBtn = document.getElementById('btn-preview-sft');
    const modal = document.getElementById('sft-preview-modal');
    const closeBtn = document.getElementById('btn-close-sft-modal');
    const modalBody = document.getElementById('sft-modal-body');

    if (previewBtn && modal && modalBody) {
        previewBtn.addEventListener('click', async () => {
            modal.showModal();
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
