// Keep shell behavior unchanged; append a task-specific configureSteering call.
(() => {
    const form = document.getElementById('iai-steering-form');
    const submit = document.getElementById('iai-steering-submit');
    const error = document.getElementById('iai-steering-error');
    const transportStatus = document.getElementById('iai-steering-status');
    const text = window.steeringText || {};
    document.getElementById('iai-steering-content-title').textContent =
        text.content_title || (window.widgetType === 'review_list' ? 'Literature selection' : 'Scope options');
    for (const [key, id] of Object.entries({
        feedback_title: 'iai-steering-feedback-title',
        feedback_label: 'iai-steering-feedback-label',
        submit_label: 'iai-steering-submit',
        dismiss_label: 'iai-steering-dismiss',
    })) {
        if (text[key]) document.getElementById(id).textContent = text[key];
    }
    if (text.feedback_placeholder) {
        document.getElementById('iai-steering-feedback').placeholder = text.feedback_placeholder;
    }
    window.addEventListener('message', event => {
        if (event.source !== parent || event.data?.type !== 'iai_widget_state') return;
        if (typeof event.data.status === 'string') transportStatus.textContent = event.data.status;
        transportStatus.classList.toggle('is-error', event.data.statusKind === 'error');
    });
    window.measureSteeringHeight = () => Math.ceil(form.getBoundingClientRect().height);
    const sizeObserver = new ResizeObserver(() => window.resizeSteeringWidget?.());
    sizeObserver.observe(form);
    let adapter = null;
    const showError = message => {
        error.textContent = message;
        error.hidden = !message;
        if (message) error.focus();
    };
    window.configureSteering = config => {
        if (!config || typeof config.collectValues !== 'function'
            || typeof config.validateValues !== 'function') {
            showError('This form is not ready. Its field bindings are missing.');
            return;
        }
        adapter = config;
        submit.disabled = false;
    };
    form.addEventListener('submit', event => {
        event.preventDefault();
        if (submit.disabled) return;
        if (!adapter) {
            showError('This form is not ready. Its field bindings are missing.');
            return;
        }
        if (!form.reportValidity()) return;
        try {
            const values = adapter.collectValues();
            const validation = adapter.validateValues(values);
            const message = typeof validation === 'string' ? validation
                : validation?.ok === false
                    ? (Array.isArray(validation.errors) ? validation.errors.join(' ') : 'Please review your choices.')
                    : '';
            if (message) { showError(message); return; }
            showError('');
            window.submitWidget(values, document.getElementById('iai-steering-feedback').value);
        } catch (_) {
            showError('Unable to read your choices. Please review the form and try again.');
        }
    });
    document.getElementById('iai-steering-dismiss').addEventListener('click', () => {
        window.dismissWidget(document.getElementById('iai-steering-feedback').value);
    });
    const display = window.widgetDisplay || {};
    const warnings = Array.isArray(display.warnings) ? display.warnings : [];
    const warningBox = document.getElementById('iai-steering-warnings');
    for (const warning of warnings) {
        if (typeof warning !== 'string' || !warning.trim()) continue;
        const p = document.createElement('p');
        p.textContent = warning;
        warningBox.appendChild(p);
        warningBox.hidden = false;
    }
    const evidence = Array.isArray(display.evidence) ? display.evidence : [];
    const list = document.getElementById('iai-steering-evidence-list');
    const sourceDialog = document.getElementById('iai-steering-source-dialog');
    document.getElementById('iai-steering-source-close').addEventListener('click', () => sourceDialog.close());
    for (const item of evidence) {
        if (!item || typeof item.label !== 'string' || typeof item.reference !== 'string') continue;
        const li = document.createElement('li');
        const reference = document.createElement('button');
        reference.type = 'button';
        reference.textContent = item.reference;
        reference.title = item.label;
        reference.setAttribute('aria-haspopup', 'dialog');
        reference.addEventListener('click', () => {
            document.getElementById('iai-steering-source-title').textContent = item.label;
            document.getElementById('iai-steering-source-reference').textContent = item.reference;
            document.getElementById('iai-steering-source-note').textContent =
                typeof item.note === 'string' && item.note ? item.note : 'No additional source details were provided.';
            sourceDialog.showModal();
        });
        li.appendChild(reference);
        list.appendChild(li);
    }
    if (list.children.length) {
        document.getElementById('iai-steering-evidence').hidden = false;
        document.getElementById('iai-steering-evidence-count').textContent = `· ${list.children.length} ${list.children.length === 1 ? 'source' : 'sources'}`;
    }
})();
