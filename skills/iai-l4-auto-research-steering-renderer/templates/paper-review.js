// Reusable single-paper review; data and return-schema mapping belong to L3/L4.
window.mountSteeringPaperReview = (container, papers) => {
    const selections = new Map();
    papers.forEach(paper => {
        if (!paper.id || selections.has(paper.id)) throw new Error('Paper IDs must be present and unique.');
        selections.set(paper.id, ['keep', 'drop'].includes(paper.selection) ? paper.selection : 'unchanged');
    });
    const make = (tag, className, text) => {
        const el = document.createElement(tag);
        el.className = className;
        if (text !== undefined) el.textContent = text;
        return el;
    };
    container.replaceChildren();
    container.classList.add('iai-paper-review');
    const counts = make('p', 'iai-steering-help iai-paper-counts');
    counts.setAttribute('aria-live', 'polite');
    const card = make('article', 'iai-paper-card');
    const nav = make('nav', 'iai-paper-nav');
    nav.setAttribute('aria-label', 'Paper navigation');
    const previous = make('button', '', '← Previous');
    const next = make('button', '', 'Next →');
    previous.type = next.type = 'button';
    const position = make('span', 'iai-paper-position');
    position.setAttribute('aria-live', 'polite');
    nav.append(previous, position, next);
    container.append(card, nav, counts);
    let index = 0;
    // The host toggles all controls on transport changes; restore endpoint limits.
    window.addEventListener('message', event => {
        if (event.source !== parent || event.data?.type !== 'iai_widget_state') return;
        previous.disabled = event.data.enabled === false || index === 0;
        next.disabled = event.data.enabled === false || index >= papers.length - 1;
    });
    const updateCounts = () => {
        const values = [...selections.values()];
        counts.textContent = values.filter(v => v === 'keep').length + ' keep · ' +
            values.filter(v => v === 'drop').length + ' drop · ' +
            values.filter(v => v === 'unchanged').length + ' unchanged';
    };
    const render = () => {
        card.replaceChildren();
        const paper = papers[index];
        previous.disabled = index === 0;
        next.disabled = index >= papers.length - 1;
        if (!paper) {
            card.append(make('p', 'iai-steering-help', 'No papers supplied for review.'));
            position.textContent = '0 papers';
            updateCounts();
            return;
        }
        const top = make('div', 'iai-paper-meta');
        top.append(make('span', 'iai-steering-paper-id', paper.id),
            make('span', '', paper.reading_status || ''));
        const title = make('h3', 'iai-paper-title', paper.title || paper.id);
        card.append(top, title);
        for (const [key, label] of [['relevance', 'Relevance'], ['evidence_role', 'Evidence role'], ['rationale', 'Selection rationale']]) {
            if (!paper[key]) continue;
            const detail = make('div', 'iai-paper-detail');
            detail.append(make('span', '', label), make('p', '', paper[key]));
            card.append(detail);
        }
        const actions = make('fieldset', 'iai-paper-actions');
        actions.append(make('legend', '', 'Action for this paper'));
        for (const [value, label] of [['keep', 'Keep'], ['drop', 'Drop'], ['unchanged', 'Unchanged']]) {
            const choice = make('label', 'iai-paper-action');
            const radio = document.createElement('input');
            radio.type = 'radio';
            radio.name = 'paper-selection';
            radio.value = value;
            radio.checked = selections.get(paper.id) === value;
            radio.setAttribute('aria-label', paper.id + ' ' + label);
            radio.addEventListener('change', () => {
                selections.set(paper.id, value);
                updateCounts();
            });
            choice.append(radio, make('span', '', label));
            actions.append(choice);
        }
        card.append(actions);
        position.textContent = 'Paper ' + (index + 1) + ' of ' + papers.length;
        updateCounts();
        window.resizeSteeringWidget?.();
    };
    previous.addEventListener('click', () => { if (index > 0) { index--; render(); } });
    next.addEventListener('click', () => { if (index < papers.length - 1) { index++; render(); } });
    render();
    return {getSelections: () => new Map(selections)};
};
