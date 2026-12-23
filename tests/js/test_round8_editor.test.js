/**
 * Round-8 audit remediation pins (H2): the session draft must persist EVERY
 * editor-form-associated editable field — not only the markdown textarea —
 * because a rejected save (rate limit, size cap, CAS conflict) re-renders
 * every field from the database. A markdown-only draft silently discarded
 * title/language/author edits exactly in the scenario the draft exists for.
 *
 * Pins cover: full-field restore after a simulated rejected-save reload,
 * save-landed draft clearing (including server-side strip/truncation
 * normalization), clean loads staying non-dirty, legacy raw-string draft
 * backward compatibility, and corrupt-draft handling.
 */
import { describe, it, expect, beforeEach } from 'vitest';
import {
  initializeEditorDirtyGuard,
  collectEditorDraftFields,
  parseEditorDraftPayload,
  normalizeEditorDraftFieldForComparison,
} from '../../static/js/editor.js';

const DRAFT_KEY = 'korda-editor-draft:v2:/docs/abc123/save/';
const LEGACY_KEY = 'korda-editor-draft:/docs/abc123/save/';

function renderEditorDom({ markdown = 'server content', title = 'Server Title', language = 'English', author = 'Server Author' } = {}) {
  document.body.innerHTML = `
    <form id="editor-form" action="/docs/abc123/save/"></form>
    <textarea id="markdown-input" name="refined_markdown">${markdown}</textarea>
    <input form="editor-form" id="meta-title" name="title" value="${title}" />
    <input form="editor-form" id="meta-language" name="language" value="${language}" />
    <input form="editor-form" id="meta-author" name="author" value="${author}" />
    <div id="unsaved-badge"></div>
    <div class="editor-status-bar"><span id="editor-char-word-count"></span></div>
  `;
  return {
    editor: document.getElementById('markdown-input'),
    form: document.getElementById('editor-form'),
    badge: document.getElementById('unsaved-badge'),
    titleInput: document.getElementById('meta-title'),
    languageInput: document.getElementById('meta-language'),
    authorInput: document.getElementById('meta-author'),
  };
}

function seedJsonDraft(fields) {
  sessionStorage.setItem(DRAFT_KEY, JSON.stringify({
    refined_markdown: 'server content',
    title: 'Server Title',
    language: 'English',
    author: 'Server Author',
    ...fields,
  }));
}

describe('round8 editor draft persistence (H2)', () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  it('restores every form-associated field after a simulated rejected-save reload', () => {
    // Phase 1: the user edits the markdown AND metadata, then submits. The
    // synchronous submit flush is the last write before navigation tears the
    // page down.
    let dom = renderEditorDom();
    initializeEditorDirtyGuard(dom.editor);
    dom.editor.value = 'rejected markdown work';
    dom.titleInput.value = 'Rejected Title';
    dom.languageInput.value = 'Arabic';
    dom.authorInput.value = 'Rejected Author';
    dom.editor.dispatchEvent(new Event('input', { bubbles: true }));
    dom.form.dispatchEvent(new Event('submit'));

    // Phase 2: the save is rejected (rate limit / CAS conflict) and the
    // redirect re-renders every field from the database — the pre-edit values.
    dom = renderEditorDom();
    const refresh = initializeEditorDirtyGuard(dom.editor);

    expect(dom.editor.value).toBe('rejected markdown work');
    expect(dom.titleInput.value).toBe('Rejected Title');
    expect(dom.languageInput.value).toBe('Arabic');
    expect(dom.authorInput.value).toBe('Rejected Author');
    expect(document.getElementById('editor-draft-notice')).not.toBeNull();
    // The restoration is programmatic — no input events fire — yet the dirty
    // state must still register so the badge and beforeunload guard protect
    // the recovered work.
    refresh();
    expect(dom.badge.style.display).toBe('inline');
  });

  it('restores a metadata-only divergence even when the markdown landed', () => {
    // The markdown save landed but the metadata edit was still in the draft
    // because the whole save was rejected — divergence in ANY field is proof
    // the save did not land, and every field must recover.
    const dom = renderEditorDom();
    seedJsonDraft({ title: 'Unsaved Title Edit' });
    const refresh = initializeEditorDirtyGuard(dom.editor);

    expect(dom.editor.value).toBe('server content');
    expect(dom.titleInput.value).toBe('Unsaved Title Edit');
    expect(document.getElementById('editor-draft-notice')).not.toBeNull();
    refresh();
    expect(dom.badge.style.display).toBe('inline');
  });

  it('clears the whole draft when server-rendered values confirm the save landed', () => {
    const dom = renderEditorDom();
    seedJsonDraft({});
    const refresh = initializeEditorDirtyGuard(dom.editor);

    expect(sessionStorage.getItem(DRAFT_KEY)).toBeNull();
    expect(dom.editor.value).toBe('server content');
    expect(dom.titleInput.value).toBe('Server Title');
    expect(document.getElementById('editor-draft-notice')).toBeNull();
    refresh();
    expect(dom.badge.style.display).toBe('none');
  });

  it('treats whitespace-only metadata divergence as landed after server-side stripping', () => {
    // The server strips metadata on save: a draft carrying the user's raw
    // trailing space round-trips into the stripped input value. Without
    // normalization-aware comparison the draft would restore forever and
    // invite redundant re-saves (each one burning re-embed spend).
    const dom = renderEditorDom();
    seedJsonDraft({ title: 'Server Title  ' });
    initializeEditorDirtyGuard(dom.editor);

    expect(sessionStorage.getItem(DRAFT_KEY)).toBeNull();
    expect(dom.titleInput.value).toBe('Server Title');
    expect(document.getElementById('editor-draft-notice')).toBeNull();
  });

  it('treats over-cap metadata as landed after server-side truncation', () => {
    // field_limits caps title at 255 server-side: a 300-char draft can only
    // ever persist as its 255-char truncation, so comparing the untruncated
    // draft would restore-loop a save that landed as fully as it ever can.
    const dom = renderEditorDom({ title: 'x'.repeat(255) });
    seedJsonDraft({ title: 'x'.repeat(300) });
    initializeEditorDirtyGuard(dom.editor);

    expect(sessionStorage.getItem(DRAFT_KEY)).toBeNull();
    expect(dom.titleInput.value).toBe('x'.repeat(255));
    expect(document.getElementById('editor-draft-notice')).toBeNull();
  });

  it('restores genuinely divergent over-cap-length metadata when the truncation differs', () => {
    // Discriminator for the cap normalization: a draft whose first 255 code
    // points do NOT match the server value is real unsaved work, not a
    // truncation artifact — it must restore.
    const dom = renderEditorDom({ title: 'x'.repeat(255) });
    seedJsonDraft({ title: 'y'.repeat(300) });
    initializeEditorDirtyGuard(dom.editor);

    expect(dom.titleInput.value).toBe('y'.repeat(300));
    expect(document.getElementById('editor-draft-notice')).not.toBeNull();
  });

  it('an unedited load without a draft does not dirty the guard', () => {
    const dom = renderEditorDom();
    const refresh = initializeEditorDirtyGuard(dom.editor);

    expect(document.getElementById('editor-draft-notice')).toBeNull();
    refresh();
    expect(dom.badge.style.display).toBe('none');
  });

  it('persists metadata edits into the draft even when the markdown is untouched', async () => {
    // A title-only edit is exactly the loss class of the original bug: the
    // debounced writer must capture it without any markdown keystroke.
    const dom = renderEditorDom();
    initializeEditorDirtyGuard(dom.editor);
    dom.titleInput.value = 'Typed Title Only';
    dom.titleInput.dispatchEvent(new Event('input', { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 500));

    const persisted = JSON.parse(sessionStorage.getItem(DRAFT_KEY));
    expect(persisted.title).toBe('Typed Title Only');
    expect(persisted.refined_markdown).toBe('server content');
    expect(persisted.language).toBe('English');
    expect(persisted.author).toBe('Server Author');
  });

  it('treats a legacy raw-string draft as markdown-only and restores it', () => {
    // Backward compatibility across deployment rollover: drafts written by
    // the pre-object format are raw markdown strings and must still recover.
    const dom = renderEditorDom();
    sessionStorage.setItem(LEGACY_KEY, 'legacy unsaved markdown');
    initializeEditorDirtyGuard(dom.editor);

    expect(dom.editor.value).toBe('legacy unsaved markdown');
    expect(dom.titleInput.value).toBe('Server Title');
    expect(document.getElementById('editor-draft-notice')).not.toBeNull();
  });

  it('does not misparse a legacy draft whose markdown is itself valid JSON', () => {
    // Ingested JSON source documents make a markdown buffer of exactly
    // '{"a": 1}' plausible: it parses as valid JSON but lacks the markdown
    // field key, so treating it as a field map would silently discard the
    // user's work — it must fall back to the legacy markdown shape.
    const dom = renderEditorDom();
    sessionStorage.setItem(LEGACY_KEY, '{"a": 1}');
    initializeEditorDirtyGuard(dom.editor);

    expect(dom.editor.value).toBe('{"a": 1}');
    expect(document.getElementById('editor-draft-notice')).not.toBeNull();
  });

  it('falls back to legacy markdown restore for field-map-shaped JSON with non-string values', () => {
    // A JSON object whose markdown key is not a string cannot be a draft this
    // writer produces — the object shape is always string-valued. Rather than
    // dropping potentially real work, the safe direction treats the raw text
    // as a legacy markdown draft (which it genuinely is for a user editing a
    // JSON-shaped document).
    const dom = renderEditorDom();
    const corruptish = JSON.stringify({ refined_markdown: 42, title: null });
    sessionStorage.setItem(LEGACY_KEY, corruptish);
    const refresh = initializeEditorDirtyGuard(dom.editor);

    expect(dom.editor.value).toBe(corruptish);
    expect(document.getElementById('editor-draft-notice')).not.toBeNull();
    refresh();
    expect(dom.badge.style.display).toBe('inline');
  });

  it('treats a JSON string scalar as legacy markdown text, not a field map', () => {
    // Valid JSON but not an object: the raw text — quotes included, exactly
    // as the legacy writer stored it — is the markdown draft.
    const dom = renderEditorDom();
    sessionStorage.setItem(LEGACY_KEY, '"just a json string scalar"');
    initializeEditorDirtyGuard(dom.editor);
    expect(dom.editor.value).toBe('"just a json string scalar"');
    expect(document.getElementById('editor-draft-notice')).not.toBeNull();
  });

  it('never JSON-parses the legacy key — field-map-shaped markdown restores intact (CodeRabbit PRRT_kwDOTRHqtc7H1GdN)', () => {
    // The exact confusion case: a legacy raw draft whose markdown text IS
    // field-map-shaped JSON. The pre-versioning parser read it as a field
    // map, matched refined_markdown against the live content, and DELETED
    // the draft as landed — silently discarding the JSON document the user
    // was editing. The legacy key is raw markdown by construction.
    const dom = renderEditorDom();
    const jsonMarkdown = '{"refined_markdown":"server content"}';
    sessionStorage.setItem(LEGACY_KEY, jsonMarkdown);
    initializeEditorDirtyGuard(dom.editor);

    expect(dom.editor.value).toBe(jsonMarkdown);
    expect(document.getElementById('editor-draft-notice')).not.toBeNull();
    expect(sessionStorage.getItem(LEGACY_KEY)).not.toBeNull();
  });

  it('a clean pagehide writes no draft (CodeRabbit PRRT_kwDOTRHqtc7H1GdU)', () => {
    // The user made no edits: persisting a snapshot of unchanged values
    // fabricates "unsaved work" that a later open restores over newer
    // cross-tab content with a false recovery notice.
    const dom = renderEditorDom();
    initializeEditorDirtyGuard(dom.editor);
    globalThis.dispatchEvent(new Event('pagehide'));

    expect(sessionStorage.getItem(DRAFT_KEY)).toBeNull();
  });

  it('a type-then-exact-revert clears the stale draft on flush', async () => {
    // The reverted buffer is not unsaved work: the debounced write that
    // captured the dirty state must not survive the return to initial values,
    // or a false recovery notice greets the next visit.
    const dom = renderEditorDom();
    initializeEditorDirtyGuard(dom.editor);
    dom.titleInput.value = 'Momentary Edit';
    dom.titleInput.dispatchEvent(new Event('input', { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 500));
    expect(sessionStorage.getItem(DRAFT_KEY)).not.toBeNull();

    dom.titleInput.value = 'Server Title';
    dom.titleInput.dispatchEvent(new Event('input', { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 500));
    expect(sessionStorage.getItem(DRAFT_KEY)).toBeNull();
  });

  it('writeDraft merge-preserves values for inputs absent mid-session', async () => {
    // Seed a draft carrying an author edit, then remove the author input
    // from the DOM (the processing-state template shape). A later debounced
    // flush rebuilding the snapshot from live fields must not drop the only
    // copy of the author edit.
    const dom = renderEditorDom();
    initializeEditorDirtyGuard(dom.editor);
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify({
      refined_markdown: 'server content',
      title: 'Server Title',
      language: 'English',
      author: 'Unsaved Author Edit',
    }));
    dom.authorInput.remove();
    dom.editor.value = 'fresh typing';
    dom.editor.dispatchEvent(new Event('input', { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 500));

    const persisted = JSON.parse(sessionStorage.getItem(DRAFT_KEY));
    expect(persisted.author).toBe('Unsaved Author Edit');
    expect(persisted.refined_markdown).toBe('fresh typing');
  });

  it('retains draft values for inputs the processing template omits (CodeRabbit PRRT_kwDOTRHqtc7H1GdQ)', () => {
    // While PENDING the detail template omits metadata inputs entirely. The
    // markdown and title can still match their server values, but deleting
    // the draft then would destroy the only recovery copy of the author
    // edit — absence is not evidence of landing.
    document.body.innerHTML = `
      <form id="editor-form" action="/docs/abc123/save/"></form>
      <textarea id="markdown-input" name="refined_markdown">server content</textarea>
      <input form="editor-form" id="meta-title" name="title" value="Server Title" />
      <div id="unsaved-badge"></div>
      <div class="editor-status-bar"><span id="editor-char-word-count"></span></div>
    `;
    const editor = document.getElementById('markdown-input');
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify({
      refined_markdown: 'server content',
      title: 'Server Title',
      language: 'Arabic',
      author: 'Unsaved Author Edit',
    }));
    initializeEditorDirtyGuard(editor);

    // Not deletable: the author/language values are unverifiable, so the
    // landed verdict must hold open and the draft survive intact.
    expect(sessionStorage.getItem(DRAFT_KEY)).not.toBeNull();
    const persisted = JSON.parse(sessionStorage.getItem(DRAFT_KEY));
    expect(persisted.author).toBe('Unsaved Author Edit');
  });

  it('clears when absent-keyed draft values are empty strings (no user work at stake)', () => {
    // Discriminator: an absent key carrying only '' is evidence-free — no
    // typed content can be lost — so it must not hold the verdict open.
    document.body.innerHTML = `
      <form id="editor-form" action="/docs/abc123/save/"></form>
      <textarea id="markdown-input" name="refined_markdown">server content</textarea>
      <input form="editor-form" id="meta-title" name="title" value="Server Title" />
      <div id="unsaved-badge"></div>
      <div class="editor-status-bar"><span id="editor-char-word-count"></span></div>
    `;
    const editor = document.getElementById('markdown-input');
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify({
      refined_markdown: 'server content',
      title: 'Server Title',
      language: '',
      author: '',
    }));
    initializeEditorDirtyGuard(editor);

    expect(sessionStorage.getItem(DRAFT_KEY)).toBeNull();
  });
});

describe('round8 readonly and deletion keyboard guards (CodeRabbit adjudication)', () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  it('Ctrl+S does not submit when the form carries a confirmed-deletion marker', () => {
    // The missing-document poll disables the save button but the keyboard
    // path calls requestSubmit() directly — submitting after deletion
    // redirects the user away from unsaved work they were told to copy.
    const dom = renderEditorDom();
    dom.form.dataset.deletionConfirmed = 'true';
    let submitted = false;
    dom.form.addEventListener('submit', (e) => {
      e.preventDefault();
      submitted = true;
    });
    // The editor module wires its document-level keydown on import/init;
    // simulate the exact guarded branch by dispatching the keydown shape.
    const guard = initializeEditorDirtyGuard(dom.editor);
    expect(guard).not.toBeNull();
    const event = new KeyboardEvent('keydown', { key: 's', ctrlKey: true, bubbles: true });
    dom.editor.dispatchEvent(event);
    expect(submitted).toBe(false);
  });
});

describe('round8 draft helper units', () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  it('collectEditorDraftFields keys the textarea and named metadata inputs, skipping unnamed controls', () => {
    const dom = renderEditorDom();
    const unnamed = document.createElement('input');
    unnamed.setAttribute('form', 'editor-form');
    document.body.appendChild(unnamed);

    const fields = collectEditorDraftFields(dom.editor);
    expect(fields.map((f) => f.name)).toEqual(['refined_markdown', 'title', 'language', 'author']);
  });

  it('parseEditorDraftPayload accepts the object shape and falls back for scalars and arrays', () => {
    expect(parseEditorDraftPayload('{"refined_markdown": "x", "title": "t"}', 'refined_markdown')).toEqual({
      refined_markdown: 'x',
      title: 't',
    });
    // Valid JSON scalars/arrays are legacy markdown text, not field maps.
    expect(parseEditorDraftPayload('123', 'refined_markdown')).toEqual({ refined_markdown: '123' });
    expect(parseEditorDraftPayload('[1, 2]', 'refined_markdown')).toEqual({ refined_markdown: '[1, 2]' });
    expect(parseEditorDraftPayload('null', 'refined_markdown')).toEqual({ refined_markdown: 'null' });
    expect(parseEditorDraftPayload('## plain markdown', 'refined_markdown')).toEqual({
      refined_markdown: '## plain markdown',
    });
  });

  it('normalizeEditorDraftFieldForComparison strips NULs only for the markdown buffer', () => {
    const dom = renderEditorDom();
    expect(normalizeEditorDraftFieldForComparison(dom.editor, dom.editor, 'a\0b  ')).toBe('ab');
    // Metadata keeps embedded NULs (the server only strips the markdown) but
    // loses outer whitespace.
    expect(normalizeEditorDraftFieldForComparison(dom.titleInput, dom.editor, '  padded  ')).toBe('padded');
  });
});
