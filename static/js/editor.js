    // ── Inline parser ─────────────────────────────────────────────────────────
/**
 * Decode the five entities escapeHtml produces, exactly once. Ampersand is
 * decoded LAST so '&amp;lt;' correctly yields the literal text '&lt;' rather
 * than '<'. parseInline operates on compileMarkdown's pre-escaped input, so
 * URLs/labels extracted from it are entity-encoded; they must be decoded
 * before re-encoding for their output context or '&' double-encodes.
 * @param {string} text - Entity-encoded input fragment.
 * @returns {string} Decoded text.
 */
function _decodeHtmlEntities(text) {
    return text
        .replaceAll('&lt;', '<')
        .replaceAll('&gt;', '>')
        .replaceAll('&quot;', '"')
        .replace(/&#0?39;/g, "'")
        .replaceAll('&amp;', '&');
}

function _transformNonCodeSegment(seg) {
    let t = seg;

    // Strikethrough ~~text~~
    t = t.replaceAll(/~~([^~]+)~~/g, '<del>$1</del>');

    // Bold+italic ***text***
    t = t.replaceAll(/\*\*\*([^*]+)\*\*\*/g, '<strong><em>$1</em></strong>');

    // Bold **text** or __text__
    t = t.replaceAll(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    t = t.replaceAll(/__([^_]+)__/g, '<strong>$1</strong>');

    // Italic *text* or _text_ — '_' must not open/close emphasis inside a
    // word (snake_case identifiers like a_b_c must stay literal).
    t = t.replaceAll(/\*([^*\n]+)\*/g, '<em>$1</em>');
    t = t.replaceAll(/(?<!\w)_([^_\n]+)_(?!\w)/g, '<em>$1</em>');

    // Image: ![alt](src)
    t = t.replaceAll(/!\[([^\]]*)\]\(([^()]+)\)/g, (match, alt, src) => {
        // Input is pre-escaped by compileMarkdown: decode exactly once,
        // then re-encode for the attribute context. Re-encoding without
        // decoding would double-encode '&' and mangle query strings.
        const cleanSrc = src ? _decodeHtmlEntities(src.trim()) : '';
        if (!cleanSrc || !isSafePreviewUrl(cleanSrc)) {
            return '';
        }
        return `<img src="${escapeHtmlAttribute(cleanSrc)}" alt="${escapeHtmlAttribute(_decodeHtmlEntities(alt))}" class="md-image">`;
    });

    // Link: [text](href)
    return replaceMarkdownLinks(t);
}

function parseInline(text) {
    // Split on inline code spans: with the capture group, odd-indexed segments
    // are code content and even-indexed segments are regular text. Emphasis,
    // image, and link transforms apply only to even segments, so markup can
    // never pair across span boundaries (e.g. `**kwargs` in one span and
    // `**args` in another must not merge into a bold range). Unmatched
    // backticks do not split and stay literal, matching prior behavior.
    return text
        .split(/`([^`]+)`/g)
        .map((seg, idx) => (idx % 2 === 1 ? `<code class="inline-code">${seg}</code>` : _transformNonCodeSegment(seg)))
        .join('');
}

/**
 * editor.js — Split-pane live Markdown editor with scroll sync, RTL detection,
 * and a robust block + inline parser. Fully XSS-safe via HTML escaping before parse.
 */

// ── Scroll Sync Helper ───────────────────────────────────────────────────────
function setupScrollSync(editor, preview) {
    const syncToggle = document.getElementById('sync-scroll-toggle');
    let isScrollingEditor = false;
    let isScrollingPreview = false;

    editor.addEventListener('scroll', () => {
        if (syncToggle && !syncToggle.checked) return;
        if (isScrollingPreview) {
            isScrollingPreview = false;
            return;
        }
        isScrollingEditor = true;
        const ratio = editor.scrollTop / Math.max(1, editor.scrollHeight - editor.clientHeight);
        preview.scrollTop = ratio * (preview.scrollHeight - preview.clientHeight);
    });

    preview.addEventListener('scroll', () => {
        if (syncToggle && !syncToggle.checked) return;
        if (isScrollingEditor) {
            isScrollingEditor = false;
            return;
        }
        isScrollingPreview = true;
        const ratio = preview.scrollTop / Math.max(1, preview.scrollHeight - preview.clientHeight);
        editor.scrollTop = ratio * (editor.scrollHeight - editor.clientHeight);
    });
}
function replaceMarkdownLinks(text) {
    let output = '';
    let remaining = text;

    while (remaining) {
        const start = remaining.indexOf('[');
        if (start === -1) return output + remaining;

        const labelEnd = remaining.indexOf('](', start + 1);
        const urlEnd = labelEnd === -1 ? -1 : remaining.indexOf(')', labelEnd + 2);
        if (labelEnd === -1 || urlEnd === -1) return output + remaining;

        const label = remaining.slice(start + 1, labelEnd);
        const url = remaining.slice(labelEnd + 2, urlEnd);
        if (!label || /[\r\n]/.test(label) || /[\s()]/.test(url) || !isSafePreviewUrl(_decodeHtmlEntities(url))) {
            output += remaining.slice(0, start + 1);
            remaining = remaining.slice(start + 1);
            continue;
        }

        // Input is pre-escaped by compileMarkdown: decode exactly once before
        // re-encoding for the output context, or '&' double-encodes and both
        // query strings and label text are mangled.
        const safeLabel = escapeHtml(_decodeHtmlEntities(label));
        output += `${remaining.slice(0, start)}<a href="${escapeHtmlAttribute(_decodeHtmlEntities(url))}" target="_blank" rel="noopener" class="preview-link">${safeLabel}</a>`;
        remaining = remaining.slice(urlEnd + 1);
    }

    return output;
}

/**
 * Validates that a markdown preview URL string uses a safe HTTP or HTTPS protocol.
 * @param {string} value - URL string to validate.
 * @returns {boolean} True if safe, False otherwise.
 */
function isSafePreviewUrl(value) {
    if (!value || typeof value !== 'string') {
        return false;
    }
    try {
        const baseOrigin = globalThis.location?.origin || 'https://korda.local';
        const parsed = new URL(value, baseOrigin);
        return parsed.protocol === 'https:' || parsed.protocol === 'http:';
    } catch {
        return false;
    }
}

// ── Markdown Formatting Insertion ───────────────────────────────────────────
function insertFormatting(action) {
    const editor = document.getElementById('markdown-input');
    if (!editor) return;
    const start = editor.selectionStart;
    const end = editor.selectionEnd;
    const selectedText = editor.value.substring(start, end);

    const rules = {
        'bold': { prefix: '**', suffix: '**', def: 'Bold Text' },
        'italic': { prefix: '_', suffix: '_', def: 'Italic Text' },
        'heading': { prefix: '### ', suffix: '', def: 'Heading' },
        'quote': { prefix: '> ', suffix: '', def: 'Quote block' },
        'code': { prefix: '```\n', suffix: '\n```', def: 'const code = "here";' },
        'link': { prefix: '[', suffix: '](https://...)', def: 'Link Text' },
        'bullet': { prefix: '- ', suffix: '', def: 'List item' },
        'number': { prefix: '1. ', suffix: '', def: 'List item' },
        'table': {
            prefix: '| Column 1 | Column 2 |\n| -------- | -------- |\n| ',
            suffix: ' | Value |',
            def: 'Value'
        }
    };

    if (rules[action]) {
        const { prefix, suffix, def } = rules[action];
        const insertion = selectedText.length > 0 ? selectedText : def;
        editor.setRangeText(prefix + insertion + suffix, start, end, 'select');
        editor.focus();
        // bubbles:true — the unsaved-changes rearm listener is delegated on
        // document; a non-bubbling event leaves the guard disarmed after
        // toolbar-only edits.
        editor.dispatchEvent(new Event('input', { bubbles: true }));
    }
}

/**
 * Wires the unsaved-changes guard for the markdown editor: the badge, the
 * beforeunload interceptor, the Ctrl+S save shortcut across all
 * editor-associated controls, and the submit-latch re-arm. Extracted as a
 * named initializer (mirroring main.js's pattern) so the behavior is unit
 * testable under jsdom. Returns the badge refresher so the live-recompile
 * input listener can co-drive it.
 */
function editorDraftKey(editorForm) {
    // Versioned key: field-map drafts parse as JSON by construction, while
    // the unversioned legacy key only ever holds raw markdown. Sharing one
    // key made a legacy draft whose text was itself JSON field-map-shaped
    // indistinguishable from a real field map (CodeRabbit PRRT_kwDOTRHqtc7H1GdN).
    return `korda-editor-draft:v2:${editorForm.getAttribute('action') || 'unknown'}`;
}

function editorLegacyDraftKey(editorForm) {
    return `korda-editor-draft:${editorForm.getAttribute('action') || 'unknown'}`;
}

/**
 * Restore a persisted unsaved draft into the editor BEFORE the initial
 * preview render. Every server-side save rejection (rate limit, size cap,
 * CAS conflict) redirects to a detail page re-rendered from the database,
 * and the never-cache response header disables the bfcache — neither the
 * redirect nor browser Back can recover the edited buffer. When the server
 * content already matches the draft the save provably landed and the draft
 * is obsolete; when it differs the buffer is restored and a notice marks
 * the recovery. Returns true when a draft was restored so the caller can
 * surface dirty state accurately.
 */
// Python str.strip() whitespace, exactly: str.isspace() covers \x1c-\x1f and
// \x85 (NEL) which JavaScript trim() lacks, and trim() strips \uFEFF which
// Python preserves — either drift desynchronizes the save-landed comparison
// (a false restore loop, or worse a false match discarding an unsaved edit).
// Every member is a single BMP code unit, so index scanning is exact — and
// trivially linear, unlike any regex shape for the trailing edge.
const PYTHON_STRIP_CHARS = '\t\n\v\f\r \x1c\x1d\x1e\x1f\x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000';

function pythonStripExact(value) {
    let start = 0;
    let end = value.length;
    while (start < end && PYTHON_STRIP_CHARS.includes(value[start])) start += 1;
    while (end > start && PYTHON_STRIP_CHARS.includes(value[end - 1])) end -= 1;
    return value.slice(start, end);
}

function normalizeEditorDraftForComparison(value) {
    // Mirrors the server-side save normalization: NUL stripping plus Python's
    // exact outer-whitespace strip.
    return pythonStripExact(value.replaceAll('\0', ''));
}

// Server-side save normalization caps mirrored from _build_document_save_payload's
// field_limits: metadata values strip and then truncate before persisting, so a
// draft can only read as save-landed when compared after the same truncation.
// Fields absent here compare with the whitespace strip alone — and any drift in
// these caps errs toward restoring the draft, never toward discarding user work.
const EDITOR_DRAFT_FIELD_CAPS = { title: 255, author: 255, language: 50 };

function collectEditorDraftFields(editor) {
    // The markdown textarea plus every named form-associated metadata input —
    // the exact field set the dirty guard tracks. Unnamed inputs cannot be
    // keyed in the draft object and do not submit either, so they drop out.
    const fields = [];
    if (editor?.name) fields.push(editor);
    for (const input of document.querySelectorAll('input[form="editor-form"]')) {
        if (input.name) fields.push(input);
    }
    return fields;
}

function normalizeEditorDraftFieldForComparison(field, editor, value) {
    // Per-field mirror of the server-side save normalization: NUL stripping
    // plus Python's exact strip for the markdown buffer; strip then length-cap
    // for metadata text inputs. The cap slice iterates code points (spread)
    // rather than UTF-16 units because Python slicing counts code points.
    if (field === editor) {
        return normalizeEditorDraftForComparison(value);
    }
    const stripped = pythonStripExact(value);
    const cap = EDITOR_DRAFT_FIELD_CAPS[field.name];
    return typeof cap === 'number' ? [...stripped].slice(0, cap).join('') : stripped;
}

function parseEditorDraftPayload(raw, markdownFieldName) {
    // Current drafts are JSON objects keyed by field name; legacy drafts were
    // the raw markdown string. A parse failure — or a valid JSON value that
    // cannot be a field map (scalars, arrays, or an object lacking the
    // markdown key, e.g. a markdown document that itself IS valid JSON) —
    // falls back to treating the raw string as a legacy markdown-only draft.
    try {
        const parsed = JSON.parse(raw);
        if (
            parsed !== null &&
            typeof parsed === 'object' &&
            !Array.isArray(parsed) &&
            typeof parsed[markdownFieldName] === 'string'
        ) {
            return parsed;
        }
    } catch {
        // Non-JSON legacy draft — fall through to the markdown-only shape.
    }
    return { [markdownFieldName]: raw };
}

function _evaluateEditorDraftLanded(fields, draftFields, editor) {
    // The save provably landed only when every persisted field matches its
    // server-rendered value after server-side normalization; a single
    // divergence means the rejection cost the user that field's edit.
    // Draft keys WITHOUT a live field element are not proof of landing —
    // while the document is still processing the template omits metadata
    // inputs entirely, and deleting the draft then would destroy the only
    // recovery copy of those edits (CodeRabbit PRRT_kwDOTRHqtc7H1GdQ). They
    // count as unverifiable and hold the verdict open until the inputs return.
    let comparableCount = 0;
    let allLanded = true;
    const liveNames = new Set();
    for (const field of fields) {
        liveNames.add(field.name);
        const draftValue = draftFields[field.name];
        if (typeof draftValue !== 'string') continue;
        comparableCount += 1;
        if (normalizeEditorDraftFieldForComparison(field, editor, draftValue) !== field.value) {
            allLanded = false;
        }
    }
    let unverifiableCount = 0;
    for (const key of Object.keys(draftFields)) {
        if (!liveNames.has(key) && typeof draftFields[key] === 'string' && draftFields[key] !== '') {
            unverifiableCount += 1;
        }
    }
    return { comparableCount, allLanded, unverifiableCount };
}

function _restoreEditorDraftFields(fields, draftFields) {
    for (const field of fields) {
        const draftValue = draftFields[field.name];
        if (typeof draftValue === 'string') {
            field.value = draftValue;
        }
    }
}

function _showEditorDraftNotice() {
    const statusBar = document.querySelector('.editor-status-bar');
    if (statusBar && !document.getElementById('editor-draft-notice')) {
        const notice = document.createElement('span');
        notice.id = 'editor-draft-notice';
        // One-shot insertion, announced via its own implicit polite live
        // region — the parent status bar is deliberately not live because the
        // per-keystroke counter shares it (round-11 U1).
        notice.setAttribute('role', 'status');
        notice.textContent = 'Recovered unsaved draft — review and save again.';
        statusBar.appendChild(notice);
    }
}

function restoreEditorDraftIfNeeded(editor, editorForm) {
    if (!editor || !editorForm) return false;
    const draftKey = editorDraftKey(editorForm);
    let draft = null;
    try {
        draft = sessionStorage.getItem(draftKey);
    } catch {
        return false;
    }
    let legacyDraft = null;
    try {
        legacyDraft = sessionStorage.getItem(editorLegacyDraftKey(editorForm));
    } catch {
        // Storage unavailable for the legacy probe; the v2 read already succeeded.
    }
    if (draft === null && legacyDraft === null) return false;
    // The legacy key predates the field-map format — its content is raw
    // markdown BY CONSTRUCTION and must never be JSON-parsed: a markdown
    // document that is itself valid field-map-shaped JSON would otherwise be
    // shredded into a field map and silently deleted as "landed".
    const draftFields = draft !== null
        ? parseEditorDraftPayload(draft, editor.name)
        : { [editor.name]: legacyDraft };
    const fields = collectEditorDraftFields(editor);
    const { comparableCount, allLanded, unverifiableCount } = _evaluateEditorDraftLanded(fields, draftFields, editor);
    if (comparableCount > 0 && allLanded && unverifiableCount === 0) {
        try {
            sessionStorage.removeItem(draftKey);
            sessionStorage.removeItem(editorLegacyDraftKey(editorForm));
        } catch {
            // A stale leftover only re-restores identical content — harmless.
        }
        return false;
    }
    if (comparableCount === 0) {
        // Nothing restorable: a corrupt draft or one keyed for fields the
        // template no longer renders. Restoring would be a no-op loop with a
        // false recovery notice, so the dead entry drops instead.
        try {
            sessionStorage.removeItem(draftKey);
        } catch {
            // Storage unavailable; nothing to clear.
        }
        return false;
    }
    _restoreEditorDraftFields(fields, draftFields);
    _showEditorDraftNotice();
    return true;
}

function _readPriorDraftSnapshot(draftKey) {
    // Merge-preserve source: while the document is still processing the
    // template omits the metadata inputs entirely, and rebuilding the
    // snapshot from live fields alone would drop the draft's only copy of
    // those edits exactly when recovery matters (CodeRabbit
    // PRRT_kwDOTRHqtc7H1GdQ).
    try {
        const rawPrior = sessionStorage.getItem(draftKey);
        const prior = rawPrior ? JSON.parse(rawPrior) : null;
        if (prior && typeof prior === 'object' && !Array.isArray(prior)) {
            const out = {};
            for (const key of Object.keys(prior)) {
                if (typeof prior[key] === 'string') out[key] = prior[key];
            }
            return out;
        }
    } catch {
        // Corrupt or unavailable storage: no preservation baseline.
    }
    return {};
}

function buildEditorDraftSnapshot(editor, draftKey, initialFieldValues) {
    // Assemble the field-map snapshot: merge-preserved absent-input values
    // underlay, live field values overlay. Reports whether any live field
    // diverges from its server-rendered initial and whether merge-preserved
    // evidence exists (a value with no live field that real edits produced).
    const snapshot = _readPriorDraftSnapshot(draftKey);
    let anyDivergence = false;
    for (const field of collectEditorDraftFields(editor)) {
        snapshot[field.name] = field.value;
        if (field.value !== initialFieldValues.get(field.name)) {
            anyDivergence = true;
        }
    }
    const preservedEvidence = Object.keys(snapshot).some(
        (key) => typeof snapshot[key] === 'string'
            && snapshot[key] !== ''
            && !initialFieldValues.has(key)
    );
    return { snapshot, anyDivergence, preservedEvidence };
}

function clearEditorDraftKeys(draftKey, legacyKey) {
    try {
        sessionStorage.removeItem(draftKey);
        sessionStorage.removeItem(legacyKey);
    } catch {
        // Storage unavailable; nothing to clear.
    }
}

function initializeEditorDirtyGuard(editor) {
    if (!editor) return null;
    const editorForm = document.getElementById('editor-form');
    const unsavedBadge = document.getElementById('unsaved-badge');
    const initialContent = editor.value;
    const initialMetaValues = new Map();
    for (const metaInput of document.querySelectorAll('input[form="editor-form"]')) {
        initialMetaValues.set(metaInput, metaInput.value);
    }
    // Name-keyed initials for the clean-snapshot check: the draft writer runs
    // after input mutations and needs the server-rendered baseline per field.
    const initialFieldValues = new Map();
    if (editor.name) initialFieldValues.set(editor.name, initialContent);
    for (const metaInput of document.querySelectorAll('input[form="editor-form"]')) {
        if (metaInput.name) initialFieldValues.set(metaInput.name, metaInput.value);
    }
    let submittingForm = false;
    // Compare live against initial rather than latching dirty: a
    // value typed and then restored exactly is not an unsaved
    // change, and the badge/guard must not claim one. Computing on read
    // (rather than inside the input listener) also picks up programmatic
    // restoration — a recovered draft never fires input events.
    const computeMetadataDirty = () => {
        for (const [input, initialVal] of initialMetaValues) {
            if (input.value !== initialVal) {
                return true;
            }
        }
        return false;
    };
    const isDirty = () => submittingForm === false && (editor.value !== initialContent || computeMetadataDirty());
    const refreshUnsavedBadge = () => {
        if (unsavedBadge) unsavedBadge.style.display = isDirty() ? 'inline' : 'none';
    };
    for (const metaInput of document.querySelectorAll('input[form="editor-form"]')) {
        metaInput.addEventListener('input', () => {
            refreshUnsavedBadge();
        });
    }
    if (editorForm) {
        editorForm.addEventListener('submit', () => {
            // The save IS the resolution of the dirty state — the guard
            // must not intercept the submission's own navigation.
            submittingForm = true;
        });
        // Constraint validation fires 'invalid' on the offending control
        // before any navigation and cancels the submit — the latch would
        // otherwise stay set and silently disarm the unload guard until the
        // user happened to type again (round-12 B3). The event does not
        // bubble, so capture at the form.
        editorForm.addEventListener('invalid', () => {
            submittingForm = false;
        }, true);
    }
    const rearmGuard = () => {
        // A navigation the user aborts (stop button, Esc mid-load) leaves
        // the page alive with the latch set — the guard would silently
        // stay disarmed for every later edit. Any continued interaction
        // proves the navigation did not complete; re-arm.
        submittingForm = false;
    };
    globalThis.addEventListener('pageshow', (event) => {
        if (event.persisted) rearmGuard();
    });
    // Restore any persisted draft now: initialContent above still holds the
    // server-rendered truth, so a restored buffer correctly reads as dirty —
    // and this initializer runs before the first preview compile.
    if (restoreEditorDraftIfNeeded(editor, editorForm)) {
        refreshUnsavedBadge();
    }
    // Draft persistence writer. Normal typing is trailing-debounced; submit
    // and pagehide flush synchronously because the debounce window would
    // otherwise lose the final keystrokes exactly when the save is rejected —
    // the scenario this feature exists for. The flush never clears on submit:
    // a rejected save still needs the recovery copy.
    if (editorForm) {
        const draftKey = editorDraftKey(editorForm);
        const writeDraft = () => {
            // Persist every form-associated editable field keyed by stable
            // name — the markdown buffer under its own key alongside the
            // metadata inputs. A rejected save re-renders every field from
            // the database, so a markdown-only draft would silently discard
            // title/language/author edits exactly in the scenario the draft
            // exists for.
            const { snapshot, anyDivergence, preservedEvidence } = buildEditorDraftSnapshot(editor, draftKey, initialFieldValues);
            // A clean snapshot — every live field matching its server-rendered
            // initial — is not unsaved work. Persisting it anyway made an
            // untouched page fabricate a draft that later re-opened over newer
            // cross-tab content with a false recovery notice (CodeRabbit
            // PRRT_kwDOTRHqtc7H1GdU). Merge-preserved absent-input values
            // count as evidence: they exist only because a real edit was once
            // dirty. The legacy key rides along in the clear: content the user
            // reverted to server values is discarded work, and leaving it
            // behind re-restores the discard on the next load (CodeRabbit
            // PRRT_kwDOTRHqtc7H57ER).
            if (!anyDivergence && !preservedEvidence) {
                clearEditorDraftKeys(draftKey, editorLegacyDraftKey(editorForm));
                return;
            }
            try {
                sessionStorage.setItem(draftKey, JSON.stringify(snapshot));
                // The v2 snapshot now carries every value the legacy raw
                // draft did (restore migrates it into the editor on load);
                // retiring the legacy key here prevents a stale leftover
                // from reappearing after the v2 draft lands and clears.
                try {
                    sessionStorage.removeItem(editorLegacyDraftKey(editorForm));
                } catch {
                    // Storage unavailable; the legacy entry is inert while v2 lives.
                }
            } catch {
                // Quota exhaustion: an older draft surviving a failed newer
                // write would restore over newer saved content and invite a
                // clobbering re-save — drop it instead. Protection is already
                // degraded at this point; stale state is strictly worse.
                try {
                    sessionStorage.removeItem(draftKey);
                } catch {
                    // Storage unavailable; nothing to clear.
                }
            }
        };
        let draftWriteTimer = null;
        const scheduleDraftWrite = () => {
            if (draftWriteTimer) clearTimeout(draftWriteTimer);
            draftWriteTimer = setTimeout(writeDraft, 400);
        };
        editor.addEventListener('input', scheduleDraftWrite);
        // Metadata edits must persist on the same debounce: they are part of
        // the rejected-save loss surface even when the markdown is untouched.
        for (const metaInput of document.querySelectorAll('input[form="editor-form"]')) {
            metaInput.addEventListener('input', scheduleDraftWrite);
        }
        editorForm.addEventListener('submit', () => {
            if (draftWriteTimer) clearTimeout(draftWriteTimer);
            writeDraft();
        });
        globalThis.addEventListener('pagehide', () => {
            if (draftWriteTimer) clearTimeout(draftWriteTimer);
            writeDraft();
        });
    }
    document.addEventListener('input', (event) => {
        const target = event.target;
        const inEditor = target === editor || target?.closest?.('[form="editor-form"]');
        if (inEditor) rearmGuard();
    });
    // Ctrl+S must reach the form from every editor-associated control —
    // the textarea keydown never fires when a metadata input has focus.
    document.addEventListener('keydown', (e) => {
        if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === 's') {
            const target = e.target;
            const inEditor = target === editor || target?.closest?.('[form="editor-form"]');
            if (inEditor) {
                e.preventDefault();
                const form = document.getElementById('editor-form');
                // A confirmed deletion leaves the editor open for copying but
                // must never submit — the server-side row is gone and the
                // missing-document handler would redirect the user away from
                // their unsaved work. A readonly editor (shared viewer) has
                // no saveable state at all.
                if (form && form.dataset.deletionConfirmed !== 'true' && !editor.readOnly) form.requestSubmit();
            }
        }
    });
    globalThis.addEventListener('beforeunload', (e) => {
        if (isDirty()) {
            e.preventDefault();
            // Legacy WebKit/Chrome only honor the returnValue assignment.
            e.returnValue = ''; // NOSONAR javascript:S1874 -- the deprecated assignment IS the legacy-compat mechanism; there is no modern substitute for pre-standard engines.
        }
    });
    return refreshUnsavedBadge;
}

/**
 * Debounced preview renderer for the markdown editor. compileMarkdown is
 * O(document) — on a large refined document a per-keystroke full parse janks
 * typing — so the compile+render is trailing-debounced while cheap feedback
 * stays immediate. flush() forces any pending render synchronously; callers
 * wire it to blur so preview consumers (scroll sync, toolbar) never read
 * stale output. Named export for jsdom testability, mirroring
 * initializeEditorDirtyGuard.
 */
function createDebouncedRenderer(editor, preview, delayMs) {
    const wait = typeof delayMs === 'number' ? delayMs : 250;
    let compileTimer = null;
    const render = () => {
        compileTimer = null;
        preview.innerHTML = compileMarkdown(editor.value);
        applyPostRenderFeatures(preview);
    };
    const schedule = () => {
        if (compileTimer !== null) clearTimeout(compileTimer);
        compileTimer = setTimeout(render, wait);
    };
    const flush = () => {
        if (compileTimer !== null) {
            clearTimeout(compileTimer);
            render();
        }
    };
    return { schedule, flush };
}

document.addEventListener('DOMContentLoaded', () => {

    const editor  = document.getElementById('markdown-input');
    const preview = document.getElementById('html-preview');

    function updateCounts() {
        if (!editor) return;
        const text = editor.value || '';
        const charCount = text.length;
        const words = text.trim().split(/\s+/).filter(w => w.length > 0);
        const wordCount = words.length;
        const counterEl = document.getElementById('editor-char-word-count');
        if (counterEl) {
            counterEl.textContent = `${charCount.toLocaleString()} character${charCount !== 1 ? 's' : ''} | ${wordCount.toLocaleString()} word${wordCount !== 1 ? 's' : ''}`;
        }
    }

    // ── 1. Initial render on load ─────────────────────────────────────────────
    // The dirty guard initializes FIRST: its draft restore must rewrite
    // editor.value before the compile below reads it, and its initialContent
    // capture must still see the server-rendered content — that ordering is
    // what makes a restored draft correctly read as dirty.
    const refreshUnsavedBadgeEarly = editor ? initializeEditorDirtyGuard(editor) || (() => {}) : () => {};
    if (editor && preview) {
        // Compile unconditionally — even when empty: a restored empty draft
        // must empty the pane too, and compileMarkdown already renders the
        // empty-state placeholder. The preview is a pure function of the
        // editor buffer by construction.
        preview.innerHTML = compileMarkdown(editor.value);
        applyPostRenderFeatures(preview);
        updateCounts();

        // Keyboard formatting and Tab indentation handling.
        // WCAG 2.1.2: unconditional Tab capture is a keyboard trap — users
        // must have a way out. Pressing Escape arms a one-shot pass-through so
        // the next Tab/Shift+Tab moves focus naturally instead of indenting.
        // Shift+Tab unindent: strip the widest leading indentation unit
        // present on the current line (4 spaces, then 2, then a tab).
        const unindentCurrentLine = (ed, caret) => {
            const lineStart = ed.value.lastIndexOf('\n', caret - 1) + 1;
            for (const unit of ['    ', '  ', '\t']) {
                if (ed.value.startsWith(unit, lineStart)) {
                    ed.setRangeText('', lineStart, lineStart + unit.length, 'end');
                    ed.dispatchEvent(new Event('input', { bubbles: true }));
                    return;
                }
            }
        };

        let escapeArmed = false;
        editor.addEventListener('keydown', (e) => {
            // A readonly (shared-viewer) surface must not capture editing
            // keystrokes: preventDefault on Tab is a keyboard trap with no
            // editing payoff, and formatting shortcuts mutate nothing.
            if (editor.readOnly) return;
            if (e.key === 'Escape') {
                escapeArmed = true;
                return;
            }
            if (e.key !== 'Tab') {
                // Any other keypress disarms: an unexpected focus jump long
                // after pressing Escape would be more confusing than the trap.
                escapeArmed = false;
            }
            if (e.key === 'Tab') {
                if (escapeArmed) {
                    // Let focus move naturally; disarm so editing resumes normally.
                    escapeArmed = false;
                    return;
                }
                e.preventDefault();
                const start = editor.selectionStart;
                const end = editor.selectionEnd;
                if (e.shiftKey) {
                    unindentCurrentLine(editor, start);
                } else {
                    // Tab: Insert 2 spaces
                    editor.setRangeText('  ', start, end, 'end');
                    editor.dispatchEvent(new Event('input', { bubbles: true }));
                }
            } else if ((e.ctrlKey || e.metaKey) && !e.altKey) {
                const key = e.key.toLowerCase();
                if (key === 'b') {
                    e.preventDefault();
                    insertFormatting('bold');
                } else if (key === 'i') {
                    e.preventDefault();
                    insertFormatting('italic');
                } else if (key === 'k') {
                    e.preventDefault();
                    insertFormatting('link');
                }
            }
        });

        // Dirty-state tracking drives two contract-critical behaviors: the
        // unsaved-changes badge (the element exists in the template but was
        // never wired) and the beforeunload guard — a user navigating away
        // from the document detail page silently discards refined_markdown
        // edits, and only server-initiated reloads were previously guarded.
        const refreshUnsavedBadge = refreshUnsavedBadgeEarly;

        // Live recompile as user types: debounced compile+render, immediate
        // cheap feedback. See createDebouncedRenderer for the rationale.
        const renderer = createDebouncedRenderer(editor, preview);
        // Counting splits the whole document per keystroke otherwise — the
        // same O(document) jank the compile debounce exists to avoid, so the
        // counter rides a trailing debounce; a quarter-second lag on a pure
        // feedback readout is imperceptible (round-12 B2).
        let countTimer = null;
        const scheduleCounts = () => {
            if (countTimer !== null) clearTimeout(countTimer);
            countTimer = setTimeout(() => {
                countTimer = null;
                updateCounts();
            }, 250);
        };
        editor.addEventListener('input', () => {
            renderer.schedule();
            scheduleCounts();
            refreshUnsavedBadge();
        });
        editor.addEventListener('blur', () => {
            renderer.flush();
        });

        // Bi-directional proportional scroll synchronisation
        setupScrollSync(editor, preview);

        // Listen for anchor hash changes dynamically
        globalThis.addEventListener('hashchange', () => {
            initDeepLinkScroll(preview);
        });
    }

    // ── 2. Markdown Toolbar Injections ───────────────────────────────────────
    const toolbar = document.querySelector('.editor-toolbar');
    if (toolbar && editor && preview) {
        toolbar.querySelectorAll('[data-action]').forEach(btn => {
            btn.addEventListener('click', () => {
                const action = btn.dataset.action;
                insertFormatting(action);
            });
        });
    }

    // ── 3. Copy to Clipboard Functionality ───────────────────────────────────
    const btnCopySft = document.getElementById('btn-copy-sft');
    if (btnCopySft) {
        btnCopySft.addEventListener('click', async () => {
            try {
                const jsonScript = document.getElementById('qa-dataset-json');
                if (jsonScript) {
                    const jsonData = JSON.parse(jsonScript.textContent);
                    await copyTextToClipboard(JSON.stringify(jsonData, null, 2));
                    globalThis.showClientSideAlert?.('Copied JSON Dataset to clipboard!', 'success');
                } else {
                    throw new Error("JSON script not found");
                }
            } catch (err) {
                console.error("Failed to copy SFT dataset", err);
                globalThis.showClientSideAlert?.('Failed to copy SFT dataset.', 'error');
            }
        });
    }

    const btnCopyMarkdown = document.getElementById('btn-copy-markdown');
    if (btnCopyMarkdown && editor) {
        btnCopyMarkdown.addEventListener('click', async () => {
            try {
                await copyTextToClipboard(editor.value);
                globalThis.showClientSideAlert?.('Copied Markdown to clipboard!', 'success');
            } catch (err) {
                console.error("Failed to copy Markdown", err);
                globalThis.showClientSideAlert?.('Failed to copy Markdown.', 'error');
            }
        });
    }

    initializeFullscreenToggle();
});

// Fullscreen curation toggle: the .editor-grid.fullscreen layout and the
// .tb-btn.active visual state already ship in the CSS — this binding is the
// missing behavioral third. Escape exits so keyboard users are never trapped
// inside the fixed-overlay layout.
function initializeFullscreenToggle() {
    const btnFullscreen = document.getElementById('btn-fullscreen-toggle');
    const editorGrid = document.getElementById('curation-workspace-grid');
    if (!btnFullscreen || !editorGrid) return;
    btnFullscreen.setAttribute('aria-pressed', 'false');
    const setFullscreen = (active) => {
        editorGrid.classList.toggle('fullscreen', active);
        btnFullscreen.classList.toggle('active', active);
        btnFullscreen.setAttribute('aria-pressed', active ? 'true' : 'false');
    };
    btnFullscreen.addEventListener('click', () => {
        setFullscreen(!editorGrid.classList.contains('fullscreen'));
    });
    document.addEventListener('keydown', (event) => {
        // Focus deliberately stays put on exit: this is a layout mode, not a
        // modal dialog, and the textarea is the primary work surface — yanking
        // focus back to the trigger would interrupt mid-edit flow.
        if (event.key === 'Escape' && editorGrid.classList.contains('fullscreen')) {
            setFullscreen(false);
        }
    });
}

async function copyTextToClipboard(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        return await navigator.clipboard.writeText(text);
    }
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.style.position = 'fixed';
    textarea.style.left = '-9999px';
    textarea.style.top = '0';
    textarea.setAttribute('readonly', '');
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();
    try {
        const successful = document.execCommand('copy'); // NOSONAR -- Clipboard API is unavailable on legacy/insecure contexts; this is the bounded fallback.
        if (!successful) {
            throw new Error('execCommand copy returned false');
        }
    } finally {
        textarea.remove();
    }
}


/**
 * After inserting HTML into the DOM, apply any features that require live nodes.
 * Currently: RTL detection and Lucide icon re-render.
 */
function applyPostRenderFeatures(container) {
    const ARABIC_REGEX = /[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]/;
    const LATIN_REGEX = /[A-Za-z]/;

    container.querySelectorAll('p, li, td, blockquote, span, div').forEach(el => {
        const text = (el.textContent || '').trim();
        let firstStrong = null;
        for (const char of text) {
            if (LATIN_REGEX.test(char)) {
                firstStrong = 'latin';
                break;
            } else if (ARABIC_REGEX.test(char)) {
                firstStrong = 'arabic';
                break;
            }
        }

        if (firstStrong === 'arabic') {
            el.setAttribute('dir', 'rtl');
            el.classList.add('arabic-text', 'rtl');
        } else {
            el.removeAttribute('dir');
            el.classList.remove('arabic-text', 'rtl');
        }
    });

    // Re-render any lucide icons added dynamically
    if (typeof lucide !== 'undefined' && lucide.createIcons) {
        try { lucide.createIcons(); } catch { /* ignore */ }
    }

    initDeepLinkScroll(container);
}

function _escapeCssIdentifier(value) {
    if (globalThis.CSS?.escape) {
        return globalThis.CSS.escape(value);
    }
    return value.replaceAll(/[^a-zA-Z0-9_-]/g, String.raw`\$&`);
}

// Tracks the hash whose deep-link scroll has already fired. Preview
// re-renders call initDeepLinkScroll on every keystroke; without this latch
// each edit would yank the user's scroll back to the anchor while a hash is
// present. A hash only latches once its target actually exists and the scroll
// has been scheduled — if the content has not rendered the anchor yet, the
// next pass retries.
let _consumedDeepLinkHash = null;

/**
 * Smoothly scrolls to the target anchor matching window.location.hash and triggers
 * a temporary glowing pulse animation on the matching DOM element.
 * Fires at most once per distinct hash value.
 * @param {HTMLElement} container - The container element to search within.
 */
function initDeepLinkScroll(container) {
    if (!globalThis.location?.hash) {
        // Clearing the hash re-arms the latch: navigating back to the same
        // anchor later must scroll again.
        _consumedDeepLinkHash = null;
        return;
    }
    const rawHash = globalThis.location.hash.replace(/^#/, '');
    if (!rawHash) {
        _consumedDeepLinkHash = null;
        return;
    }
    if (rawHash === _consumedDeepLinkHash) return;

    try {
        const decodedHash = decodeURIComponent(rawHash).toLowerCase();
        const escaped = _escapeCssIdentifier(decodedHash);
        const target = (container || document).querySelector(`#${escaped}`);
        if (target) {
            _consumedDeepLinkHash = rawHash;
            setTimeout(() => {
                // Re-resolve rather than trust the captured node: a debounced
                // re-render replaces the preview wholesale and can detach the
                // original element before this callback fires — scrolling a
                // detached node no-ops silently while the hash stays latched
                // (round-12 B8).
                const liveTarget = (container || document).querySelector(`#${escaped}`);
                if (!liveTarget) return;
                liveTarget.scrollIntoView({ behavior: globalThis.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth', block: 'center' });
                liveTarget.classList.remove('deep-link-pulse');
                liveTarget.getBoundingClientRect();
                liveTarget.classList.add('deep-link-pulse');
            }, 120);
        }
    } catch {
        // Safe fallback for query selector escapes
    }
}

function _slugifyHeading(text) {
    if (!text || typeof text !== 'string') return '';
    let slug = text.toLowerCase()
        .replace(/[^a-z0-9\u0600-\u06FF\s-]/gu, '')
        .trim()
        .replaceAll(/[\s_-]+/g, '-');
    while (slug.startsWith('-')) slug = slug.slice(1);
    while (slug.endsWith('-')) slug = slug.slice(0, -1);
    return slug.slice(0, 50);
}

function _handleHeading(line, state, pushHtml) {
    const hMatch = line.match(/^(#{1,6})\s+(.*)/);
    if (!hMatch) return false;

    if (state.inList) { pushHtml('</' + state.listType + '>'); state.inList = false; }
    const level = hMatch[1].length;
    const headingText = hMatch[2];
    const pageMatch = headingText.match(/^Page\s+(\d+)/i);
    let slug = pageMatch ? `page-${pageMatch[1]}` : _slugifyHeading(headingText);
    if (slug) {
        const usedSlugs = state.usedSlugs || (state.usedSlugs = {});
        const seen = (usedSlugs[slug] || 0) + 1;
        usedSlugs[slug] = seen;
        if (seen > 1) slug = `${slug}-${seen}`;
    }
    const idAttr = slug ? ` id="${slug}" class="heading-anchor"` : '';
    pushHtml(`<h${level}${idAttr}>${parseInline(headingText)}</h${level}>`);
    return true;
}

function _handleBlockquote(line, state, pushHtml) {
    // Input is HTML-escaped before block parsing, so '>' arrives as '&gt;'.
    if (line.startsWith('&gt;')) {
        if (!state.inBlockquote) { pushHtml('<blockquote>'); state.inBlockquote = true; }
        pushHtml('<p>' + parseInline(line.replace(/^&gt; ?/, '')) + '</p>');
        return true;
    } else if (state.inBlockquote) {
        pushHtml('</blockquote>'); state.inBlockquote = false;
    }
    return false;
}

function _handleList(line, state, pushHtml) {
    const ulMatch = line.match(/^(\s*)([-*+])\s+(.*)/);
    const olMatch = line.match(/^(\s*)(\d+)\.\s+(.*)/);

    if (ulMatch || olMatch) {
        const type = ulMatch ? 'ul' : 'ol';
        const content = ulMatch ? ulMatch[3] : olMatch[3];
        if (!state.inList) { pushHtml('<' + type + '>'); state.inList = true; state.listType = type; }
        else if (state.inList && state.listType !== type) {
            pushHtml('</' + state.listType + '><' + type + '>');
            state.listType = type;
        }
        pushHtml('<li>' + parseInline(content) + '</li>');
        return true;
    } else if (state.inList && !line.match(/^\s+/)) {
        pushHtml('</' + state.listType + '>'); state.inList = false; state.listType = null;
    }
    return false;
}

function _openTableIfNeeded(state, pushHtml) {
    if (state.inTable) return;
    pushHtml('<div class="table-container"><table>');
    state.inTable = true;
    state.tableHasHead = false;
    state.tableHeadEmitted = false;
}

function _handleTableDivider(state, pushHtml) {
    if (!state.tableHasHead) {
        if (state.tableHeadEmitted) pushHtml('</thead>');
        pushHtml('<tbody>');
        state.tableHasHead = true;
    }
    return true;
}

function _tableCells(line) {
    return line
        .split('|')
        .map(s => s.trim())
        .filter((s, i, arr) => !(i === 0 && s === '') && !(i === arr.length - 1 && s === ''));
}

function _emitTableRow(cells, state, pushHtml) {
    if (!state.tableHasHead && !state.tableHeadEmitted) {
        pushHtml('<thead>');
        state.tableHeadEmitted = true;
    }
    const cellTag = state.tableHasHead ? 'td' : 'th';
    pushHtml('<tr>');
    cells.forEach(c => pushHtml('<' + cellTag + '>' + parseInline(c) + '</' + cellTag + '>'));
    pushHtml('</tr>');
}

function _closeTable(state, pushHtml) {
    pushHtml(_closeTableTags(state));
    state.inTable = false;
    state.tableHasHead = false;
    state.tableHeadEmitted = false;
}

function _handleTable(line, state, pushHtml) {
    const isTableLine = line.trim().startsWith('|') && line.trim().endsWith('|');
    if (!isTableLine) {
        if (state.inTable) _closeTable(state, pushHtml);
        return false;
    }

    _openTableIfNeeded(state, pushHtml);
    const isDivider = line.replaceAll(/[|\s-:]/g, '').length === 0;
    if (isDivider) return _handleTableDivider(state, pushHtml);
    _emitTableRow(_tableCells(line), state, pushHtml);
    return true;
}

function _closeTableTags(state) {
    // A table without a divider row never opened <tbody> or closed <thead>;
    // emit balanced tags either way so the DOM stays well-formed.
    return state.tableHasHead ? '</tbody></table></div>' : '</thead><tbody></tbody></table></div>';
}

function _closeOpenBlocks(state, pushHtml) {
    if (state.inList) { pushHtml('</' + state.listType + '>'); state.inList = false; state.listType = null; }
    if (state.inBlockquote) { pushHtml('</blockquote>'); state.inBlockquote = false; }
    if (state.inTable) { _closeTable(state, pushHtml); }
}

function processBlockElement(line, state, htmlBuilder) {
    const pushHtml = (str) => { htmlBuilder.html += str + '\n'; };

    if (!line) {
        _closeOpenBlocks(state, pushHtml);
        return;
    }

    if (/^-{3,}\s*$/.test(line)) {
        pushHtml('<hr>');
        return;
    }

    if (_handleHeading(line, state, pushHtml)) return;
    if (_handleBlockquote(line, state, pushHtml)) return;
    if (_handleList(line, state, pushHtml)) return;
    if (_handleTable(line, state, pushHtml)) return;

    pushHtml('<p>' + parseInline(line) + '</p>');
}

function _parseYamlFrontmatter(escaped) {
    let yamlHtml = '';
    let bodyText = escaped;

    if (escaped.startsWith('---\n') || escaped.startsWith('---\r\n')) {
        const lineBreak = escaped.startsWith('---\r\n') ? '\r\n' : '\n';
        const delimiter = lineBreak + '---' + lineBreak;
        const nextDash = escaped.indexOf(delimiter, 5);
        if (nextDash !== -1) {
            const yamlText = escaped.substring(4, nextDash);
            bodyText = escaped.substring(nextDash + delimiter.length);

            const lines = yamlText.split(lineBreak);
            let rowsHtml = '';
            lines.forEach(line => {
                const colonIdx = line.indexOf(':');
                if (colonIdx !== -1) {
                    const key = line.substring(0, colonIdx).trim();
                    const val = line.substring(colonIdx + 1).trim();
                    if (key && val) {
                        rowsHtml += `
                            <div class="js-flexrow-sm">
                                <span class="js-detail-label">${key}:</span>
                                <span class="js-strong-main">${val}</span>
                            </div>`;
                    }
                }
            });
            if (rowsHtml) {
                yamlHtml = `
                    <div class="glass-card js-hint-box">
                        <div class="js-sectionhead">
                            <i data-lucide="file-text" class="ic-14"></i> Document Frontmatter (YAML)
                        </div>
                        ${rowsHtml}
                    </div>`;
            }
        }
    }
    return { yamlHtml, bodyText };
}

const SAFE_HTML_TAGS = new Set([
    'b', 'i', 'u', 'strong', 'em', 'sup', 'sub', 'table', 'thead', 'tbody',
    'tr', 'th', 'td', 'code', 'pre', 'blockquote', 'ul', 'ol', 'li', 'span',
    'div', 'p'
]);
const SAFE_HTML_ATTRIBUTES = new Set(['colspan', 'rowspan', 'class', 'dir']);

function _restoreSafeHtmlSegment(segment) {
    return segment
        .replace(/&lt;br\s*\/?&gt;/gi, '<br>')
        .replace(/&lt;hr\s*\/?&gt;/gi, '<hr>')
        .replace(/&lt;(\/)?([a-z]+)\b((?:(?!&gt;)[\s\S])*?)&gt;/gi, (match, closeSlash, tagName, attrs) => {
            if (!SAFE_HTML_TAGS.has(tagName.toLowerCase())) return match;
            let cleanAttrs = '';
            if (attrs) {
                const decodedAttrs = attrs
                    .replaceAll('&quot;', '"')
                    .replaceAll('&#x27;', "'")
                    .replaceAll('&#039;', "'");
                const attrRegex = /\b([a-z]+)\s*=\s*["']([^"']*)["']/gi;
                let m;
                while ((m = attrRegex.exec(decodedAttrs)) !== null) {
                    if (SAFE_HTML_ATTRIBUTES.has(m[1].toLowerCase())) {
                        cleanAttrs += ` ${m[1]}="${m[2]}"`;
                    }
                }
            }
            return `<${closeSlash || ''}${tagName}${cleanAttrs}>`;
        });
}

function _restoreSafeHtml(html) {
    return html
        .split(/(<pre>[\s\S]*?<\/pre>)/g)
        .map((part, idx) => (idx % 2 === 1 ? part : _restoreSafeHtmlSegment(part)))
        .join('');
}

function _processLine(line, state, htmlBuilder) {
    if (line.trim().startsWith('```')) {
        if (state.inCodeBlock) {
            state.inCodeBlock = false;
            return '</code></pre>\n';
        }
        state.codeLang = line.trim().slice(3).trim().replaceAll(/[^a-zA-Z0-9_+-]/g, '');
        const langAttr = state.codeLang ? ` class="language-${state.codeLang}"` : '';
        const langLabel = state.codeLang ? `<span class="code-lang-label">${state.codeLang}</span>` : '';
        state.inCodeBlock = true;
        return `<pre>${langLabel}<code${langAttr}>`;
    }
    if (state.inCodeBlock) {
        return line + '\n';
    }

    htmlBuilder.html = '';
    processBlockElement(line, state, htmlBuilder);
    return htmlBuilder.html;
}

/**
 * Escapes raw markdown text into safe HTML entities using the browser's
 * built-in DOM text node — immune to injection and avoids manual chain
 * patterns flagged by SAST rules (Semgrep detect-replaceall-sanitization).
 * @param {string} raw - Raw string to HTML-encode.
 * @returns {string} HTML-entity-encoded string safe for innerHTML insertion.
 */
function escapeHtml(raw) {
    if (typeof document === 'undefined') {
        return String(raw)
            .replace(/&/g, '&amp;') // NOSONAR -- regexes are retained because the blocking Semgrep rule rejects replaceAll-based escaping.
            .replace(/</g, '&lt;') // NOSONAR -- see the compatibility rationale above.
            .replace(/>/g, '&gt;') // NOSONAR -- see the compatibility rationale above.
            .replace(/"/g, '&quot;') // NOSONAR -- see the compatibility rationale above.
            .replace(/'/g, '&#039;'); // NOSONAR -- see the compatibility rationale above.
    }
    const tn = document.createTextNode(raw);
    const div = document.createElement('div');
    div.appendChild(tn);
    return div.innerHTML;
}

/**
 * Escapes text for interpolation into a double-quoted HTML attribute.
 * escapeHtml() leaves quotes raw (innerHTML does not encode them), so a '"'
 * would terminate the attribute and allow event-handler injection.
 * @param {string} raw - Raw string to attribute-encode.
 * @returns {string} HTML-entity-encoded string safe inside "..." attributes.
 */
function escapeHtmlAttribute(raw) {
    // Regex replaces (not replaceAll) per the blocking Semgrep rule
    // javascript.audit.detect-replaceall-sanitization, matching the
    // non-DOM escapeHtml fallback above.
    return escapeHtml(raw)
        .replace(/"/g, '&quot;') // NOSONAR -- regex form required by detect-replaceall-sanitization.
        .replace(/'/g, '&#039;'); // NOSONAR -- see the compatibility rationale above.
}

function compileMarkdown(markdown) {
    if (!markdown) return '<p class="preview-empty">No content yet.</p>';

    const escaped = escapeHtml(markdown);

    const { yamlHtml, bodyText } = _parseYamlFrontmatter(escaped);
    const lines = bodyText.split('\n');
    let html = yamlHtml;

    const state = {
        inList: false,
        listType: null,
        inBlockquote: false,
        inCodeBlock: false,
        codeLang: '',
        inTable: false,
        tableHasHead: false,
        tableHeadEmitted: false,
        usedSlugs: {}
    };

    const htmlBuilder = { html: '' };

    for (const line of lines) {
        html += _processLine(line, state, htmlBuilder);
    }

    if (state.inCodeBlock) {
        html += '</code></pre>\n';
        state.inCodeBlock = false;
    }
    htmlBuilder.html = '';
    _closeOpenBlocks(state, (str) => { htmlBuilder.html += str + '\n'; });
    html += htmlBuilder.html;

    return _restoreSafeHtml(html);
}

if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
        escapeHtml,
        escapeHtmlAttribute,
        compileMarkdown,
        _slugifyHeading,
        _parseYamlFrontmatter,
        _restoreSafeHtml,
        _processLine,
        parseInline,
        replaceMarkdownLinks,
        isSafePreviewUrl,
        _escapeCssIdentifier,
        insertFormatting,
        applyPostRenderFeatures,
        restoreEditorDraftIfNeeded,
        collectEditorDraftFields,
        parseEditorDraftPayload,
        normalizeEditorDraftFieldForComparison,
        editorDraftKey,
        initDeepLinkScroll,
        setupScrollSync,
        copyTextToClipboard,
        initializeEditorDirtyGuard,
  initializeFullscreenToggle,
        createDebouncedRenderer
    };
}
