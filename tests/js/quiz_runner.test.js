/**
 * quiz_runner.js unit tests — coverage for the extraction slice.
 * Behavior-pinning for the pure and DOM-scoped helpers decomposed during
 * the complexity refactor; the IIFE wiring itself is exercised through
 * the exported surface.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';

import {
  parseBlueprintWeights,
  formatAnswerDisplay,
  isSafeSignedGcsUrl,
  draftKey,
  collectAnswers,
  saveDraft,
  sweepExpiredDrafts,
  restoreDraft,
  clearDraft,
  buildGenerationPayload,
  handleGenerationResponse,
  collectExamAnswers,
  buildEvidenceBox,
  buildResultCard,
  renderExamResults,
  getCsrfToken,
  buildFsrsRatingBar,
} from '../../static/js/quiz_runner.js';

// Shared stalled-connection fetch shape: the promise settles only when the
// caller's abort signal fires — the exact production stall both timeout tests
// exercise. Extracted so the tests assert copy classes rather than re-typing
// the harness (scanner duplication gate).
function makeStalledFetch() {
  return vi.fn().mockImplementation((url, init) => new Promise((resolve, reject) => {
    init.signal.addEventListener('abort', () => {
      const err = new Error('The operation was aborted');
      err.name = 'AbortError';
      reject(err);
    });
  }));
}

// Headers-arrive-body-stalls variant: the response resolves immediately but
// the body read settles only on abort — the mid-envelope stall shape the
// watchdog-rethrow pins exercise (scanner duplication gate: one harness,
// two lanes).
function makeHangingBodyFetch() {
  return vi.fn().mockImplementation((url, init) => Promise.resolve({
    ok: true,
    json: () => new Promise((_, reject) => {
      init.signal.addEventListener('abort', () => {
        const abortErr = new Error('The operation was aborted.');
        abortErr.name = 'AbortError';
        reject(abortErr);
      });
    }),
  }));
}

// Shared DOM harnesses: every exam-submit test mounts the same container,
// and every generation test the same form — one definition each so the
// tests assert behavior rather than re-typing markup (duplication gate).
function mountExamSubmitHarness() {
  document.body.innerHTML = `
      <div id="exam-container" data-submit-url="/submit/" data-rate-url="/rate/"></div>
      <span id="exam-timer"></span><span id="exam-timer-status"></span>
      <button id="btn-submit-exam">Submit</button>
      <span id="exam-submit-status"></span>`;
}

function mountGenerationHarness() {
  document.body.innerHTML = `
      <form id="quiz-generate-form" data-generate-url="/generate/">
        <input type="checkbox" name="gen_format" value="MCQ" checked>
        <input type="hidden" name="csrfmiddlewaretoken" value="tok">
        <button id="btn-generate-quiz" type="submit">Generate</button>
        <span id="gen-status"></span>
      </form>
      <div id="exam-container" data-submit-url="/submit/" data-rate-url="/rate/"></div>`;
}

describe('parseBlueprintWeights', () => {
  it('accepts empty input as no weights', () => {
    expect(parseBlueprintWeights('')).toEqual({ ok: true, weights: null });
    expect(parseBlueprintWeights(null)).toEqual({ ok: true, weights: null });
  });

  it('parses a valid weight object', () => {
    expect(parseBlueprintWeights('{"Security": 0.6}')).toEqual({ ok: true, weights: { Security: 0.6 } });
  });

  it('rejects arrays as non-object blueprints', () => {
    expect(parseBlueprintWeights('[1,2]').ok).toBe(false);
  });

  it('rejects malformed JSON', () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    expect(parseBlueprintWeights('{oops').ok).toBe(false);
  });

  it('rejects scalar JSON values', () => {
    expect(parseBlueprintWeights('42').ok).toBe(false);
    expect(parseBlueprintWeights('null').ok).toBe(false);
  });
});

describe('formatAnswerDisplay', () => {
  it('renders unanswered states consistently', () => {
    expect(formatAnswerDisplay(null)).toBe('(Unanswered)');
    expect(formatAnswerDisplay(undefined)).toBe('(Unanswered)');
    expect(formatAnswerDisplay('')).toBe('(Unanswered)');
    expect(formatAnswerDisplay([])).toBe('(Unanswered)');
  });

  it('joins multi-select arrays', () => {
    expect(formatAnswerDisplay(['a', 'b'])).toBe('a, b');
  });

  it('passes scalar answers through as strings', () => {
    expect(formatAnswerDisplay('yes')).toBe('yes');
    expect(formatAnswerDisplay(7)).toBe('7');
  });
});

describe('isSafeSignedGcsUrl', () => {
  it('accepts canonical GCS hosts over https', () => {
    expect(isSafeSignedGcsUrl('https://storage.googleapis.com/bucket/obj?sig=x')).toBe(true);
    expect(isSafeSignedGcsUrl('https://x.storage.googleapis.com/bucket/obj')).toBe(true);
  });

  it('rejects non-https schemes', () => {
    expect(isSafeSignedGcsUrl('http://storage.googleapis.com/b/o')).toBe(false); // NOSONAR S5332 -- intentional insecure-scheme input verifying rejection.
  });

  it('rejects lookalike hosts', () => {
    expect(isSafeSignedGcsUrl('https://storage.googleapis.com.evil.com/x')).toBe(false);
    expect(isSafeSignedGcsUrl('https://evilstorage.googleapis.com.evil/x')).toBe(false);
  });

  it('rejects malformed URLs without throwing', () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    expect(isSafeSignedGcsUrl('not a url')).toBe(false);
    expect(isSafeSignedGcsUrl('')).toBe(false);
  });
});

describe('draft persistence', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
    localStorage.clear();
    sessionStorage.clear();
  });

  const examFormHtml = `
    <form id="exam-form" data-session-id="sess-1">
      <div class="quiz-question-card" data-item-id="i1" data-format="MCQ">
        <input type="radio" name="q-i1" value="A" checked>
      </div>
    </form>`;

  it('draftKey is content-keyed so drafts survive re-minted session ids', () => {
    document.body.innerHTML = examFormHtml;
    const form = document.getElementById('exam-form');
    const key = draftKey(form);
    expect(key).toMatch(/^quiz_draft:1:[0-9a-f]+$/);
    // Stable across renders of the same exam content regardless of session nonce
    document.body.innerHTML = examFormHtml.replace('sess-1', 'sess-2');
    expect(draftKey(document.getElementById('exam-form'))).toBe(key);
  });

  it('saveDraft/restoreDraft round-trips answers as DOM state', () => {
    document.body.innerHTML = examFormHtml;
    const form = document.getElementById('exam-form');
    saveDraft(form);
    // Uncheck the radio, then restore — the draft must re-check it as a side effect
    form.querySelector('input[type="radio"]').checked = false;
    restoreDraft(form);
    expect(form.querySelector('input[type="radio"]').checked).toBe(true);
  });

  it('restoreDraft returns null when nothing is stored', () => {
    document.body.innerHTML = examFormHtml;
    expect(restoreDraft(document.getElementById('exam-form'))).toBeNull();
  });

  it('clearDraft removes the stored draft', () => {
    document.body.innerHTML = examFormHtml;
    const form = document.getElementById('exam-form');
    saveDraft(form);
    clearDraft(form);
    expect(restoreDraft(form)).toBeNull();
  });

  it('round-14 F1: drafts survive in localStorage, not the tab-scoped store', () => {
    document.body.innerHTML = examFormHtml;
    const form = document.getElementById('exam-form');
    saveDraft(form);
    // The whole point of the migration: closing the tab (sessionStorage
    // dying) must not take the answers with it.
    sessionStorage.clear();
    const key = draftKey(form);
    expect(localStorage.getItem(key)).not.toBeNull();
    expect(sessionStorage.getItem(key)).toBeNull();
  });

  it('stale drafts are discarded and evicted', () => {
    document.body.innerHTML = examFormHtml;
    const form = document.getElementById('exam-form');
    const key = draftKey(form);
    const ancient = Date.now() - (25 * 60 * 60 * 1000);
    localStorage.setItem(key, JSON.stringify({ answers: { i1: 'A' }, endTime: Date.now() + 60000, savedAt: ancient }));
    expect(restoreDraft(form)).toBeNull();
    expect(localStorage.getItem(key)).toBeNull();
  });

  it('pre-migration drafts without savedAt are discarded', () => {
    document.body.innerHTML = examFormHtml;
    const form = document.getElementById('exam-form');
    const key = draftKey(form);
    localStorage.setItem(key, JSON.stringify({ answers: { i1: 'A' }, endTime: Date.now() + 60000 }));
    expect(restoreDraft(form)).toBeNull();
  });

  it('fresh drafts restore and return the endTime', () => {
    document.body.innerHTML = examFormHtml;
    const form = document.getElementById('exam-form');
    saveDraft(form);
    const endTime = restoreDraft(form);
    // No active timer in the harness — saveDraft persisted a null endTime,
    // which restores as null. The answers round-trip is the load-bearing pin.
    expect(endTime === null || typeof endTime === 'number').toBe(true);
    expect(form.querySelector('input[type="radio"]').checked).toBe(true);
  });

  it('migrateLegacyDraft returns the validated snapshot even when persistence throws', () => {
    // CodeRabbit on #609: the draft is the user's work — a quota or storage
    // failure on the migration write must not sacrifice it.
    document.body.innerHTML = examFormHtml;
    const form = document.getElementById('exam-form');
    const key = draftKey(form);
    const legacy = { answers: { 'item-1': 'A' }, endTime: Date.now() + 60000, savedAt: Date.now() - 1000 };
    sessionStorage.setItem(key, JSON.stringify(legacy));
    const originalSet = Storage.prototype.setItem;
    Storage.prototype.setItem = function (k, v) {
      if (k === key && this === localStorage) throw new Error('quota');
      return originalSet.call(this, k, v);
    };
    try {
      // restoreDraft returns the draft's deadline when a draft was applied —
      // null is the no-draft sentinel, so a numeric return proves the
      // validated snapshot survived the persistence failure.
      const restored = restoreDraft(form);
      expect(restored).toBe(legacy.endTime);
    } finally {
      Storage.prototype.setItem = originalSet;
    }
  });

  it('restoreDraft returns a stored numeric endTime', () => {
    // CodeRabbit on #609: the round-trip harness persists a null endTime, so
    // a regression dropping numeric deadlines would pass it — seed directly.
    document.body.innerHTML = examFormHtml;
    const form = document.getElementById('exam-form');
    const key = draftKey(form);
    const endTime = Date.now() + 60000;
    localStorage.setItem(key, JSON.stringify({ answers: { i1: 'A' }, endTime, savedAt: Date.now() }));
    expect(restoreDraft(form)).toBe(endTime);
  });

  it('migrates a valid legacy sessionStorage draft', () => {
    // CodeRabbit on #609: exams in flight across the storage transition hold
    // their draft only in sessionStorage — migration preserves them once.
    document.body.innerHTML = examFormHtml;
    const form = document.getElementById('exam-form');
    const key = draftKey(form);
    const endTime = Date.now() + 60000;
    sessionStorage.setItem(key, JSON.stringify({ answers: { i1: 'A' }, endTime }));
    expect(restoreDraft(form)).toBe(endTime);
    expect(sessionStorage.getItem(key)).toBeNull();
    const migrated = JSON.parse(localStorage.getItem(key));
    expect(migrated.answers.i1).toBe('A');
    expect(typeof migrated.savedAt).toBe('number');
  });

  it('does not migrate an expired legacy draft', () => {
    document.body.innerHTML = examFormHtml;
    const form = document.getElementById('exam-form');
    const key = draftKey(form);
    sessionStorage.setItem(key, JSON.stringify({ answers: { i1: 'A' }, endTime: Date.now() - 1000 }));
    expect(restoreDraft(form)).toBeNull();
    expect(localStorage.getItem(key)).toBeNull();
  });

  it('sweep evicts expired and corrupt drafts but preserves fresh and unrelated keys', () => {
    const ancient = Date.now() - (25 * 60 * 60 * 1000);
    localStorage.setItem('quiz_draft:2:aa', JSON.stringify({ answers: {}, savedAt: ancient }));
    localStorage.setItem('quiz_draft:2:bb', JSON.stringify({ answers: {}, savedAt: Date.now() }));
    localStorage.setItem('quiz_draft:2:cc', 'not-json{');
    localStorage.setItem('unrelated_key', JSON.stringify({ savedAt: ancient }));
    sweepExpiredDrafts();
    expect(localStorage.getItem('quiz_draft:2:aa')).toBeNull();
    expect(localStorage.getItem('quiz_draft:2:cc')).toBeNull();
    expect(localStorage.getItem('quiz_draft:2:bb')).not.toBeNull();
    expect(localStorage.getItem('unrelated_key')).not.toBeNull();
  });

  it('saveDraft merges over a sibling tab draft instead of replacing undirtied answers', () => {
    // CodeRabbit on #609: concurrent tabs share the content-derived key.
    // Keys never edited in this page (nothing is dirty in the harness) must
    // survive a write rather than being replaced by this tab's blank reads.
    document.body.innerHTML = examFormHtml;
    const form = document.getElementById('exam-form');
    const key = draftKey(form);
    localStorage.setItem(key, JSON.stringify({
      answers: { i1: 'sibling-answer', i9: 'outside-composition' },
      endTime: Date.now() + 60000,
      savedAt: Date.now()
    }));
    saveDraft(form);
    const merged = JSON.parse(localStorage.getItem(key));
    expect(merged.answers.i1).toBe('sibling-answer');
    // Keys outside the composition are dead weight restoration never reads —
    // the key-constrained merge drops them rather than mass-copying storage.
    expect(merged.answers.i9).toBeUndefined();
  });

  it('collectAnswers reads checked radio values', () => {
    document.body.innerHTML = examFormHtml;
    const answers = collectAnswers(document.getElementById('exam-form'));
    expect(answers.i1).toBe('A');
  });
});

describe('buildGenerationPayload', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <input id="gen-count" value="12">
      <input id="gen-difficulty" value="Hard">
      <input id="gen-doc-slug" value="  my-doc  ">
      <input id="gen-focus" value="  focus here  ">`;
  });

  it('builds the payload with trimmed scalar fields', () => {
    const p = buildGenerationPayload({ Security: 1 }, ['MCQ']);
    expect(p.count).toBe(12);
    expect(p.difficulty).toBe('Hard');
    expect(p.doc_slug).toBe('my-doc');
    expect(p.focus_prompt).toBe('focus here');
    expect(p.formats).toEqual(['MCQ']);
    expect(p.blueprint_weights).toEqual({ Security: 1 });
  });

  it('falls back to MCQ when no formats are selected', () => {
    const p = buildGenerationPayload(null, []);
    expect(p.formats).toEqual(['MCQ']);
  });
});

describe('handleGenerationResponse', () => {
  beforeEach(() => {
    document.body.innerHTML = '<span id="gen-status"></span><details id="quiz-generator-details" open></details>';
  });

  it('surfaces server errors in the status element', () => {
    const statusEl = document.getElementById('gen-status');
    handleGenerationResponse({ ok: false }, { error: 'budget exceeded' }, statusEl);
    expect(statusEl.textContent).toBe('budget exceeded');
  });

  it('renders generated sessions and collapses the generator', () => {
    document.body.innerHTML += '<div id="quiz-generator-details" open></div>';
    const statusEl = document.getElementById('gen-status');
    // renderSessionQuestions is exercised implicitly; session with no container must not throw
    handleGenerationResponse({ ok: true }, { session: { questions: [{ a: 1 }] } }, statusEl);
    expect(statusEl.textContent).toContain('Generated 1 items');
  });

  it('reloads when the session payload is empty', () => {
    const statusEl = document.getElementById('gen-status');
    // jsdom location.reload is not implemented; the branch must simply not throw
    expect(() => handleGenerationResponse({ ok: true }, { session: { questions: [] } }, statusEl)).not.toThrow();
  });
});

describe('collectExamAnswers', () => {
  it('collects radio, checkbox, and text answers per card format', () => {
    document.body.innerHTML = `
      <div class="quiz-question-card" data-item-id="a" data-format="MCQ">
        <input type="radio" checked value="opt1">
      </div>
      <div class="quiz-question-card" data-item-id="b" data-format="Multi-Select">
        <input type="checkbox" checked value="x"><input type="checkbox" checked value="y"><input type="checkbox" value="z">
      </div>
      <div class="quiz-question-card" data-item-id="c" data-format="Short-Answer">
        <input type="text" value="free text">
      </div>`;
    const cards = Array.from(document.querySelectorAll('.quiz-question-card'));
    const { itemIds, answers } = collectExamAnswers(cards);
    expect(itemIds).toEqual(['a', 'b', 'c']);
    expect(answers.a).toBe('opt1');
    expect(answers.b).toEqual(['x', 'y']);
    expect(answers.c).toBe('free text');
  });

  it('defaults to empty string when no input is selected', () => {
    document.body.innerHTML = '<div class="quiz-question-card" data-item-id="a" data-format="MCQ"></div>';
    const { answers } = collectExamAnswers(Array.from(document.querySelectorAll('.quiz-question-card')));
    expect(answers.a).toBe('');
  });
});

describe('buildEvidenceBox', () => {
  it('renders plain evidence quotes', () => {
    const box = buildEvidenceBox({ coord: 'p1', quote: 'hello' });
    expect(box.tagName).toBe('BLOCKQUOTE');
    expect(box.textContent).toContain('hello');
  });

  it('renders live_gcs evidence with a safe signed link', () => {
    const box = buildEvidenceBox({
      coord: 'p1', quote: 'q', card_type: 'live_gcs',
      signed_url: 'https://storage.googleapis.com/b/o?sig=1',
    });
    const link = box.querySelector('a');
    expect(link).not.toBeNull();
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
    expect(link.target).toBe('_blank');
  });

  it('refuses unsafe signed URLs and shows the unavailable note', () => {
    const box = buildEvidenceBox({
      coord: 'p1', quote: 'q', card_type: 'live_gcs',
      signed_url: 'https://evil.example.com/x',
    });
    expect(box.querySelector('a')).toBeNull();
    expect(box.textContent).toContain('unavailable');
  });

  it('renders tombstone evidence with the hash badge', () => {
    const box = buildEvidenceBox({ coord: 'p1', quote: 'q', card_type: 'tombstone', sha256: 'abc' });
    expect(box.textContent).toContain('Tombstone');
    expect(box.textContent).toContain('abc');
  });

  it('marks superseded anchors', () => {
    const box = buildEvidenceBox({ coord: 'p1', quote: 'q', anchor_status: 'superseded' });
    expect(box.textContent).toContain('Superseded anchor');
  });
});

describe('results rendering', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <div id="exam-results-section" style="display:none"></div>
      <h2 id="exam-score-heading" tabindex="-1"></h2>
      <div id="exam-results-list"></div>`;
    globalThis.HTMLElement.prototype.scrollIntoView = vi.fn();
    globalThis.HTMLElement.prototype.focus = vi.fn();
  });

  it('renderExamResults populates score and result cards', () => {
    renderExamResults({
      score: 2, total: 3,
      results: [{
        is_correct: true, stem: 'Q1', submitted: 'a', correct_answer: 'a',
        distractor_rationales: { b: 'wrong because' },
        evidence: [{ coord: 'p1', quote: 'ev' }],
        item_id: 'i1',
      }],
    }, 'sess', '/rate/');
    expect(document.getElementById('exam-score-heading').textContent).toBe('Score: 2 / 3');
    expect(document.getElementById('exam-results-list').children.length).toBe(1);
    expect(document.getElementById('exam-results-section').style.display).toBe('block');
  });

  it('buildResultCard suppresses the rating bar when the attempt was not persisted', () => {
    // attempt_recorded:false means the item vanished mid-flight — the rate
    // endpoint keys on the missing attempt row, so rendering the bar would
    // funnel the user into a guaranteed 404.
    const card = buildResultCard(
      { item_id: 'i1', stem: 'Q', is_correct: true, attempt_recorded: false },
      's1',
      '/rate/'
    );
    expect(card.textContent).toContain('not saved');
    expect(card.querySelector('.qr-fsrs-bar')).toBeNull();
  });

  it('buildResultCard renders the rating bar for persisted attempts', () => {
    const card = buildResultCard(
      { item_id: 'i1', stem: 'Q', is_correct: true, attempt_recorded: true },
      's1',
      '/rate/'
    );
    expect(card.textContent).not.toContain('not saved');
    expect(card.querySelector('.qr-fsrs-bar')).not.toBeNull();
  });

  it('buildResultCard explains when the grade belongs to the first submission', () => {
    // The attempt store does not retain the submitted answer — without the
    // note the card shows the resubmission's answer beside the original's
    // grade, reading as a contradiction whenever the user corrected themselves.
    const card = buildResultCard(
      { item_id: 'i1', stem: 'Q', is_correct: false, submitted: 'A', correct_answer: 'A', attempt_recorded: true, attempt_deduped: true },
      's1',
      '/rate/'
    );
    expect(card.textContent).toContain('first submission');
  });

  it('renderExamResults is a no-op when the section is missing', () => {
    document.body.innerHTML = '';
    expect(() => renderExamResults({ results: [] }, 's', '/r/')).not.toThrow();
  });

  it('buildResultCard marks correct and missed answers', () => {
    const pass = buildResultCard({ is_correct: true, stem: 'S', submitted: 'a', correct_answer: 'a', item_id: 'i' }, 's', '/r/');
    expect(pass.textContent).toContain('PASS:');
    const miss = buildResultCard({ is_correct: false, stem: 'S', submitted: 'b', correct_answer: 'a', item_id: 'i' }, 's', '/r/');
    expect(miss.textContent).toContain('MISS:');
    expect(miss.textContent).toContain('Your answer: b');
  });
});

describe('getCsrfToken', () => {
  it('reads the token from the form scope', () => {
    document.body.innerHTML = '<form id="f"><input type="hidden" name="csrfmiddlewaretoken" value="tok"></form>';
    expect(getCsrfToken(document.getElementById('f'))).toBe('tok');
  });

  it('returns empty string when no token exists', () => {
    document.body.innerHTML = '<form id="f"></form>';
    expect(getCsrfToken(document.getElementById('f'))).toBe('');
  });
});

describe('buildFsrsRatingBar', () => {
  it('builds four rating buttons with an aria-live status', () => {
    const bar = buildFsrsRatingBar('sess', 'item-1', '/rate/');
    expect(bar.getAttribute('role')).toBe('group');
    const buttons = bar.querySelectorAll('button');
    expect(buttons.length).toBe(4);
    expect(buttons[0].textContent).toBe('1 Again');
    expect(buttons[3].textContent).toBe('4 Easy');
    expect(buttons[0].getAttribute('aria-pressed')).toBe('false');
  });
});

describe('renderSessionQuestions (module-scoped container)', () => {
  it('renders question cards into the exam container', async () => {
    vi.resetModules();
    document.body.innerHTML = `
      <div id="exam-container" data-submit-url="/submit/" data-rate-url="/rate/"></div>
      <input type="hidden" name="csrfmiddlewaretoken" value="csrf">`;
    const mod = await import('../../static/js/quiz_runner.js');
    mod.renderSessionQuestions({
      session_id: 'sess-9',
      questions: [{
        item_id: 'q1', index: 1, topic: 'Security', difficulty: 'Hard',
        item_format: 'MCQ', stem: 'Pick one', choices: ['alpha', 'beta'],
      }],
    });
    const form = document.getElementById('mock-exam-form');
    expect(form).not.toBeNull();
    expect(form.dataset.sessionId).toBe('sess-9');
    expect(form.dataset.submitUrl).toBe('/submit/');
    const card = form.querySelector('.quiz-question-card');
    expect(card).not.toBeNull();
    expect(card.dataset.itemId).toBe('q1');
    expect(card.textContent).toContain('Pick one');
    expect(card.textContent).toContain('alpha');
  });

  it('renders multi-select and short-answer formats', async () => {
    vi.resetModules();
    document.body.innerHTML = '<div id="exam-container" data-submit-url="/s/"></div>';
    const mod = await import('../../static/js/quiz_runner.js');
    mod.renderSessionQuestions({
      session_id: 's',
      questions: [
        { item_id: 'ms', index: 1, item_format: 'Multi-Select', stem: 'multi', choices: ['x', 'y'] },
        { item_id: 'sa', index: 2, item_format: 'Short-Answer', stem: 'free', choices: [] },
      ],
    });
    const ms = document.querySelector('[data-item-id="ms"]');
    expect(ms.querySelectorAll('input[type="checkbox"]').length).toBe(2);
    const sa = document.querySelector('[data-item-id="sa"]');
    expect(sa.querySelector('input[type="text"], textarea')).not.toBeNull();
  });

  it('no-ops on empty question lists', async () => {
    vi.resetModules();
    document.body.innerHTML = '<div id="exam-container" data-submit-url="/s/"></div>';
    const mod = await import('../../static/js/quiz_runner.js');
    expect(() => mod.renderSessionQuestions({ questions: [] })).not.toThrow();
    expect(document.getElementById('mock-exam-form')).toBeNull();
  });
});

describe('exam timer', () => {
  it('startTimer arms the countdown and stopTimer clears it', async () => {
    vi.resetModules();
    vi.useFakeTimers();
    document.body.innerHTML = `
      <div id="exam-container" data-submit-url="/s/"></div>
      <span id="exam-timer"></span><span id="exam-timer-status"></span>`;
    const mod = await import('../../static/js/quiz_runner.js');
    const onExpire = vi.fn();
    mod.startTimer(60, onExpire);
    mod.stopTimer();
    // Regression: initial hiding is the .hidden class (post inline-style migration);
    // startTimer must remove it — clearing inline display cannot expose the timer.
    document.body.innerHTML = `
      <div id="exam-container" data-submit-url="/s/"></div>
      <span id="exam-timer" class="badge hidden"></span><span id="exam-timer-status"></span>`;
    vi.resetModules();
    const mod2 = await import('../../static/js/quiz_runner.js');
    mod2.startTimer(60, onExpire);
    expect(document.getElementById('exam-timer').classList.contains('hidden')).toBe(false);
    mod2.stopTimer();
    vi.advanceTimersByTime(120000);
    expect(onExpire).not.toHaveBeenCalled();
    vi.useRealTimers();
  });
});

describe('full exam submit flow', () => {
  it('submits answers and renders graded results', async () => {
    vi.resetModules();
    document.body.innerHTML = `
      <div id="exam-container" data-submit-url="/submit/" data-rate-url="/rate/"></div>
      <span id="exam-timer"></span><span id="exam-timer-status"></span>
      <div id="exam-results-section" style="display:none"></div>
      <h2 id="exam-score-heading" tabindex="-1"></h2>
      <div id="exam-results-list"></div>
      <button id="btn-submit-exam">Submit</button>
      <span id="exam-submit-status"></span>`;
    globalThis.HTMLElement.prototype.scrollIntoView = vi.fn();
    globalThis.HTMLElement.prototype.focus = vi.fn();
    const fetchSpy = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        score: 1, total: 1,
        results: [{ is_correct: true, stem: 'Q', submitted: 'alpha', correct_answer: 'alpha', item_id: 'q1', evidence: [] }],
      }),
    });
    vi.stubGlobal('fetch', fetchSpy);
    const mod = await import('../../static/js/quiz_runner.js');
    mod.renderSessionQuestions({
      session_id: 'sess-x',
      questions: [{ item_id: 'q1', index: 1, item_format: 'MCQ', stem: 'Q', choices: ['alpha', 'beta'] }],
    });
    const form = document.getElementById('mock-exam-form');
    form.querySelector('input[type="radio"]').checked = true;
    form.dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(fetchSpy).toHaveBeenCalled());
    await vi.waitFor(() => expect(document.getElementById('exam-score-heading').textContent).toContain('Score: 1 / 1'));
    const [url, init] = fetchSpy.mock.calls[0];
    expect(url).toBe('/submit/');
    const payload = JSON.parse(init.body);
    expect(payload.session_id).toBe('sess-x');
    expect(payload.item_ids).toEqual(['q1']);
    expect(payload.answers.q1).toBe('alpha');
    vi.unstubAllGlobals();
  });

  it('stall-bounds the submission and releases the retry path on timeout', async () => {
    vi.resetModules();
    vi.useFakeTimers();
    mountExamSubmitHarness();
    // A connection that never emits bytes: the promise only settles when the
    // caller's abort signal fires — the exact production stall shape.
    const stalledFetch = makeStalledFetch();
    vi.stubGlobal('fetch', stalledFetch);
    const mod = await import('../../static/js/quiz_runner.js');
    mod.renderSessionQuestions({
      session_id: 'sess-stall',
      questions: [{ item_id: 'q1', index: 1, item_format: 'MCQ', stem: 'Q', choices: ['alpha'] }],
    });
    document.getElementById('mock-exam-form').dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(stalledFetch).toHaveBeenCalled());
    const [, init] = stalledFetch.mock.calls[0];
    expect(init.signal).toBeInstanceOf(AbortSignal);
    // Before the bound: no timeout messaging, submission still in flight.
    await vi.advanceTimersByTimeAsync(44000);
    expect(document.getElementById('exam-submit-status').textContent).not.toContain('timed out');
    // Crossing the bound: abort fires, the timeout copy surfaces, and the
    // retry path releases (button no longer latched busy).
    await vi.advanceTimersByTimeAsync(2000);
    await vi.waitFor(() => expect(document.getElementById('exam-submit-status').textContent).toContain('timed out'));
    await vi.waitFor(() => expect(document.getElementById('btn-submit-exam').disabled).toBe(false));
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('classifies a watchdog abort during the submit body read as a timeout, never a false grading', async () => {
    // Round-1 sibling fix: headers arrive fine but the body stalls, so the
    // watchdog fires mid-read. Swallowing that abort would render a false
    // 'Exam graded.' with Score 0/0, latch isCompleted against retry, and
    // clear the answer draft — silent data loss on a stalled connection.
    vi.resetModules();
    vi.useFakeTimers();
    mountExamSubmitHarness();
    const hangingBody = makeHangingBodyFetch();
    vi.stubGlobal('fetch', hangingBody);
    const mod = await import('../../static/js/quiz_runner.js');
    mod.renderSessionQuestions({
      session_id: 'sess-bodystall',
      questions: [{ item_id: 'q1', index: 1, item_format: 'MCQ', stem: 'Q', choices: ['alpha'] }],
    });
    document.getElementById('mock-exam-form').dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(hangingBody).toHaveBeenCalled());
    await vi.advanceTimersByTimeAsync(46000);
    await vi.waitFor(() => expect(document.getElementById('exam-submit-status').textContent).toContain('timed out'));
    expect(document.getElementById('exam-submit-status').textContent).not.toContain('Exam graded');
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('classifies a watchdog abort during the generation body read as a timeout', async () => {
    // Same shape one lane up: the generation response headers arrive but the
    // body never completes. The timeout copy — not a page reload or a
    // malformed-envelope misread — must govern the retry decision.
    vi.resetModules();
    vi.useFakeTimers();
    mountGenerationHarness();
    const hangingBody = makeHangingBodyFetch();
    vi.stubGlobal('fetch', hangingBody);
    await import('../../static/js/quiz_runner.js');
    document.getElementById('quiz-generate-form').dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(hangingBody).toHaveBeenCalled());
    await vi.advanceTimersByTimeAsync(61000);
    await vi.waitFor(() => expect(document.getElementById('gen-status').textContent).toContain('timed out'));
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('labels generation watchdog timeouts as timeouts, not network errors', async () => {
    // Round-10: a stalled provider call must not masquerade as a connectivity
    // failure — the copy classes drive the user's retry decision.
    vi.resetModules();
    vi.useFakeTimers();
    mountGenerationHarness();
    const stalledFetch = makeStalledFetch();
    vi.stubGlobal('fetch', stalledFetch);
    await import('../../static/js/quiz_runner.js');
    document.getElementById('quiz-generate-form').dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(stalledFetch).toHaveBeenCalled());
    await vi.advanceTimersByTimeAsync(61000);
    await vi.waitFor(() => expect(document.getElementById('gen-status').textContent).toContain('timed out'));
    expect(document.getElementById('gen-status').textContent).not.toContain('Network error');
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('surfaces server-side grading failures in the submit status', async () => {
    vi.resetModules();
    mountExamSubmitHarness();
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, json: async () => ({ error: 'conflict' }) }));
    const mod = await import('../../static/js/quiz_runner.js');
    mod.renderSessionQuestions({
      session_id: 'sess-y',
      questions: [{ item_id: 'q1', index: 1, item_format: 'MCQ', stem: 'Q', choices: ['alpha'] }],
    });
    document.getElementById('mock-exam-form').dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(document.getElementById('exam-submit-status').textContent).toBe('conflict'));
    vi.unstubAllGlobals();
  });
});

describe('round-11 accessibility pins', () => {
  const oneMcqSession = {
    session_id: 'sess-a11y',
    questions: [{ item_id: 'q1', index: 1, item_format: 'MCQ', stem: 'Q', choices: ['alpha', 'beta'] }],
  };

  async function mountRenderedSession() {
    vi.resetModules();
    document.body.innerHTML = `
      <div id="exam-container" data-submit-url="/submit/" data-rate-url="/rate/"></div>
      <div id="exam-results-section" style="display:none"></div>
      <h2 id="exam-score-heading" tabindex="-1"></h2>
      <div id="exam-results-list"></div>`;
    globalThis.HTMLElement.prototype.scrollIntoView = vi.fn();
    const mod = await import('../../static/js/quiz_runner.js');
    mod.renderSessionQuestions(oneMcqSession);
    return document.getElementById('mock-exam-form');
  }

  it('U3: Enter on answer inputs is suppressed from implicit submission', async () => {
    const form = await mountRenderedSession();
    const radio = form.querySelector('input[type="radio"]');
    const evt = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true });
    radio.dispatchEvent(evt);
    expect(evt.defaultPrevented).toBe(true);
    // The submit control itself must stay keyboard-operable — suppression is
    // scoped to non-submit inputs only.
    const submitBtn = form.querySelector('button[type="submit"]');
    const submitEvt = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true });
    submitBtn.dispatchEvent(submitEvt);
    expect(submitEvt.defaultPrevented).toBe(false);
  });

  it('U12: generation moves focus to the first question card', async () => {
    // Earlier tests in this file replace HTMLElement.prototype.focus with
    // mocks, so activeElement semantics are unreliable here — pin the focus
    // invocation target directly instead.
    const focused = [];
    globalThis.HTMLElement.prototype.focus = function () { focused.push(this); };
    const form = await mountRenderedSession();
    const firstCard = form.querySelector('.quiz-question-card');
    expect(firstCard.getAttribute('tabindex')).toBe('-1');
    expect(focused).toContain(firstCard);
    // Sighted users must be scrolled to the exam as well.
    expect(globalThis.HTMLElement.prototype.scrollIntoView).toHaveBeenCalled();
  });

  it('U11: graded exams disable answer inputs but never the FSRS rating buttons', async () => {
    const form = await mountRenderedSession();
    const fetchSpy = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        score: 1, total: 1,
        results: [{ is_correct: true, stem: 'Q', submitted: 'alpha', correct_answer: 'alpha', item_id: 'q1', evidence: [] }],
      }),
    });
    vi.stubGlobal('fetch', fetchSpy);
    form.querySelector('input[type="radio"]').checked = true;
    form.dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(document.getElementById('exam-score-heading').textContent).toContain('Score: 1 / 1'));
    form.querySelectorAll('input[name^="q_"]').forEach((el) => expect(el.disabled).toBe(true));
    // The rating bar renders outside the exam form and is button-built:
    // post-grading FSRS feedback must remain operable.
    const ratingButtons = document.querySelectorAll('#exam-results-list button');
    expect(ratingButtons.length).toBeGreaterThan(0);
    ratingButtons.forEach((btn) => expect(btn.disabled).toBe(false));
    vi.unstubAllGlobals();
  });

  it('never grades a 2xx HTML auth-redirect as success — answers and retry survive', async () => {
    // Round-16 QUIZUX-F1: an expired session answers the submit POST with the
    // login page (200 HTML) because fetch follows the redirect — resp.ok with
    // a non-JSON body. The parse fallback degrades that to {} and the pre-fix
    // code latched completion, disabled inputs, destroyed the answer draft,
    // and announced 'Exam graded.' over Score 0/0: silent answer loss wearing
    // a success face.
    const form = await mountRenderedSession();
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      redirected: true,
      url: 'https://example.test/login/',
      json: async () => { throw new SyntaxError("Unexpected token '<'"); },
    }));
    const radio = form.querySelector('input[type="radio"]');
    radio.checked = true;
    radio.dispatchEvent(new Event('change', { bubbles: true }));
    const draftKeys = () => {
      const keys = [];
      for (let i = 0; i < localStorage.length; i += 1) keys.push(localStorage.key(i));
      return keys.filter((k) => k && k.startsWith('quiz_draft'));
    };
    await vi.waitFor(() => expect(draftKeys().length).toBeGreaterThan(0));
    form.dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(document.getElementById('exam-submit-status').textContent).toContain('not confirmed'));
    expect(document.getElementById('exam-submit-status').textContent).not.toContain('Exam graded');
    expect(document.getElementById('exam-submit-status').textContent).toContain('session expired');
    // Inputs stay editable and the draft survives — the retry path is intact.
    form.querySelectorAll('input[name^="q_"]').forEach((el) => expect(el.disabled).toBe(false));
    expect(document.getElementById('exam-score-heading').textContent).not.toContain('Score');
    expect(draftKeys().length).toBeGreaterThan(0);
    vi.unstubAllGlobals();
  });

  it('treats a 2xx without a results array as unconfirmed even when the body parses', async () => {
    // Same class with a JSON-shaped foreign body (mangled proxy envelope):
    // only the results array proves grading actually happened.
    const form = await mountRenderedSession();
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ status: 'ok' }),
    }));
    form.querySelector('input[type="radio"]').checked = true;
    form.dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(document.getElementById('exam-submit-status').textContent).toContain('not confirmed'));
    expect(document.getElementById('exam-submit-status').textContent).not.toContain('Exam graded');
    vi.unstubAllGlobals();
  });

  it('does not announce Scheduled when the rating POST answers with a 2xx auth redirect', async () => {
    // F1 rating sibling: the bar never parsed the success body, so an expired
    // session displayed 'Scheduled (3 Good)' over silent FSRS loss.
    const form = await mountRenderedSession();
    const fetchSpy = vi.fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          score: 1, total: 1,
          results: [{ is_correct: true, stem: 'Q', submitted: 'alpha', correct_answer: 'alpha', item_id: 'q1', evidence: [] }],
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        redirected: true,
        url: 'https://example.test/login/',
        json: async () => { throw new SyntaxError("Unexpected token '<'"); },
      });
    vi.stubGlobal('fetch', fetchSpy);
    form.querySelector('input[type="radio"]').checked = true;
    form.dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(document.getElementById('exam-score-heading').textContent).toContain('Score: 1 / 1'));
    const ratingButton = document.querySelector('#exam-results-list button');
    ratingButton.click();
    await vi.waitFor(() => {
      const ratingStatus = document.querySelector('#exam-results-list [aria-live]');
      expect(ratingStatus.textContent).toContain('not confirmed');
    });
    const ratingStatus = document.querySelector('#exam-results-list [aria-live]');
    expect(ratingStatus.textContent).not.toContain('Scheduled');
    vi.unstubAllGlobals();
  });

  it('replaces the generation blind-reload with session-expiry copy when the 2xx lacks a session', async () => {
    // F1 generation sibling: every legitimate success carries a session — a
    // 200 without one is the auth redirect. The blind reload hid that behind
    // a silent page refresh.
    vi.resetModules();
    mountGenerationHarness();
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      redirected: true,
      url: 'https://example.test/login/',
      json: async () => { throw new SyntaxError("Unexpected token '<'"); },
    }));
    await import('../../static/js/quiz_runner.js');
    document.getElementById('quiz-generate-form').dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(document.getElementById('gen-status').textContent).toContain('not confirmed'));
    expect(document.getElementById('gen-status').textContent).toContain('session expired');
    vi.unstubAllGlobals();
  });

  it('drops a stale in-flight submit completion instead of killing the replacement exam timer', async () => {
    // Round-16 QUIZUX-F2: regenerating mid-submit replaces the form — the
    // stale closure's shared-state mutations (stopTimer, activeEndTime=null,
    // results splice) killed the live exam's countdown and rendered a
    // discarded exam's results beneath live questions.
    vi.resetModules();
    vi.useFakeTimers();
    document.body.innerHTML = `
      <div id="exam-container" data-submit-url="/submit/" data-rate-url="/rate/"></div>
      <span id="exam-timer"></span><span id="exam-timer-status"></span>
      <div id="exam-results-section" style="display:none"></div>
      <h2 id="exam-score-heading" tabindex="-1"></h2>
      <div id="exam-results-list"></div>`;
    globalThis.HTMLElement.prototype.scrollIntoView = vi.fn();
    let resolveFirst;
    const firstResponse = new Promise((resolve) => { resolveFirst = resolve; });
    const fetchSpy = vi.fn()
      .mockImplementationOnce(() => firstResponse)
      .mockResolvedValue({ ok: true, json: async () => ({}) });
    vi.stubGlobal('fetch', fetchSpy);
    const mod = await import('../../static/js/quiz_runner.js');
    mod.renderSessionQuestions({
      session_id: 'sess-stale',
      duration_seconds: 600,
      questions: [{ item_id: 'q1', index: 1, item_format: 'MCQ', stem: 'Q', choices: ['alpha'] }],
    });
    const firstForm = document.getElementById('mock-exam-form');
    firstForm.dispatchEvent(new Event('submit', { cancelable: true }));
    await vi.waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1));
    // Regenerate mid-flight: exam B binds with its own live countdown.
    mod.renderSessionQuestions({
      session_id: 'sess-live',
      duration_seconds: 600,
      questions: [{ item_id: 'q2', index: 1, item_format: 'MCQ', stem: 'Q2', choices: ['beta'] }],
    });
    const timerBefore = document.getElementById('exam-timer').textContent;
    // Resolve exam A's submit with a valid grading envelope — the stale path.
    resolveFirst({
      ok: true,
      json: async () => ({
        score: 1, total: 1,
        results: [{ is_correct: true, stem: 'Q', submitted: 'alpha', correct_answer: 'alpha', item_id: 'q1', evidence: [] }],
      }),
    });
    await vi.advanceTimersByTimeAsync(3000);
    // Exam B's timer must still be ticking (countdown decrements), and exam
    // A's results must not have spliced beneath exam B's live questions.
    const timerAfter = document.getElementById('exam-timer').textContent;
    expect(timerBefore).not.toEqual('');
    expect(timerAfter).not.toEqual(timerBefore);
    expect(document.getElementById('exam-score-heading').textContent).not.toContain('Score: 1 / 1');
    expect(document.getElementById('exam-results-section').style.display).not.toBe('block');
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });
});
