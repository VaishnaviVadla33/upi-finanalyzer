/* "Worth it?" questions, used on Home and on the Worth it page. */

/** Shows one payment at a time from questions, saves each answer, then calls done(number answered). */
function askWorth(holder, questions, done) {
    let next = 0, given = 0;
    const show = () => {
        const q = questions[next];
        if (!q) return done(given);
        fill(holder, html`<div class="worth-ask"><p class="worth-what"><b class="num">${money(q.amount)}</b> to <b>${q.name}</b><br>
                <span class="soft">${dayName(q.date)}${q.time ? `, ${clock(q.time)}` : ''}</span></p>
            <div class="pay-buttons"><button class="btn main" type="button" data-answer="yes">Worth it</button>
                <button class="btn main regret" type="button" data-answer="no">Regret it</button></div>
            <div class="row"><button class="btn small" type="button" data-answer="skip">Skip</button>
                <span class="soft small">${questions.length > 1 ? `${next + 1} of ${questions.length}` : ''}</span></div></div>`);
    };
    document.getElementById(holder).onclick = async event => {
        const button = event.target.closest('[data-answer]');
        if (!button || button.disabled) return;
        const all = document.querySelectorAll(`#${holder} button`);
        all.forEach(b => { b.disabled = true; });  // a second tap would answer the next payment
        const result = await api('/api/worth', 'POST', { id: questions[next].id, answer: button.dataset.answer });
        if (!result.success) {
            toast(result.message || 'Could not save that. Please try again.', true);
            return all.forEach(b => { b.disabled = false; });
        }
        if (button.dataset.answer !== 'skip') given++;
        next++;
        show();
    };
    show();
}
