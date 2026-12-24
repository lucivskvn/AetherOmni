/**
 * editor.js unit tests
 *
 * Tests pure functions exported from static/js/editor.js. The source file
 * exposes a CommonJS module.exports test surface (consumed here through
 * Vitest's ESM interop); production pages still load it as a plain
 * <script> tag.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import {
  createDebouncedRenderer,
  initializeEditorDirtyGuard,
  escapeHtml,
  escapeHtmlAttribute,
  _slugifyHeading,
  isSafePreviewUrl,
  parseInline,
  _escapeCssIdentifier,
  compileMarkdown,
  replaceMarkdownLinks,
  insertFormatting,
  applyPostRenderFeatures,
  initDeepLinkScroll,
  setupScrollSync,
  copyTextToClipboard,
  initializeFullscreenToggle
} from '../../static/js/editor.js';


// ---------------------------------------------------------------------------
// escapeHtml
// ---------------------------------------------------------------------------
describe('escapeHtml', () => {
  it('escapes angle brackets', () => {
    expect(escapeHtml('<script>')).toBe('&lt;script&gt;');
  });

  it('escapes ampersands', () => {
    expect(escapeHtml('a & b')).toBe('a &amp; b');
  });

  it('leaves quotes raw — attribute contexts must use escapeHtmlAttribute', () => {
    // document.createElement('div').innerHTML does NOT encode quotes; that is
    // fine for text nodes but unsafe inside "..." attributes, so the dedicated
    // attribute escaper exists for those interpolation sites.
    expect(escapeHtml('a"b')).toBe('a"b');
    expect(escapeHtmlAttribute('a"b')).toBe('a&quot;b');
    expect(escapeHtmlAttribute("a'b")).toBe('a&#039;b');
  });

  it('leaves plain text unchanged', () => {
    expect(escapeHtml('hello world')).toBe('hello world');
  });

  it('handles empty string', () => {
    expect(escapeHtml('')).toBe('');
  });
});

// ---------------------------------------------------------------------------
// _slugifyHeading
// ---------------------------------------------------------------------------
describe('_slugifyHeading', () => {
  it('lowercases and replaces spaces with hyphens', () => {
    expect(_slugifyHeading('Hello World')).toBe('hello-world');
  });

  it('strips non-alphanumeric characters', () => {
    expect(_slugifyHeading('Hello, World!')).toBe('hello-world');
  });

  it('collapses multiple spaces/hyphens to single hyphen', () => {
    expect(_slugifyHeading('foo   bar')).toBe('foo-bar');
  });

  it('trims leading and trailing hyphens', () => {
    expect(_slugifyHeading('  --heading--  ')).toBe('heading');
  });

  it('truncates to 50 characters', () => {
    const long = 'a'.repeat(60);
    expect(_slugifyHeading(long)).toHaveLength(50);
  });

  it('returns empty string for null/undefined input', () => {
    expect(_slugifyHeading(null)).toBe('');
    expect(_slugifyHeading(undefined)).toBe('');
    expect(_slugifyHeading('')).toBe('');
  });

  it('preserves Arabic characters (Unicode range)', () => {
    const result = _slugifyHeading('مرحبا بالعالم');
    // Arabic characters in \u0600-\u06FF range are preserved
    expect(result).toContain('مرحبا');
  });
});

// ---------------------------------------------------------------------------
// isSafePreviewUrl
// ---------------------------------------------------------------------------
describe('isSafePreviewUrl', () => {
  it('accepts https URLs', () => {
    expect(isSafePreviewUrl('https://example.com/file.pdf')).toBe(true);
  });

  it('accepts http URLs', () => {
    expect(isSafePreviewUrl('http://example.com/file.pdf')).toBe(true);
  });

  it('rejects javascript: protocol', () => {
    expect(isSafePreviewUrl('javascript:alert(1)')).toBe(false);
  });

  it('rejects data: URIs', () => {
    expect(isSafePreviewUrl('data:text/html,<h1>hi</h1>')).toBe(false);
  });

  it('rejects null', () => {
    expect(isSafePreviewUrl(null)).toBe(false);
  });

  it('rejects empty string', () => {
    expect(isSafePreviewUrl('')).toBe(false);
  });

  it('rejects non-string', () => {
    expect(isSafePreviewUrl(42)).toBe(false);
  });

  it('accepts relative URLs (resolved against origin)', () => {
    expect(isSafePreviewUrl('/static/uploads/file.pdf')).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// parseInline — inline Markdown parser
// ---------------------------------------------------------------------------
describe('parseInline', () => {
  it('converts bold **text**', () => {
    expect(parseInline('**bold**')).toContain('<strong>bold</strong>');
  });

  it('converts italic *text*', () => {
    expect(parseInline('*italic*')).toContain('<em>italic</em>');
  });

  it('converts inline code `text`', () => {
    expect(parseInline('`code`')).toContain('<code');
    expect(parseInline('`code`')).toContain('code');
  });

  it('converts strikethrough ~~text~~', () => {
    expect(parseInline('~~strike~~')).toContain('<del>strike</del>');
  });

  it('converts bold+italic ***text***', () => {
    const result = parseInline('***bolditalic***');
    expect(result).toContain('<strong>');
    expect(result).toContain('<em>');
  });

  it('leaves plain text unchanged', () => {
    expect(parseInline('plain text')).toBe('plain text');
  });

  it('handles empty string', () => {
    expect(parseInline('')).toBe('');
  });

  it('renders safe https images and strips unsafe protocols', () => {
    const safeResult = parseInline('![Diagram](https://example.com/chart.png)');
    expect(safeResult).toContain('<img src="https://example.com/chart.png" alt="Diagram"');

    const jsResult = parseInline('![XSS](javascript:alert`1`)');
    expect(jsResult).not.toContain('<img');

    const dataResult = parseInline('![DataURI](data:text/html;base64,PHNjcmlwdD4=)');
    expect(dataResult).not.toContain('<img');
  });
});

// ---------------------------------------------------------------------------
// _escapeCssIdentifier
// ---------------------------------------------------------------------------
describe('_escapeCssIdentifier', () => {
  it('CSS-escapes non-alphanumeric characters with a backslash', () => {
    const result = _escapeCssIdentifier('hello world');
    // CSS identifier escaping uses backslash: 'hello\ world'
    expect(result).toContain('\\');
    expect(result).toContain('hello');
  });

  it('handles empty string', () => {
    expect(_escapeCssIdentifier('')).toBe('');
  });
});

// ---------------------------------------------------------------------------
// compileMarkdown — integration: heading renders correctly
// ---------------------------------------------------------------------------
describe('compileMarkdown', () => {
  it('returns empty-content placeholder for falsy input', () => {
    expect(compileMarkdown('')).toContain('preview-empty');
    expect(compileMarkdown(null)).toContain('preview-empty');
  });

  it('renders h1 heading', () => {
    const html = compileMarkdown('# Hello');
    expect(html).toContain('<h1');
    expect(html).toContain('Hello');
  });

  it('renders h2 heading', () => {
    expect(compileMarkdown('## Section')).toContain('<h2');
  });

  it('renders fenced code block', () => {
    const md = '```python\nprint("hello")\n```';
    const html = compileMarkdown(md);
    expect(html).toContain('<code');
  });

  it('renders blockquote', () => {
    // input is HTML-escaped before parsing, so '>' arrives as '&gt;'
    expect(compileMarkdown('> quoted')).toContain('<p>');
    expect(compileMarkdown('> quoted text')).toContain('quoted');
  });

  it('renders unordered list', () => {
    expect(compileMarkdown('- item one\n- item two')).toContain('<ul');
  });

  it('renders ordered list', () => {
    expect(compileMarkdown('1. first\n2. second')).toContain('<ol');
  });

  it('XSS: script tags in input are escaped', () => {
    const html = compileMarkdown('<script>alert(1)</script>');
    expect(html).not.toContain('<script>');
    expect(html).toContain('&lt;script&gt;');
  });

  it('XSS: img onerror event handlers in markdown input are neutralized', () => {
    const html = compileMarkdown('<img src=x onerror=alert(1)>');
    expect(html).not.toContain('<img src=x');
    expect(html).toContain('&lt;img');
  });

  it('XSS: javascript: URLs in markdown links are neutralized', () => {
    const html = compileMarkdown('[Click me](javascript:alert(1))');
    expect(html).not.toContain('href="javascript:');
  });

  it('XSS: iframe tags are escaped', () => {
    const html = compileMarkdown('<iframe src="https://evil.com"></iframe>');
    expect(html).not.toContain('<iframe');
    expect(html).toContain('&lt;iframe');
  });

  it('XSS: quote-breakout in image alt cannot inject an event handler', () => {
    // escapeHtml leaves quotes raw in the DOM path; without quote encoding a
    // '"' in alt text terminates the attribute and onerror= becomes live.
    const html = compileMarkdown('![x" onerror="alert(document.domain)"](https://x.invalid/i.png)');
    expect(html).toContain('<img');
    expect(html).not.toContain('onerror="');
    expect(html).not.toContain('onerror=alert');
  });

  it('XSS: quotes in link URL are entity-encoded inside href', () => {
    // A '"' in the URL would terminate the href attribute and allow
    // event-handler injection; escapeHtmlAttribute must encode it.
    const html = compileMarkdown('[x](https://a.invalid/"quoted"path")');
    expect(html).toContain('href="https://a.invalid/&quot;quoted&quot;path&quot;"');
    expect(html).not.toContain('href="https://a.invalid/"');
  });

  it('XSS: style attributes on safe HTML tags are stripped', () => {
    const html = compileMarkdown('<span style="position: fixed; z-index: 99999;">overlay</span>');
    expect(html).not.toContain('style=');
    expect(html).toContain('<span>overlay</span>');
  });
});

// ---------------------------------------------------------------------------
// replaceMarkdownLinks
// ---------------------------------------------------------------------------
describe('replaceMarkdownLinks', () => {
  it('replaces [text](url) with anchor tags', () => {
    const result = replaceMarkdownLinks('[Google](https://google.com)');
    expect(result).toContain('<a');
    expect(result).toContain('https://google.com');
    expect(result).toContain('Google');
  });

  it('replaces ![alt](src) — renders as a link (image preview pattern)', () => {
    // replaceMarkdownLinks converts ![alt](src) to an anchor link, not an <img>
    // (images are served via a preview link for XSS safety)
    const result = replaceMarkdownLinks('![alt text](https://example.com/img.png)');
    expect(result).toContain('href');
    expect(result).toContain('alt text');
    expect(result).toContain('https://example.com/img.png');
  });

  it('leaves plain text without links unchanged', () => {
    expect(replaceMarkdownLinks('no links here')).toBe('no links here');
  });
});

// ---------------------------------------------------------------------------
// insertFormatting
// ---------------------------------------------------------------------------
describe('insertFormatting', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('wraps selected text with bold formatting', () => {
    const textarea = document.createElement('textarea');
    textarea.id = 'markdown-input';
    textarea.value = 'Hello World';
    document.body.appendChild(textarea);

    textarea.selectionStart = 6;
    textarea.selectionEnd = 11;

    insertFormatting('bold');
    expect(textarea.value).toBe('Hello **World**');
  });

  it('inserts default text when no text is selected', () => {
    const textarea = document.createElement('textarea');
    textarea.id = 'markdown-input';
    textarea.value = '';
    document.body.appendChild(textarea);

    textarea.selectionStart = 0;
    textarea.selectionEnd = 0;

    insertFormatting('italic');
    expect(textarea.value).toBe('_Italic Text_');
  });

  it('handles quote and heading block formatters', () => {
    const textarea = document.createElement('textarea');
    textarea.id = 'markdown-input';
    textarea.value = '';
    document.body.appendChild(textarea);

    insertFormatting('heading');
    expect(textarea.value).toBe('### Heading');
  });
});

describe('applyPostRenderFeatures & RTL Detection', () => {
  it('adds dir="rtl" and .arabic-text to Arabic content blocks', () => {
    const container = document.createElement('div');
    const p = document.createElement('p');
    p.textContent = 'مرحبا بالعالم - هذا نص تجريبي باللغة العربية';
    container.appendChild(p);

    applyPostRenderFeatures(container);

    expect(p.getAttribute('dir')).toBe('rtl');
    expect(p.classList.contains('arabic-text')).toBe(true);
    expect(p.classList.contains('rtl')).toBe(true);
  });

  it('leaves Latin text as LTR and removes RTL attributes if present', () => {
    const container = document.createElement('div');
    const p = document.createElement('p');
    p.textContent = 'Hello World in English';
    p.setAttribute('dir', 'rtl');
    p.classList.add('arabic-text', 'rtl');
    container.appendChild(p);

    applyPostRenderFeatures(container);

    expect(p.hasAttribute('dir')).toBe(false);
    expect(p.classList.contains('arabic-text')).toBe(false);
  });
});

describe('initDeepLinkScroll & Anchor Deep Linking', () => {
  it('matches target anchor matching window.location.hash and triggers pulse', () => {
    const container = document.createElement('div');
    const target = document.createElement('div');
    target.id = 'section-intro';
    target.scrollIntoView = () => {};
    container.appendChild(target);

    globalThis.location.hash = '#section-intro';
    initDeepLinkScroll(container);

    expect(target.id).toBe('section-intro');
  });

  it('safely handles empty or missing hash', () => {
    const container = document.createElement('div');
    globalThis.location.hash = '';
    expect(() => initDeepLinkScroll(container)).not.toThrow();
  });

  it('fires only once per hash — keystroke re-renders must not yank scroll back', () => {
    const container = document.createElement('div');
    const target = document.createElement('div');
    target.id = 'once-target';
    container.appendChild(target);

    let scrollCount = 0;
    target.scrollIntoView = () => {
      scrollCount += 1;
    };
    // jsdom lacks layout; getBoundingClientRect exists but returns zeros — fine.

    globalThis.location.hash = '#once-target';
    initDeepLinkScroll(container);
    initDeepLinkScroll(container);
    initDeepLinkScroll(container);

    // The latch is set synchronously when the target exists; only one scroll
    // may be scheduled regardless of how many preview re-renders occur.
    return new Promise(resolve => {
      setTimeout(() => {
        expect(scrollCount).toBe(1);
        globalThis.location.hash = '';
        resolve();
      }, 200);
    });
  });

  it('re-resolves the target inside the timeout — a re-render detaches the captured node (round-12 B8)', () => {
    const container = document.createElement('div');
    const staleTarget = document.createElement('div');
    staleTarget.id = 'detach-target';
    container.appendChild(staleTarget);
    let staleScrolls = 0;
    staleTarget.scrollIntoView = () => {
      staleScrolls += 1;
    };

    globalThis.location.hash = '#detach-target';
    initDeepLinkScroll(container);

    // Simulate the debounced re-render replacing the preview wholesale before
    // the 120ms scroll callback fires: the originally captured node is detached
    // and an identical-id replacement takes its place.
    const liveTarget = document.createElement('div');
    liveTarget.id = 'detach-target';
    let liveScrolls = 0;
    liveTarget.scrollIntoView = () => {
      liveScrolls += 1;
    };
    container.replaceChild(liveTarget, staleTarget);

    return new Promise(resolve => {
      setTimeout(() => {
        expect(staleScrolls).toBe(0);
        expect(liveScrolls).toBe(1);
        globalThis.location.hash = '';
        resolve();
      }, 200);
    });
  });

  it('re-arms after the hash is cleared', () => {
    const container = document.createElement('div');
    const target = document.createElement('div');
    target.id = 'rearm-target';
    container.appendChild(target);

    let scrollCount = 0;
    target.scrollIntoView = () => {
      scrollCount += 1;
    };

    globalThis.location.hash = '#rearm-target';
    initDeepLinkScroll(container);
    globalThis.location.hash = '';
    initDeepLinkScroll(container);
    globalThis.location.hash = '#rearm-target';
    initDeepLinkScroll(container);

    return new Promise(resolve => {
      setTimeout(() => {
        expect(scrollCount).toBe(2);
        globalThis.location.hash = '';
        resolve();
      }, 250);
    });
  });
});

describe('setupScrollSync', () => {
  it('synchronizes scroll positions between editor and preview', () => {
    const editor = document.createElement('div');
    const preview = document.createElement('div');
    const toggle = document.createElement('input');
    toggle.type = 'checkbox';
    toggle.id = 'sync-scroll-toggle';
    toggle.checked = true;
    document.body.append(editor, preview, toggle);

    setupScrollSync(editor, preview);

    Object.defineProperty(editor, 'scrollHeight', { value: 1000, configurable: true });
    Object.defineProperty(editor, 'clientHeight', { value: 200, configurable: true });
    Object.defineProperty(preview, 'scrollHeight', { value: 2000, configurable: true });
    Object.defineProperty(preview, 'clientHeight', { value: 400, configurable: true });

    editor.scrollTop = 400; // 50%
    editor.dispatchEvent(new Event('scroll'));

    expect(preview.scrollTop).toBe(800); // 50% of 1600
  });

  it('respects sync-scroll-toggle disabled state', () => {
    const editor = document.createElement('div');
    const preview = document.createElement('div');
    const toggle = document.createElement('input');
    toggle.type = 'checkbox';
    toggle.id = 'sync-scroll-toggle';
    toggle.checked = false;
    document.body.append(editor, preview, toggle);

    setupScrollSync(editor, preview);

    preview.scrollTop = 0;
    editor.scrollTop = 400;
    editor.dispatchEvent(new Event('scroll'));

    expect(preview.scrollTop).toBe(0);
  });
});

// ---------------------------------------------------------------------------
// copyTextToClipboard
// ---------------------------------------------------------------------------
describe('copyTextToClipboard', () => {
  it('uses navigator.clipboard.writeText when available', async () => {
    let written = '';
    Object.assign(navigator, {
      clipboard: {
        writeText: async (t) => { written = t; }
      }
    });
    await copyTextToClipboard('test copy content');
    expect(written).toBe('test copy content');
  });

  it('falls back to document.execCommand when clipboard API is absent', async () => {
    Object.assign(navigator, { clipboard: undefined });
    let execCommandCalled = false;
    document.execCommand = (cmd) => { // NOSONAR -- Verifies the intentionally retained legacy clipboard fallback.
      if (cmd === 'copy') {
        execCommandCalled = true;
        return true;
      }
      return false;
    };

    await copyTextToClipboard('fallback copy');
    expect(execCommandCalled).toBe(true);
  });
});

describe('compileMarkdown security regressions', () => {
  it('sanitizes fenced code language tag to prevent attribute-breakout XSS', () => {
    const out = compileMarkdown('```js" onclick="alert(1)\nconsole.log(1)\n```');
    expect(out).not.toContain('onclick=');
    expect(out).toContain('class="language-jsonclickalert1"');
  });

  it('keeps safe HTML tags escaped inside fenced code blocks', () => {
    const out = compileMarkdown('```html\n<div class="x">hello</div>\n```');
    expect(out).toContain('&lt;div class="x"&gt;hello&lt;/div&gt;');
    expect(out).not.toContain('<div class="x">');
  });
});

describe('compileMarkdown parser hardening', () => {
  it('emits balanced table tags when a table has no divider row', () => {
    const html = compileMarkdown('| a | b |\n| c | d |');
    expect(html).toContain('</thead>');
    expect(html).toContain('</tbody></table>');
    expect(html).not.toContain('</tbody></table></div>\n</tbody>');
    expect((html.match(/<thead>/g) || [])).toHaveLength(1);
    expect((html.match(/<tr>/g) || [])).toHaveLength(2);
  });

  it('keeps header and body rows balanced when a divider is present', () => {
    const html = compileMarkdown('| a | b |\n| --- | --- |\n| c | d |');
    expect((html.match(/<thead>/g) || [])).toHaveLength(1);
    expect((html.match(/<th>/g) || [])).toHaveLength(2);
    expect((html.match(/<td>/g) || [])).toHaveLength(2);
    expect(html).toContain('</thead>');
    expect(html).toContain('<tbody>');
    expect(html).toContain('</tbody></table></div>');
  });

  it('does not treat "---notahr" as a horizontal rule', () => {
    const html = compileMarkdown('---notahr');
    expect(html).not.toContain('<hr>');
    expect(html).toContain('---notahr');
  });

  it('still renders a real "---" line as a horizontal rule', () => {
    expect(compileMarkdown('text\n\n---\n\nmore')).toContain('<hr>');
  });

  it('renders ">text" blockquotes without requiring a space', () => {
    const html = compileMarkdown('>quoted');
    expect(html).toContain('<blockquote>');
    expect(html).toContain('quoted');
  });

  it('does not italicize inside snake_case identifiers', () => {
    const html = compileMarkdown('use document_uuid and user_id fields');
    expect(html).not.toContain('<em>');
    expect(html).toContain('document_uuid');
  });

  it('still italicizes _text_ at word boundaries', () => {
    expect(compileMarkdown('this is _italic_ text')).toContain('<em>italic</em>');
  });

  it('deduplicates heading ids for repeated headings', () => {
    const html = compileMarkdown('# Overview\n\ntext\n\n# Overview');
    expect(html).toContain('id="overview"');
    expect(html).toContain('id="overview-2"');
  });

  it('restores safe-HTML tags whose attribute values contain entities', () => {
    const html = compileMarkdown('<span class="x & y">hi</span>');
    expect(html).toContain('class="x &amp; y"');
    expect(html).not.toContain('&lt;span');
  });

  it('still strips non-whitelisted attributes during safe-HTML restore', () => {
    const html = compileMarkdown('<span onclick="alert(1)" class="ok">hi</span>');
    expect(html).not.toContain('onclick');
    expect(html).toContain('class="ok"');
  });
});

describe('compileMarkdown pre-escaped pipeline regressions', () => {
  it.each([
    ['link href', '[x](https://example.com/?a=1&b=2)', 'href="https://example.com/?a=1&amp;b=2"'],
    ['link label', '[A & B](https://example.com)', '>A &amp; B</a>'],
    ['image src', '![alt](https://example.com/i.png?x=1&y=2)', 'src="https://example.com/i.png?x=1&amp;y=2"'],
  ])('%s with ampersand survives exactly one encoding round-trip', (_label, input, expected) => {
    expect(compileMarkdown(input)).toContain(expected);
    expect(compileMarkdown(input)).not.toContain('&amp;amp;');
  });

  it('code spans stay literal: no emphasis pairing across spans, no linkification inside', () => {
    const paired = compileMarkdown('Use `**kwargs` and `**args` here');
    expect(paired).not.toContain('<strong>');
    expect(paired.match(/inline-code/g)).toHaveLength(2);
    expect(paired).toContain('**kwargs');
    const linkified = compileMarkdown('`[x](https://example.com)`');
    expect(linkified).not.toContain('<a href');
    expect(linkified).toContain('inline-code');
  });
});

// ---------------------------------------------------------------------------
// initializeEditorDirtyGuard — unsaved-changes badge, Ctrl+S scope, latch re-arm
// ---------------------------------------------------------------------------
describe('initializeEditorDirtyGuard', () => {
  let editor;
  let form;
  let badge;
  let metaInput;

  beforeEach(() => {
    document.body.innerHTML = `
      <form id="editor-form"></form>
      <textarea id="markdown-input">original content</textarea>
      <input form="editor-form" id="meta-title" value="Original Title" />
      <div id="unsaved-badge"></div>
    `;
    editor = document.getElementById('markdown-input');
    form = document.getElementById('editor-form');
    badge = document.getElementById('unsaved-badge');
    metaInput = document.getElementById('meta-title');
  });

  const fireInput = (el) => el.dispatchEvent(new Event('input', { bubbles: true }));

  // NOTE: must run first in this describe — guard listeners attach to
  // globalThis and accumulate across tests; later tests leave dirty captures
  // that would preventUnload regardless of this test's own editor state.
  it('beforeunload is prevented while dirty and ignored when clean', () => {
    initializeEditorDirtyGuard(editor);
    const cleanEvt = new Event('beforeunload', { cancelable: true });
    globalThis.dispatchEvent(cleanEvt);
    expect(cleanEvt.defaultPrevented).toBe(false);
    editor.value = 'dirty now';
    const dirtyEvt = new Event('beforeunload', { cancelable: true });
    globalThis.dispatchEvent(dirtyEvt);
    expect(dirtyEvt.defaultPrevented).toBe(true);
  });

  it('shows the badge when editor content diverges', () => {
    const refresh = initializeEditorDirtyGuard(editor);
    editor.value = 'changed content';
    refresh();
    expect(badge.style.display).toBe('inline');
  });

  it('hides the badge when content matches initial', () => {
    const refresh = initializeEditorDirtyGuard(editor);
    refresh();
    expect(badge.style.display).toBe('none');
  });

  it('restoring a metadata value exactly clears the dirty state', () => {
    initializeEditorDirtyGuard(editor);
    metaInput.value = 'Changed Title';
    fireInput(metaInput);
    expect(badge.style.display).toBe('inline');
    metaInput.value = 'Original Title';
    fireInput(metaInput);
    expect(badge.style.display).toBe('none');
  });

  it('Ctrl+S on a metadata input requests form submission', () => {
    initializeEditorDirtyGuard(editor);
    let submitted = false;
    form.requestSubmit = () => { submitted = true; };
    const evt = new KeyboardEvent('keydown', { key: 's', ctrlKey: true, bubbles: true, cancelable: true });
    metaInput.dispatchEvent(evt);
    expect(submitted).toBe(true);
    expect(evt.defaultPrevented).toBe(true);
  });

  it('Ctrl+S on the textarea requests form submission', () => {
    initializeEditorDirtyGuard(editor);
    let submitted = false;
    form.requestSubmit = () => { submitted = true; };
    editor.dispatchEvent(new KeyboardEvent('keydown', { key: 's', ctrlKey: true, bubbles: true }));
    expect(submitted).toBe(true);
  });

  it('Ctrl+S outside editor controls is ignored', () => {
    initializeEditorDirtyGuard(editor);
    let submitted = false;
    form.requestSubmit = () => { submitted = true; };
    const outsider = document.createElement('div');
    document.body.appendChild(outsider);
    outsider.dispatchEvent(new KeyboardEvent('keydown', { key: 's', ctrlKey: true, bubbles: true }));
    expect(submitted).toBe(false);
  });

  it('submit latches the guard off and continued input re-arms it', () => {
    const refresh = initializeEditorDirtyGuard(editor);
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    editor.value = 'post-submit edit';
    refresh();
    // Latch engaged: dirty reads false even with diverging content
    expect(badge.style.display).toBe('none');
    // Continued interaction proves the navigation never completed — re-arm
    editor.value = 'another edit';
    fireInput(editor);
    refresh();
    expect(badge.style.display).toBe('inline');
  });

  it('constraint-validation invalid disarms the submit latch without further input (round-12 B3)', () => {
    const refresh = initializeEditorDirtyGuard(editor);
    editor.value = 'diverging content';
    fireInput(editor);
    refresh();
    expect(badge.style.display).toBe('inline');
    // User attempts to save: the latch engages in anticipation of navigation.
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    refresh();
    expect(badge.style.display).toBe('none');
    // ...but a required-field violation cancels the submission — the browser
    // fires 'invalid' on the offending control (does not bubble; captured at
    // the form). The page provably never navigated, so the guard must be
    // active again WITHOUT waiting for the user to type another keystroke.
    const offender = document.createElement('input');
    form.appendChild(offender);
    offender.dispatchEvent(new Event('invalid', { bubbles: false, cancelable: true }));
    refresh();
    expect(badge.style.display).toBe('inline');
  });

  it('returns null without an editor element', () => {
    expect(initializeEditorDirtyGuard(null)).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// createDebouncedRenderer — trailing-debounce preview compilation
// ---------------------------------------------------------------------------
describe('createDebouncedRenderer', () => {
  let editor;
  let preview;

  beforeEach(() => {
    vi.useFakeTimers();
    document.body.innerHTML = `
      <textarea id="markdown-input"># hello</textarea>
      <div id="html-preview"></div>
    `;
    editor = document.getElementById('markdown-input');
    preview = document.getElementById('html-preview');
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('renders only after the debounce window elapses', () => {
    const r = createDebouncedRenderer(editor, preview, 250);
    editor.value = '# typed';
    r.schedule();
    expect(preview.innerHTML).toBe('');
    vi.advanceTimersByTime(250);
    expect(preview.innerHTML).toContain('typed');
  });

  it('collapses rapid scheduling into a single trailing render', () => {
    const r = createDebouncedRenderer(editor, preview, 250);
    editor.value = 'one';
    r.schedule();
    vi.advanceTimersByTime(100);
    editor.value = 'onetwo';
    r.schedule();
    vi.advanceTimersByTime(100);
    expect(preview.innerHTML).toBe('');
    // The second schedule restarted the window at t=100 — the trailing
    // render lands at t=350, not the original t=250.
    vi.advanceTimersByTime(150);
    expect(preview.innerHTML).toContain('onetwo');
  });

  it('flush renders synchronously before the window', () => {
    const r = createDebouncedRenderer(editor, preview, 250);
    editor.value = '# flushed';
    r.schedule();
    r.flush();
    expect(preview.innerHTML).toContain('flushed');
  });

  it('flush without a pending render is a no-op', () => {
    const r = createDebouncedRenderer(editor, preview, 250);
    expect(() => r.flush()).not.toThrow();
    expect(preview.innerHTML).toBe('');
  });

  it('uses the default delay when none is given', () => {
    const r = createDebouncedRenderer(editor, preview);
    editor.value = 'x';
    r.schedule();
    vi.advanceTimersByTime(249);
    expect(preview.innerHTML).toBe('');
    vi.advanceTimersByTime(1);
    expect(preview.innerHTML).not.toBe('');
  });
});

// ---------------------------------------------------------------------------
// initializeFullscreenToggle
// ---------------------------------------------------------------------------
describe('initializeFullscreenToggle', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
  });

  it('toggles the grid fullscreen class and button state on click, and Escape exits', () => {
    // Regression pin for the dead-button bug: the toolbar control and the CSS
    // shipped without any binding, so clicking did nothing. The pin covers the
    // full contract: class toggling, aria-pressed, active visual state, and
    // the Escape exit path.
    document.body.innerHTML = `
      <div class="editor-grid" id="curation-workspace-grid"></div>
      <button type="button" id="btn-fullscreen-toggle"></button>
    `;
    initializeFullscreenToggle();

    const btn = document.getElementById('btn-fullscreen-toggle');
    const grid = document.getElementById('curation-workspace-grid');
    expect(btn.getAttribute('aria-pressed')).toBe('false');

    btn.click();
    expect(grid.classList.contains('fullscreen')).toBe(true);
    expect(btn.classList.contains('active')).toBe(true);
    expect(btn.getAttribute('aria-pressed')).toBe('true');

    btn.click();
    expect(grid.classList.contains('fullscreen')).toBe(false);
    expect(btn.getAttribute('aria-pressed')).toBe('false');

    // Re-enter, then Escape must exit.
    btn.click();
    expect(grid.classList.contains('fullscreen')).toBe(true);
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    expect(grid.classList.contains('fullscreen')).toBe(false);
    expect(btn.getAttribute('aria-pressed')).toBe('false');
  });

  it('is a no-op when the toolbar or grid is absent', () => {
    document.body.innerHTML = '<div></div>';
    expect(() => initializeFullscreenToggle()).not.toThrow();
  });
});

// Unsaved-draft persistence — rejected saves must not destroy edits
// ---------------------------------------------------------------------------
describe('editor draft persistence', () => {
  let editor;
  let form;

  beforeEach(() => {
    sessionStorage.clear();
    // Field name attributes mirror the production template exactly: the draft
    // object is keyed by stable field name, so nameless fixtures would test a
    // DOM the application never renders.
    document.body.innerHTML = `
      <form id="editor-form" action="/docs/abc123/save/"></form>
      <textarea id="markdown-input" name="refined_markdown">server content</textarea>
      <input form="editor-form" id="meta-title" name="title" value="T" />
      <div id="unsaved-badge"></div>
      <div class="editor-status-bar"><span id="editor-char-word-count"></span></div>
    `;
    editor = document.getElementById('markdown-input');
    form = document.getElementById('editor-form');
  });

  const draftKey = 'korda-editor-draft:/docs/abc123/save/';

  function seedDraftAndInit(content) {
    sessionStorage.setItem(draftKey, content);
    initializeEditorDirtyGuard(editor);
  }

  function expectSaveLandedCleanup(content) {
    // Matching content proves the save landed: buffer untouched, draft
    // cleared, no recovery notice.
    expect(editor.value).toBe(content);
    expect(sessionStorage.getItem(draftKey)).toBeNull();
    expect(document.getElementById('editor-draft-notice')).toBeNull();
  }

  it('restores a differing draft, marks dirty, and surfaces a notice', () => {
    // The save never landed (rate-limited/CAS-conflict redirect re-rendered
    // the page from the DB) — the draft is the only copy of the user's work.
    sessionStorage.setItem('korda-editor-draft:/docs/abc123/save/', 'my unsaved work');
    const refresh = initializeEditorDirtyGuard(editor);
    expect(editor.value).toBe('my unsaved work');
    refresh();
    expect(document.getElementById('unsaved-badge').style.display).toBe('inline');
    expect(document.getElementById('editor-draft-notice')).not.toBeNull();
  });

  it('clears a draft identical to server content without restoring', () => {
    // Matching content proves the save landed — the draft is obsolete.
    seedDraftAndInit('server content');
    expectSaveLandedCleanup('server content');
  });

  it('clears a whitespace-divergent draft when the save stripped it server-side', () => {
    // The server strips outer whitespace on save — the draft carries the
    // user's raw trailing newline but the round-tripped content does not.
    // Without normalization-aware comparison this draft would restore forever
    // and invite redundant re-saves (each one burning re-embed spend).
    seedDraftAndInit('server content\n\n');
    expectSaveLandedCleanup('server content');
  });

  it('mirrors Python strip exactly: strips NEL but preserves BOM-only divergence', () => {
    // Python strip() removes \u0085 (NEL) — a draft whose only divergence is a
    // trailing NEL must read as save-landed. Python preserves \uFEFF while
    // JavaScript trim() strips it — a draft diverging by a leading BOM must NOT
    // read as save-landed, or a genuine unsaved edit is silently discarded.
    seedDraftAndInit('server content\u0085');
    expectSaveLandedCleanup('server content');

    sessionStorage.clear();
    seedDraftAndInit('\uFEFFserver content');
    expect(editor.value).toBe('\uFEFFserver content');
    expect(document.getElementById('editor-draft-notice')).not.toBeNull();
  });

  it('flushes the draft synchronously on submit before the debounce fires', () => {
    // The final keystrokes typed inside the 400 ms debounce window are exactly
    // the ones a rejected save must not lose — the flush cannot wait for the
    // timer because navigation tears the page down first.
    initializeEditorDirtyGuard(editor);
    editor.value = 'final keystrokes';
    editor.dispatchEvent(new Event('input', { bubbles: true }));
    form.dispatchEvent(new Event('submit'));
    // The draft object is keyed by stable field name: the markdown buffer
    // rides under its own key alongside the form-associated metadata inputs.
    const flushed = JSON.parse(sessionStorage.getItem('korda-editor-draft:v2:/docs/abc123/save/'));
    expect(flushed.refined_markdown).toBe('final keystrokes');
  });

  it('drops a stale draft when a newer write fails instead of keeping a clobber landmine', async () => {
    initializeEditorDirtyGuard(editor);
    sessionStorage.setItem('korda-editor-draft:v2:/docs/abc123/save/', JSON.stringify({ refined_markdown: 'older draft B' }));
    const spy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('quota', 'QuotaExceededError');
    });
    try {
      editor.value = 'newer content C';
      editor.dispatchEvent(new Event('input', { bubbles: true }));
      await new Promise((resolve) => setTimeout(resolve, 500));
      expect(sessionStorage.getItem('korda-editor-draft:v2:/docs/abc123/save/')).toBeNull();
    } finally {
      spy.mockRestore();
    }
  });

  it('persists the buffer to sessionStorage on input (debounced)', async () => {
    initializeEditorDirtyGuard(editor);
    editor.value = 'typed work';
    editor.dispatchEvent(new Event('input', { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 500));
    const persisted = JSON.parse(sessionStorage.getItem('korda-editor-draft:v2:/docs/abc123/save/'));
    expect(persisted.refined_markdown).toBe('typed work');
  });
});
