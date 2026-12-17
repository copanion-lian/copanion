(() => {
  // Python replaces null with render_request.overview values from L2, or keeps
  // null when absent. L3 must not copy or rewrite this host-owned script.
  // Shape: {headline, completed, total, activeStage, elapsed, cost, reportedStage}.
  // Counts are numbers; other fields are display strings. Never read extra
  // workflow/budget facts from host metadata or parse prose with a regex.
  const overview = null;
  const byId = id => document.getElementById(id);
  const reportLabel = window.widgetDisplay?.report_label;
  if (reportLabel) {
    const label = document.createElement('span');
    label.className = 'shell-report-label';
    const separator = document.createElement('span');
    separator.className = 'shell-report-separator';
    separator.textContent = '·';
    const number = document.createElement('span');
    number.textContent = `Report ${reportLabel}`;
    label.append(separator, number);
    byId('run-overview').querySelector('.shell-eyebrow').appendChild(label);
  }
  // Presentation-only shortening; keep the canonical identifier in the title.
  const stageLabel = value => String(value).replace(/^research-/, '').replace(/-/g, ' ').replace(/^./, char => char.toUpperCase());
  if (overview) {
    byId('run-overview').hidden = false;
    byId('run-headline').textContent = overview.headline || '';
    const {completed, total} = overview;
    if (Number.isInteger(completed) && Number.isInteger(total) && total > 0 && completed >= 0 && completed <= total) {
      byId('run-progress-row').hidden = false;
      byId('run-progress').max = total;
      byId('run-progress').value = completed;
      byId('run-count').textContent = `${completed} / ${total} steps completed`;
    }
    for (const [label, value] of [['Active stage', overview.activeStage], ['Elapsed time', overview.elapsed], ['Cost', overview.cost]]) {
      if (value == null || value === '') continue;
      const group = document.createElement('div');
      group.dataset.metric = label === 'Active stage' ? 'stage' : label === 'Elapsed time' ? 'elapsed' : 'cost';
      const term = document.createElement('dt');
      const definition = document.createElement('dd');
      term.textContent = label;
      definition.textContent = value;
      if (label === 'Active stage') {
        definition.className = 'shell-stage-value';
        definition.textContent = stageLabel(value);
        definition.title = value;
      }
      group.append(term, definition);
      byId('run-metadata').append(group);
    }
    if (overview.reportedStage && overview.reportedStage !== overview.activeStage) {
      byId('run-reported-stage').hidden = false;
      const label = document.createElement('span');
      label.className = 'shell-note-label';
      label.textContent = 'Last reported stage';
      const stage = document.createElement('span');
      stage.className = 'shell-note-stage';
      stage.textContent = `· ${stageLabel(overview.reportedStage)}`;
      stage.title = overview.reportedStage;
      byId('run-reported-stage').append(label, stage);
    }
  }
  const actions = Array.isArray(window.widgetActions) ? window.widgetActions : [];
  const contract = id => actions.find(action => action.id === id);
  const enabled = () => window.progressActionsEnabled !== false;
  const status = message => { byId('shell-status').textContent = message; };
  for (const [name, action, field] of [['suggest', 'suggest', 'message'], ['details', 'request_details', 'query']]) {
    const input = byId(`shell-${name}`);
    const form = byId(`shell-${name}-form`);
    const limit = contract(action)?.max_length;
    if (Number.isInteger(limit) && limit > 0) input.maxLength = name === 'details' ? Math.min(2000, limit) : limit;
    const error = byId(`shell-${name}-error`);
    const showError = message => {
      error.textContent = message;
      error.hidden = !message;
      if (message) input.setAttribute('aria-invalid', 'true');
      else input.removeAttribute('aria-invalid');
    };
    input.addEventListener('input', () => showError(''));
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (!enabled() || !contract(action)) return;
      const value = input.value;
      const message = !value.trim()
        ? (name === 'suggest' ? 'Add a suggestion before sending.' : 'Enter a question to explore this report.')
        : (input.maxLength > 0 && value.length > input.maxLength ? `Keep your text within ${input.maxLength} characters.` : '');
      showError(message);
      if (message) {
        status('');
        input.focus();
        return;
      }
      window.submitProgressAction(action, {[field]: value});
      status('Request submitted.'); // Submission is not confirmation of execution.
    });
  }
  const closeConfirmation = () => {
    byId('shell-abort-confirm').hidden = true;
    byId('shell-abort').hidden = false;
  };
  byId('shell-abort').addEventListener('click', () => {
    if (!enabled() || !contract('abort')) return;
    byId('shell-abort').hidden = true;
    byId('shell-abort-confirm').hidden = false;
    byId('shell-abort-cancel').focus();
  });
  byId('shell-abort-cancel').addEventListener('click', () => {
    closeConfirmation();
    byId('shell-abort').focus();
  });
  byId('shell-abort-yes').addEventListener('click', () => {
    if (!enabled() || !contract('abort')) return;
    window.submitProgressAction('abort', {confirmed:true});
    closeConfirmation();
    status('Stop request submitted.');
  });
  function refreshControls() {
    for (const [name, action] of [['suggest','suggest'], ['details','request_details']]) {
      byId(`shell-${name}-form`).querySelectorAll('textarea,button').forEach(element => {
        element.disabled = !enabled() || !contract(action);
      });
    }
    for (const id of ['shell-abort','shell-abort-cancel','shell-abort-yes']) byId(id).disabled = !enabled() || !contract('abort');
    if (!enabled()) closeConfirmation();
  }
  window.addEventListener('progressactionstate', refreshControls);
  // Current hosts also update the shared flag in their earlier message handler.
  // Read that host-owned flag; never accept availability from message data here.
  window.addEventListener('message', event => {
    if (event.data?.type === 'iai_progress_state') refreshControls();
  });
  refreshControls();
})();
