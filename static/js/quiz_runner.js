(function () {
    const timerEl = document.getElementById('exam-timer');
    const timerStatusEl = document.getElementById('exam-timer-status');
    const examContainer = document.getElementById('exam-container');
    let timerInterval = null;


    function buildEvidenceBox(ev) {
        const evBox = document.createElement('blockquote');
        evBox.style.margin = '0.5rem 0';
        evBox.style.paddingLeft = '0.75rem';
        evBox.style.borderLeft = '3px solid var(--border-subtle)';
        evBox.textContent = '[' + (ev.coord || '') + '] ' + (ev.quote || '');
        if (ev.card_type === 'live_gcs' && ev.signed_url && isSafeSignedGcsUrl(ev.signed_url)) {
            const link = document.createElement('a');
            link.setAttribute('href', ev.signed_url);
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
            link.textContent = ' (Open Live Asset';
            const sr = document.createElement('span');
            sr.className = 'visually-hidden';
            sr.textContent = ' (opens in new tab)';
            link.appendChild(sr);
            link.appendChild(document.createTextNode(')'));
            evBox.appendChild(link);
        } else if (ev.card_type === 'live_gcs') {
            const unavail = document.createElement('span');
            unavail.className = 'text-muted';
            unavail.textContent = ' [Live asset link unavailable]';
            evBox.appendChild(unavail);
        } else if (ev.card_type === 'tombstone') {
            const tomb = document.createElement('span');
            tomb.className = 'badge badge-secondary';
            tomb.style.marginLeft = '0.5rem';
            tomb.textContent = 'Tombstone · sha256: ' + (ev.sha256 || 'archived');
            evBox.appendChild(tomb);
        }
        if (ev.anchor_status && ev.anchor_status !== 'active') {
            const stale = document.createElement('span');
            stale.className = 'badge badge-secondary';
            stale.style.marginLeft = '0.5rem';
            stale.textContent = 'Superseded anchor';
            evBox.appendChild(stale);
        }
        return evBox;
    }

    function buildResultCard(r, sessionId, rateUrl) {
        const card = document.createElement('div');
        card.style.padding = '1rem';
        card.style.border = '1px solid var(--border-subtle)';
        card.style.borderRadius = '8px';

        const title = document.createElement('strong');
        title.textContent = (r.is_correct ? 'PASS: ' : 'MISS: ') + (r.stem || '');
        card.appendChild(title);

        const ans = document.createElement('p');
        ans.textContent = 'Your answer: ' + formatAnswerDisplay(r.submitted) + ' | Expected: ' + formatAnswerDisplay(r.correct_answer);
        card.appendChild(ans);

        if (r.attempt_deduped) {
            // The store kept the FIRST submission: attempts do not retain the
            // submitted answer, so this card's answer line shows the resubmission
            // while the PASS/MISS grade is the original's. Without the note the
            // two read as a contradiction whenever the user corrected themselves.
            const dup = document.createElement('p');
            dup.className = 'text-muted';
            dup.textContent = 'Already graded on your first submission — resubmissions are not re-recorded.';
            card.appendChild(dup);
        }

        Object.entries(r.distractor_rationales || {}).forEach(([opt, reason]) => {
            const rp = document.createElement('p');
            rp.className = 'text-muted';
            rp.textContent = opt + ': ' + reason;
            card.appendChild(rp);
        });

        (r.evidence || []).forEach((ev) => {
            card.appendChild(buildEvidenceBox(ev));
        });

        if (r.attempt_recorded === false) {
            // The server grades opportunistically but could not persist the
            // attempt (the item was deleted mid-flight). Rendering the rating
            // bar here would send the user into a guaranteed 404 — the rate
            // endpoint keys on the attempt row that does not exist.
            const note = document.createElement('p');
            note.className = 'text-muted';
            note.textContent = 'This item was removed during grading; its outcome was not saved.';
            card.appendChild(note);
        } else {
            card.appendChild(buildFsrsRatingBar(sessionId, r.item_id, rateUrl));
        }
        return card;
    }

    function renderExamResults(data, sessionId, rateUrl) {
        const section = document.getElementById('exam-results-section');
        const heading = document.getElementById('exam-score-heading');
        const list = document.getElementById('exam-results-list');
        if (!section || !heading || !list) return;

        heading.textContent = 'Score: ' + (data.score ?? 0) + ' / ' + (data.total ?? 0);
        list.replaceChildren();
        (data.results || []).forEach((r) => {
            list.appendChild(buildResultCard(r, sessionId, rateUrl));
        });
        section.style.display = 'block';
        section.scrollIntoView({ behavior: globalThis.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
        heading.focus({ preventScroll: true });
    }

    function collectExamAnswers(cards) {
        const itemIds = [];
        const answers = {};
        cards.forEach((card) => {
            const itemId = card.dataset.itemId;
            const fmt = card.dataset.format;
            itemIds.push(itemId);
            if (fmt === 'Multi-Select') {
                answers[itemId] = Array.from(card.querySelectorAll('input[type="checkbox"]:checked')).map((el) => el.value);
            } else {
                const radio = card.querySelector('input[type="radio"]:checked');
                const text = card.querySelector('input[type="text"], textarea');
                let answerVal = '';
                if (radio) {
                    answerVal = radio.value;
                } else if (text) {
                    answerVal = text.value;
                }
                answers[itemId] = answerVal;
            }
        });
        return { itemIds, answers };
    }

    function markSubmitBusy(submitBtn, submitStatus) {
        if (submitBtn) {
            submitBtn.disabled = true;
            submitBtn.setAttribute('aria-busy', 'true');
        }
        if (submitStatus) submitStatus.textContent = 'Grading submission...';
    }

    function restoreSubmitButton(submitBtn, completed) {
        if (!submitBtn) return;
        submitBtn.removeAttribute('aria-busy');
        if (!completed) submitBtn.disabled = false;
    }

    function stopTimer() {
        if (timerInterval) {
            clearInterval(timerInterval);
            timerInterval = null;
        }
    }

    let activeEndTime = null;
    let activeOnExpire = null;
    let announcedOneMin = false;

    function examTick() {
        if (activeEndTime === null || !timerEl) return;
        const remaining = Math.max(0, Math.ceil((activeEndTime - Date.now()) / 1000));
        const mins = String(Math.floor(remaining / 60)).padStart(2, '0');
        const secs = String(remaining % 60).padStart(2, '0');
        timerEl.textContent = mins + ':' + secs;
        if (remaining <= 60 && remaining > 0 && !announcedOneMin) {
            announcedOneMin = true;
            if (timerStatusEl) timerStatusEl.textContent = '1 minute remaining.';
        }
        if (remaining <= 0) {
            stopTimer();
            activeEndTime = null;
            if (timerStatusEl) timerStatusEl.textContent = 'Time expired. Submitting exam.';
            if (typeof activeOnExpire === 'function') activeOnExpire();
        }
    }

    function startTimer(durationSeconds, onExpire) {
        stopTimer();
        if (!timerEl) return;
        const duration = Math.max(60, Number.parseInt(String(durationSeconds || 900), 10) || 900);
        activeEndTime = Date.now() + duration * 1000;
        activeOnExpire = onExpire;
        announcedOneMin = false;
        timerEl.classList.remove('hidden');
        examTick();
        timerInterval = setInterval(examTick, 1000);
    }

    globalThis.addEventListener('pagehide', stopTimer);
    // bfcache restore: the heap (closures, the live exam form, endTime) survives
    // but the interval is dead — restart it against the SAME absolute endTime so
    // wall-clock time spent cached counts down correctly and auto-submit can fire.
    globalThis.addEventListener('pageshow', (event) => {
        if (event.persisted && activeEndTime !== null && !timerInterval) {
            examTick();
            if (activeEndTime !== null && activeEndTime > Date.now()) {
                timerInterval = setInterval(examTick, 1000);
            }
        }
    });

    function getCsrfToken(root) {
        const input = (root || document).querySelector('input[name="csrfmiddlewaretoken"]');
        return input ? input.value : '';
    }

    function isSafeSignedGcsUrl(rawUrl) {
        try {
            const parsed = new URL(String(rawUrl));
            return parsed.protocol === 'https:' && (
                parsed.hostname === 'storage.googleapis.com' ||
                parsed.hostname.endsWith('.storage.googleapis.com')
            );
        } catch (err) {
            console.warn('Ignored malformed signed URL:', err);
            return false;
        }
    }

    function formatAnswerDisplay(val) {
        if (val === null || val === undefined || val === '') return '(Unanswered)';
        if (Array.isArray(val)) return val.length ? val.join(', ') : '(Unanswered)';
        return String(val);
    }

    function renderSessionQuestions(session) {
        if (!examContainer || !session || !Array.isArray(session.questions) || !session.questions.length) return;
        const submitUrl = examContainer.dataset.submitUrl || '';
        const csrfVal = getCsrfToken(document);
        const form = document.createElement('form');
        form.id = 'mock-exam-form';
        form.method = 'post';
        form.dataset.sessionId = String(session.session_id || '');
        form.dataset.submitUrl = submitUrl;

        const csrfInput = document.createElement('input');
        csrfInput.type = 'hidden';
        csrfInput.name = 'csrfmiddlewaretoken';
        csrfInput.value = csrfVal;
        form.appendChild(csrfInput);

        session.questions.forEach((q) => {
            const article = document.createElement('article');
            article.className = 'glass-card quiz-question-card';
            article.dataset.itemId = String(q.item_id || '');
            article.dataset.format = String(q.item_format || 'MCQ');

            const top = document.createElement('div');
            top.className = 'qr-qmeta';
            const strong = document.createElement('strong');
            strong.textContent = 'Question ' + q.index + ' · ' + (q.topic || 'General');
            const meta = document.createElement('span');
            meta.className = 'text-muted';
            meta.textContent = (q.difficulty || 'Medium') + ' · ' + (q.item_format || 'MCQ');
            top.appendChild(strong);
            top.appendChild(meta);
            article.appendChild(top);

            const stemP = document.createElement('p');
            stemP.id = 'stem-' + q.item_id;
            stemP.style.marginBottom = '0.75rem';
            stemP.textContent = q.stem || '';
            article.appendChild(stemP);

            const choices = Array.isArray(q.choices) ? q.choices : [];
            if (choices.length) {
                const fs = document.createElement('fieldset');
                fs.className = 'qr-choices';
                const leg = document.createElement('legend');
                leg.className = 'visually-hidden';
                leg.textContent = 'Question ' + q.index + ': ' + (q.stem || '');
                fs.appendChild(leg);
                const ul = document.createElement('ul');
                ul.className = 'qr-choices-list';
                choices.forEach((choice) => {
                    const li = document.createElement('li');
                    li.style.marginBottom = '0.4rem';
                    const lbl = document.createElement('label');
                    lbl.className = 'qr-choice-label';
                    const inp = document.createElement('input');
                    inp.type = q.item_format === 'Multi-Select' ? 'checkbox' : 'radio';
                    inp.name = 'q_' + q.item_id;
                    inp.value = String(choice);
                    const span = document.createElement('span');
                    span.textContent = String(choice);
                    lbl.appendChild(inp);
                    lbl.appendChild(span);
                    li.appendChild(lbl);
                    ul.appendChild(li);
                });
                fs.appendChild(ul);
                article.appendChild(fs);
            } else {
                const lbl = document.createElement('label');
                lbl.className = 'visually-hidden';
                lbl.htmlFor = 'input-' + q.item_id;
                lbl.textContent = 'Answer for Question ' + q.index;
                article.appendChild(lbl);
                const inp = document.createElement(q.item_format === 'Short Answer' ? 'textarea' : 'input');
                if (inp.tagName === 'INPUT') inp.type = 'text';
                else inp.rows = 3;
                inp.id = 'input-' + q.item_id;
                inp.name = 'q_' + q.item_id;
                inp.className = 'search-input';
                inp.setAttribute('aria-describedby', 'stem-' + q.item_id);
                inp.classList.add('qr-answer-input');
                inp.placeholder = q.item_format === 'Short Answer' ? 'Type your concise answer...' : 'Type your answer...';
                article.appendChild(inp);
            }

            if (q.hint) {
                const det = document.createElement('details');
                det.style.marginTop = '0.5rem';
                const sum = document.createElement('summary');
                sum.style.cursor = 'pointer';
                sum.textContent = 'Show Zero-LLM Hint';
                const hp = document.createElement('p');
                hp.style.marginTop = '0.5rem';
                hp.className = 'text-muted';
                hp.textContent = q.hint;
                det.appendChild(sum);
                det.appendChild(hp);
                article.appendChild(det);
            }
            form.appendChild(article);
        });

        const footer = document.createElement('div');
        footer.className = 'qr-submit-row';
        const btn = document.createElement('button');
        btn.type = 'submit';
        btn.id = 'btn-submit-exam';
        btn.className = 'btn btn-primary';
        btn.textContent = 'Submit Mock Exam';
        const status = document.createElement('span');
        status.id = 'exam-submit-status';
        status.className = 'text-muted';
        status.setAttribute('role', 'status');
        status.setAttribute('aria-live', 'polite');
        footer.appendChild(btn);
        footer.appendChild(status);
        form.appendChild(footer);

        examContainer.replaceChildren(form);
        const resultsSection = document.getElementById('exam-results-section');
        if (resultsSection) resultsSection.style.display = 'none';
        bindExamForm(form, session.duration_seconds || 900);
        // Generation morphs the page off-viewport: keyboard and screen-reader
        // users must not hunt for the exam they just asked for. The target is
        // the first question card rather than its legend — legends here are
        // visually-hidden, so focusing one would leave sighted keyboard users
        // with no visible focus indicator. Focus is programmatic-only, so the
        // card needs a transient tabstop.
        const firstCard = form.querySelector('.quiz-question-card');
        if (firstCard) {
            if (!firstCard.hasAttribute('tabindex')) firstCard.setAttribute('tabindex', '-1');
            examContainer.scrollIntoView({
                behavior: globalThis.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth',
            });
            firstCard.focus({ preventScroll: true });
        }
    }

    // Reads the server-authored error distinction out of a failed rating
    // response envelope. A watchdog abort during the body read is a timeout,
    // not a malformed envelope — it must re-raise rather than be swallowed
    // as a generic failure (CodeRabbit round-1 on #584).
    async function readRatingErrorReason(resp) {
        try {
            const errBody = await resp.clone().json();
            if (errBody && typeof errBody.error === 'string') return errBody.error;
        } catch (envelopeErr) {
            if (envelopeErr?.name === 'AbortError') throw envelopeErr;
            /* non-JSON error envelope — generic copy governs */
        }
        return '';
    }

    function buildFsrsRatingBar(sessionId, itemId, rateUrl) {
        const bar = document.createElement('div');
        bar.setAttribute('role', 'group');
        bar.setAttribute('aria-label', 'Recall confidence rating');
        bar.className = 'qr-fsrs-bar';
        const label = document.createElement('span');
        label.className = 'text-muted';
        label.style.fontSize = '0.85rem';
        label.textContent = 'Recall Confidence:';
        bar.appendChild(label);
        const status = document.createElement('span');
        status.className = 'text-muted';
        status.style.fontSize = '0.8rem';
        status.setAttribute('aria-live', 'polite');

        const ratings = [
            { val: 1, text: '1 Again' },
            { val: 2, text: '2 Hard' },
            { val: 3, text: '3 Good' },
            { val: 4, text: '4 Easy' },
        ];
        const ratingBtns = [];
        let ratingRequestInFlight = false;
        ratings.forEach((rt) => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'btn btn-secondary btn-sm';
            btn.textContent = rt.text;
            btn.setAttribute('aria-pressed', 'false');
            ratingBtns.push(btn);
            btn.addEventListener('click', async () => {
                if (!rateUrl || !sessionId || ratingRequestInFlight) return;
                ratingRequestInFlight = true;
                ratingBtns.forEach((b) => { b.disabled = true; });
                bar.setAttribute('aria-busy', 'true');
                // Stall-bound the rating write the same way the exam
                // submission below is bounded: a connection that stops
                // emitting bytes without closing would otherwise never reach
                // the finally block, latching all four confidence buttons
                // disabled for the life of the results page. 30s matches the
                // mutation-fetch default in main.js — a rating write is a
                // small JSON POST with no provider latency. The retry is
                // safe: rating the same attempt again converges onto the
                // same scheduling state.
                const ratingAbort = new AbortController();
                const ratingTimeout = setTimeout(() => ratingAbort.abort(), 30000);
                try {
                    const resp = await fetch(rateUrl, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrfToken(document) },
                        signal: ratingAbort.signal,
                        body: JSON.stringify({ session_id: sessionId, item_id: itemId, rating: rt.val }),
                    });
                    if (!resp.ok) {
                        // The backend supplies actionable distinctions (409
                        // stale attempt, 404 unknown attempt, 429 throttled)
                        // that "Could not update recall rating" erases.
                        const reason = await readRatingErrorReason(resp);
                        throw new Error(reason || 'Rating failed');
                    }
                    // Same unconfirmed-success class as exam submission: an
                    // expired session answers this POST with the login page
                    // (200 HTML) — resp.ok with no rating persisted — and the
                    // bar would announce 'Scheduled' over silent FSRS loss.
                    // The success envelope carries status 'ok' unconditionally,
                    // so require it before believing anything.
                    const rateData = await resp.json().catch((bodyErr) => {
                        if (bodyErr?.name === 'AbortError') throw bodyErr;
                        return {};
                    });
                    if (rateData.status !== 'ok') {
                        throw new Error('Rating was not confirmed by the server — if your session expired, sign in again before retrying.');
                    }
                    ratingBtns.forEach((b) => b.setAttribute('aria-pressed', b === btn ? 'true' : 'false'));
                    status.textContent = 'Scheduled (' + rt.text + ')';
                } catch (err) {
                    console.error('Failed to update recall rating:', err);
                    if (err.name === 'AbortError') {
                        status.textContent = 'Rating update timed out — please retry.';
                    } else if (err.message && err.message !== 'Rating failed') {
                        status.textContent = err.message;
                    } else {
                        status.textContent = 'Could not update recall rating.';
                    }
                } finally {
                    clearTimeout(ratingTimeout);
                    ratingRequestInFlight = false;
                    ratingBtns.forEach((b) => { b.disabled = false; });
                    bar.removeAttribute('aria-busy');
                }
            });
            bar.appendChild(btn);
        });
        bar.appendChild(status);
        return bar;
    }

    function draftKey(examForm) {
        // Keyed by exam content, not the session nonce: the server mints a
        // fresh session_id per GET, so a session-keyed draft is unreachable
        // after refresh — the persistence would be dead end-to-end. Answers
        // restore strictly by item_id and inputs carry choice-text values, so
        // question/choice reshuffles across rebuilds cannot misplace them.
        const ids = [];
        examForm.querySelectorAll('.quiz-question-card').forEach((card) => {
            if (card.dataset.itemId) ids.push(String(card.dataset.itemId));
        });
        ids.sort((a, b) => {
            if (a === b) return 0;
            return a < b ? -1 : 1;
        });
        // FNV-1a compaction keeps the key short; a collision could only
        // restore item-keyed answers that genuinely match the rendered exam.
        let hash = 0x811c9dc5;
        const joined = ids.join('|');
        for (let i = 0; i < joined.length; i++) {
            hash ^= joined.codePointAt(i);
            hash = (hash * 0x01000193) >>> 0;
        }
        return 'quiz_draft:' + ids.length + ':' + hash.toString(16);
    }

    function collectAnswers(examForm) {
        const answers = {};
        examForm.querySelectorAll('.quiz-question-card').forEach((card) => {
            const itemId = card.dataset.itemId;
            if (card.dataset.format === 'Multi-Select') {
                answers[itemId] = Array.from(card.querySelectorAll('input[type="checkbox"]:checked')).map((el) => el.value);
            } else {
                const radio = card.querySelector('input[type="radio"]:checked');
                const text = card.querySelector('input[type="text"], textarea');
                let answerValue = '';
                if (radio) {
                    answerValue = radio.value;
                } else if (text) {
                    answerValue = text.value;
                }
                answers[itemId] = answerValue;
            }
        });
        return answers;
    }

    // Shared staleness horizon for both restore-time rejection and the
    // init-time sweep (CodeRabbit on #609 — eviction must cover abandoned
    // compositions, not just the reopened one).
    const DRAFT_TTL_MS = 24 * 60 * 60 * 1000;
    // Per-page-load set of question ids the user actually edited in this tab.
    // Restoration deliberately does not populate it — only genuine edits
    // claim ownership, which is what lets concurrent tabs merge rather than
    // clobber (CodeRabbit on #609).
    const draftDirtyKeys = new Set();

    function saveDraft(examForm) {
        // Draft persistence is best-effort: storage may be disabled or full,
        // and a failed save must never interrupt the exam itself.
        // localStorage, not sessionStorage (round-14 QUIZ-F1): the exam items
        // themselves persist server-side for weeks, so answers dying with the
        // tab was a pure-loss artifact of the storage choice — a crash or
        // close discarded both work and remaining wall-clock time. The key is
        // content-derived, so cross-tab same-exam drafts converge rather than
        // contaminate.
        try {
            const key = draftKey(examForm);
            const mine = collectAnswers(examForm);
            // Cross-tab merge: a sibling tab editing the same composition
            // writes the same content-derived key. Overlaying only the keys
            // this tab genuinely dirtied preserves sibling answers instead of
            // replacing the shared snapshot with this tab's stale blanks.
            let merged = mine;
            let prior = null;
            try {
                prior = JSON.parse(localStorage.getItem(key) || 'null');
            } catch {
                prior = null;
            }
            if (prior && typeof prior === 'object' && prior.answers && typeof prior.answers === 'object') {
                // Key-constrained merge: only composition keys are ever
                // copied — a wholesale Object.assign of parsed storage would
                // be a mass-assignment/proto-pollution shape (semgrep), and
                // answers for questions outside the composition are dead
                // weight restoration never reads.
                merged = {};
                Object.keys(mine).forEach((itemId) => {
                    if (draftDirtyKeys.has(itemId) || !Object.prototype.hasOwnProperty.call(prior.answers, itemId)) {
                        merged[itemId] = mine[itemId];
                    } else {
                        merged[itemId] = prior.answers[itemId];
                    }
                });
            }
            localStorage.setItem(key, JSON.stringify({
                answers: merged,
                endTime: activeEndTime,
                savedAt: Date.now()
            }));
        } catch { /* best-effort */ }
    }

    function migrateLegacyDraft(examForm) {
        // Legacy migration (CodeRabbit on #609): exams in flight across
        // the sessionStorage→localStorage transition hold their draft
        // only in sessionStorage. Migrate a valid unexpired legacy draft
        // once; the legacy entry is removed only after persistence
        // succeeds, so a storage failure loses nothing.
        let legacy = null;
        try {
            legacy = JSON.parse(sessionStorage.getItem(draftKey(examForm)) || 'null');
        } catch {
            return null;
        }
        if (!legacy || typeof legacy !== 'object' || !legacy.answers
            || typeof legacy.endTime !== 'number' || legacy.endTime <= Date.now()) {
            return null;
        }
        // The validated snapshot is the user's work — a persistence or
        // cleanup failure must not sacrifice it (CodeRabbit on #609).
        // Persistence stays best-effort: the draft survives in the return
        // value either way, and the next successful saveDraft normalizes
        // storage. The legacy entry is removed only after persistence
        // succeeds, so a quota failure loses nothing.
        legacy.savedAt = Date.now();
        try {
            localStorage.setItem(draftKey(examForm), JSON.stringify(legacy));
            try {
                sessionStorage.removeItem(draftKey(examForm));
            } catch { /* best-effort cleanup */ }
        } catch { /* best-effort persistence */ }
        return legacy;
    }

    function restoreDraft(examForm) {
        // Staleness cap: an ancient same-composition draft must not resurrect
        // — the auto-submit-on-expiry path would otherwise fire weeks later
        // against answers the user no longer remembers writing.
        let saved = null;
        try {
            saved = JSON.parse(localStorage.getItem(draftKey(examForm)) || 'null');
        } catch {
            saved = null;
        }
        if (!saved || typeof saved !== 'object' || !saved.answers) {
            saved = migrateLegacyDraft(examForm);
        }
        if (!saved || typeof saved !== 'object' || !saved.answers) return null;
        if (typeof saved.savedAt !== 'number' || (Date.now() - saved.savedAt) > DRAFT_TTL_MS) {
            clearDraft(examForm);
            return null;
        }
        examForm.querySelectorAll('.quiz-question-card').forEach((card) => {
            const val = saved.answers[card.dataset.itemId];
            if (val === undefined || val === null) return;
            if (card.dataset.format === 'Multi-Select' && Array.isArray(val)) {
                card.querySelectorAll('input[type="checkbox"]').forEach((el) => { el.checked = val.includes(el.value); });
            } else {
                const text = card.querySelector('input[type="text"], textarea');
                const radios = card.querySelectorAll('input[type="radio"]');
                if (text && typeof val === 'string') {
                    text.value = val;
                } else if (radios.length) {
                    radios.forEach((el) => { el.checked = el.value === val; });
                }
            }
        });
        return typeof saved.endTime === 'number' ? saved.endTime : null;
    }

    function clearDraft(examForm) {
        try {
            localStorage.removeItem(draftKey(examForm));
        } catch { /* best-effort */ }
    }

    function sweepExpiredDrafts() {
        // The restore path evicts only the reopened composition's own key;
        // drafts abandoned for a different composition would otherwise
        // outlive the stated 24h horizon forever (CodeRabbit on #609).
        // Unexpired drafts and unrelated keys are never touched.
        try {
            const keys = [];
            for (let i = 0; i < localStorage.length; i += 1) {
                const k = localStorage.key(i);
                if (k && k.startsWith('quiz_draft:')) keys.push(k);
            }
            keys.forEach((k) => {
                let entry = null;
                try {
                    entry = JSON.parse(localStorage.getItem(k) || 'null');
                } catch {
                    entry = null;
                }
                if (!entry || typeof entry !== 'object'
                    || typeof entry.savedAt !== 'number'
                    || (Date.now() - entry.savedAt) > DRAFT_TTL_MS) {
                    localStorage.removeItem(k);
                }
            });
        } catch { /* best-effort */ }
    }

    function bindExamForm(examForm, durationSeconds) {
        if (!examForm) return;
        // Dirty-key ownership is per-composition: the bank reuses persistent
        // items across regenerations, so keys dirtied in a discarded exam
        // would otherwise keep claiming merge ownership in the new one and
        // overwrite a sibling tab's answers with this exam's never-edited
        // blanks.
        draftDirtyKeys.clear();
        let isSubmitting = false;
        let isCompleted = false;

        examForm.addEventListener('keydown', (e) => {
            // Implicit submission also fires from radio/checkbox focus in
            // major browsers, and grading is a one-shot irreversible action —
            // only the submit control itself may trigger it via keyboard.
            if (e.key === 'Enter' && e.target?.tagName === 'INPUT' && e.target.type !== 'submit') {
                e.preventDefault();
            }
        });

        startTimer(durationSeconds, () => {
            if (!isSubmitting && !isCompleted) examForm.requestSubmit();
        });

        // Refresh survival: restore draft answers and the original endTime so a
        // reload mid-exam loses neither work nor wall-clock time. The endTime
        // override must follow startTimer, which recomputes a fresh deadline.
        // Sweep before restore/save (CodeRabbit on #609): expired drafts
        // share the localStorage quota, and a full quota silently fails the
        // first save — evicting the dead weight first gives the live draft
        // its best chance of persisting.
        sweepExpiredDrafts();
        const savedEndTime = restoreDraft(examForm);
        // The deadline may have passed while the tab was closed: wall-clock
        // time is already spent, so the draft must meet the same auto-submit
        // fate it would have met in-session. Arming the fresh timer instead
        // would silently grant a full new exam duration on every refresh — the
        // exact time-reset the contract forbids — because saveDraft below
        // would overwrite the stale deadline with the new one. The submit must
        // fire only after the submit handler is bound, so the expiry is
        // captured here and acted on at the end of binding.
        const draftExpired = Boolean(savedEndTime && savedEndTime <= Date.now());
        if (savedEndTime) {
            activeEndTime = savedEndTime;
        }
        // Persist immediately: until the first edit no input/change event has
        // fired, and without this write the deadline would only exist in the
        // heap — time spent reading before the first answer would silently
        // reset on refresh. Best-effort like every other draft write.
        saveDraft(examForm);
        const persistDraft = () => { if (!isCompleted) saveDraft(examForm); };
        const trackEdit = (e) => {
            const card = e.target && e.target.closest ? e.target.closest('.quiz-question-card') : null;
            if (card && card.dataset.itemId) draftDirtyKeys.add(card.dataset.itemId);
        };
        examForm.addEventListener('input', trackEdit);
        examForm.addEventListener('change', trackEdit);
        examForm.addEventListener('input', persistDraft);
        examForm.addEventListener('change', persistDraft);







        // Envelope adjudication for the submit response — writes the honest
        // failure copy and returns the failure class, or null when grading is
        // genuinely confirmed. A 2xx is not proof of grading: an expired
        // session answers every POST with the login page (200 HTML) because
        // fetch follows the auth redirect, and a mangled proxy envelope
        // degrades identically — both surface here as `{}` from the parse
        // fallback. Declaring completion on that shape would latch isCompleted
        // against retry, disable the inputs, destroy the only surviving copy
        // of the answers, and announce 'Exam graded.' over a 0/0 score —
        // silent answer loss wearing a success face. Grading success carries
        // a results array unconditionally, so its absence is conclusive.
        function submitEnvelopeFailure(resp, data, submitStatus) {
            if (!resp.ok) {
                if (submitStatus) submitStatus.textContent = data.error || 'Exam submission failed. Please retry.';
                return 'rejected';
            }
            if (!Array.isArray(data.results)) {
                if (submitStatus) {
                    submitStatus.textContent = 'Exam submission was not confirmed by the server — your answers are preserved. If your session expired, sign in again before retrying.';
                }
                return 'unconfirmed';
            }
            return null;
        }

        // Completion mutations for a confirmed grading, extracted so the
        // submit handler stays legible — every step here is exactly ordered:
        // inputs lock before the timer dies, and the draft clears only once
        // the results render is guaranteed.
        function applyGradingCompletion(examForm, data, sessionId, rateUrl, submitStatus) {
            // Grading is recorded permanently at first submission: inputs
            // left editable would invite corrections that can never apply.
            examForm.querySelectorAll('input:not([type="hidden"]), textarea').forEach((el) => {
                el.disabled = true;
            });
            stopTimer();
            // A completed exam must never re-arm: clearing the deadline
            // keeps a bfcache restore from restarting the countdown and
            // announcing a spurious expiry over the graded results.
            activeEndTime = null;
            clearDraft(examForm);
            if (submitStatus) submitStatus.textContent = 'Exam graded.';
            renderExamResults(data, sessionId, rateUrl);
        }

        examForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            if (isSubmitting || isCompleted) return;
            const submitBtn = document.getElementById('btn-submit-exam');
            const submitStatus = document.getElementById('exam-submit-status');
            isSubmitting = true;
            markSubmitBusy(submitBtn, submitStatus);

            const cards = Array.from(examForm.querySelectorAll('.quiz-question-card'));
            const { itemIds, answers } = collectExamAnswers(cards);

            const sessionId = examForm.dataset.sessionId || '';
            const rateUrl = examContainer?.dataset?.rateUrl || '';
            // Stall-bound the submission: a connection that stops emitting bytes
            // without closing would otherwise latch isSubmitting until the
            // browser-level timeout (minutes), with the user staring at a
            // spinner and no retry path. 45s is generous for server-side answer
            // matching; the retry is safe even when the server did finish
            // grading because attempt persistence dedups on
            // (session_id, item_id, owner) — a re-submit converges rather than
            // double-counting.
            const submitAbort = new AbortController();
            const submitTimeout = setTimeout(() => submitAbort.abort(), 45000);
            try {
                const resp = await fetch(examForm.dataset.submitUrl, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrfToken(examForm) },
                    signal: submitAbort.signal,
                    body: JSON.stringify({
                        session_id: sessionId,
                        item_ids: itemIds,
                        answers: answers
                    })
                });
                // A watchdog abort during the body read must propagate —
                // swallowing it into `{}` here would render a false
                // 'Exam graded.' with Score 0/0, latch isCompleted against
                // retry, and clear the answer draft: silent data loss on a
                // stalled connection. Malformed envelopes still degrade to
                // the generic failure copy.
                const data = await resp.json().catch((bodyErr) => {
                    if (bodyErr?.name === 'AbortError') throw bodyErr;
                    return {};
                });
                if (submitEnvelopeFailure(resp, data, submitStatus)) {
                    return;
                }
                // A regenerated exam replaces this form mid-flight: mutating
                // shared timer state from the stale closure would kill the
                // live exam's countdown (stopTimer clears whatever interval is
                // current) and splice a discarded exam's results beneath the
                // new questions. The attempts are already recorded server-side,
                // so the honest resolution of a detached form is to drop the
                // render entirely.
                if (!examForm.isConnected) {
                    return;
                }
                isCompleted = true;
                applyGradingCompletion(examForm, data, sessionId, rateUrl, submitStatus);
            } catch (err) {
                console.error('Failed to submit exam:', err);
                if (submitStatus) {
                    submitStatus.textContent = err.name === 'AbortError'
                        ? 'Exam submission timed out. Your answers are preserved; please retry.'
                        : 'Network error while submitting exam. Your answers are preserved; please retry.';
                }
            } finally {
                clearTimeout(submitTimeout);
                isSubmitting = false;
                restoreSubmitButton(submitBtn, isCompleted);
            }
        });

        if (draftExpired) {
            // The handler is bound now: the auto-submit takes the identical
            // path the in-session timer expiry would have taken.
            examForm.requestSubmit();
        }
    }

    const initialForm = document.getElementById('mock-exam-form');
    if (initialForm) {
        bindExamForm(initialForm, timerEl?.dataset?.duration || 900);
    }

    function parseBlueprintWeights(rawWeights) {
        if (!rawWeights) {
            return { ok: true, weights: null };
        }
        try {
            const parsed = JSON.parse(rawWeights);
            if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
                throw new Error('Must be a JSON object');
            }
            return { ok: true, weights: parsed };
        } catch (err) {
            console.warn('Invalid blueprint weights JSON:', err);
            return { ok: false, weights: null };
        }
    }

    function buildGenerationPayload(weights, formats) {
        const rawCount = document.getElementById('gen-count')?.value || '5';
        return {
            difficulty: document.getElementById('gen-difficulty')?.value || 'Medium',
            count: Number.parseInt(rawCount, 10),
            doc_slug: (document.getElementById('gen-doc-slug')?.value || '').trim(),
            formats: formats.length ? formats : ['MCQ'],
            focus_prompt: (document.getElementById('gen-focus')?.value || '').trim(),
            blueprint_weights: weights
        };
    }

    function handleGenerationResponse(resp, data, statusEl) {
        if (!resp.ok) {
            if (statusEl) statusEl.textContent = data.error || 'Generation failed. Please retry.';
            return;
        }
        if (data.session && Array.isArray(data.session.questions) && data.session.questions.length) {
            renderSessionQuestions(data.session);
            const genDetails = document.getElementById('quiz-generator-details');
            if (genDetails) genDetails.open = false;
            if (statusEl) statusEl.textContent = 'Generated ' + data.session.questions.length + ' items.';
        } else {
            // Every legitimate 2xx success carries a session unconditionally —
            // a 200 without one is the login page seen through the auth
            // redirect (or a mangled envelope). A blind reload hides that
            // behind a silent page refresh; the user deserves to know their
            // session is the problem and that nothing was generated.
            if (statusEl) {
                statusEl.textContent = 'Generation was not confirmed by the server — if your session expired, sign in again before retrying.';
            }
        }
    }

    async function submitQuizGeneration(genForm, weights, statusEl) {
        const formats = Array.from(genForm.querySelectorAll('input[name="gen_format"]:checked')).map((el) => el.value);
        // Stall-bound the generation request: a connection that stops emitting
        // bytes without closing would otherwise pin isGenerating=true with the
        // button disabled forever, reload as the only recovery. Generation is
        // provider-latency-bound, so the budget is generous — the exam submit
        // in this file stall-bounds at 45s for the same reason. Abandoning the
        // response mid-flight risks at most a duplicate generation, which the
        // endpoint's per-actor rate limit and monthly budget already bound —
        // an acceptable cost next to a permanently wedged UI.
        const genAbort = new AbortController();
        const genTimeout = setTimeout(() => genAbort.abort(), 60000);
        let resp;
        let data;
        try {
            resp = await fetch(genForm.dataset.generateUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrfToken(genForm) },
                body: JSON.stringify(buildGenerationPayload(weights, formats)),
                signal: genAbort.signal,
            });
            // fetch() resolves when headers arrive — the body budget must cover
            // resp.json() too or a stalled body still wedges generation forever.
            // The abort signal propagates into body reads per the fetch spec.
            data = await resp.json().catch((bodyErr) => {
                // Watchdog aborts are timeouts, not malformed envelopes —
                // swallowing them would misclassify the stall downstream.
                if (bodyErr?.name === 'AbortError') throw bodyErr;
                return {};
            });
        } finally {
            clearTimeout(genTimeout);
        }
        handleGenerationResponse(resp, data, statusEl);
    }

    const genForm = document.getElementById('quiz-generate-form');
    if (genForm) {
        let isGenerating = false;
        genForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            if (isGenerating) return;
            const statusEl = document.getElementById('gen-status');
            const genBtn = document.getElementById('btn-generate-quiz');
            const rawWeights = (document.getElementById('gen-weights')?.value || '').trim();
            const parsedWeights = parseBlueprintWeights(rawWeights);
            if (!parsedWeights.ok) {
                if (statusEl) statusEl.textContent = 'Invalid Blueprint Weighting JSON (expected an object).';
                return;
            }
            isGenerating = true;
            if (genBtn) {
                genBtn.disabled = true;
                genBtn.setAttribute('aria-busy', 'true');
            }
            if (statusEl) statusEl.textContent = 'Generating persistent exam items...';
            try {
                await submitQuizGeneration(genForm, parsedWeights.weights, statusEl);
            } catch (err) {
                console.error('Failed to generate quiz:', err);
                // The watchdog abort is a server-side stall, not a connectivity
                // failure — labeling it "Network error" misleads the user into
                // immediate retries for a failure class retries cannot fix.
                if (statusEl) {
                    statusEl.textContent = err?.name === 'AbortError'
                        ? 'Quiz generation timed out — please retry.'
                        : 'Network error while generating quiz. Please retry.';
                }
            } finally {
                isGenerating = false;
                if (genBtn) {
                    genBtn.disabled = false;
                    genBtn.removeAttribute('aria-busy');
                }
            }
        });
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = {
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
            renderSessionQuestions,
            buildFsrsRatingBar,
            startTimer,
            stopTimer,
            examTick,
        };
    }
})();
