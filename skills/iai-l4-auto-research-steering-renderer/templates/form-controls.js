// Render declared controls only when the generated content contains no fields.
(() => {
    const root = document.getElementById('iai-steering-fields');
    const specs = window.widgetControls || [];
    const supported = new Set(['radio', 'checkbox_group', 'select', 'textarea', 'text', 'number', 'checkbox']);
    const nameOf = spec => spec.name || spec.id;
    const make = (tag, className, text) => {
        const el = document.createElement(tag);
        el.className = className;
        if (text !== undefined) el.textContent = text;
        return el;
    };
    if (window.widgetType === 'structured_form' && !root.querySelector('input,select,textarea') && specs.length
            && specs.every(spec => supported.has(spec.type) && nameOf(spec))
            && new Set(specs.map(nameOf)).size === specs.length) {
        const fields = make('div', 'iai-steering-grid');
        for (const spec of specs) {
            const name = nameOf(spec);
            const initial = spec.default ?? spec.value;
            if (spec.type === 'radio' || spec.type === 'checkbox_group') {
                const group = make('fieldset', 'iai-steering-group');
                group.append(make('legend', '', spec.label || name));
                const choices = make('div', 'iai-steering-group');
                choices.style.display = 'grid';
                choices.style.gap = '10px';
                for (const option of spec.options || []) {
                    const value = typeof option === 'object' ? option.value : option;
                    const label = typeof option === 'object' ? option.label : option;
                    const choice = make('label', 'iai-steering-choice');
                    const input = document.createElement('input');
                    input.type = spec.type === 'radio' ? 'radio' : 'checkbox';
                    input.name = name;
                    input.value = String(value);
                    input.required = spec.type === 'radio' && !!spec.required;
                    input.checked = spec.type === 'radio' ? initial === value : Array.isArray(initial) && initial.includes(value);
                    choice.append(input, make('span', '', label ?? value));
                    choices.append(choice);
                }
                group.append(choices);
                fields.append(group);
            } else {
                const label = make('label', 'iai-steering-field');
                label.append(make('span', '', spec.label || name));
                const input = document.createElement(spec.type === 'textarea' ? 'textarea' : spec.type === 'select' ? 'select' : 'input');
                if (input.tagName === 'INPUT') input.type = spec.type;
                input.name = name;
                input.required = !!spec.required;
                if (spec.type === 'select') {
                    input.append(new Option('Choose an option', ''));
                    for (const option of spec.options || []) {
                        const value = typeof option === 'object' ? option.value : option;
                        input.append(new Option(typeof option === 'object' ? option.label ?? value : option, value));
                    }
                }
                if (initial !== undefined) {
                    if (spec.type === 'checkbox') input.checked = !!initial;
                    else input.value = String(initial);
                }
                if (spec.placeholder) input.placeholder = spec.placeholder;
                label.append(input);
                fields.append(label);
            }
        }
        root.append(fields);
    }
    window.collectFormValues = () => {
        const result = {};
        const inputs = [...root.querySelectorAll('input[name],select[name],textarea[name]')];
        for (const name of new Set(inputs.map(input => input.name))) {
            const group = inputs.filter(input => input.name === name);
            const input = group[0];
            const spec = specs.find(item => nameOf(item) === name);
            if (input.type === 'radio') result[name] = group.find(item => item.checked)?.value || '';
            else if (input.type === 'checkbox') result[name] = spec?.type === 'checkbox_group' || group.length > 1
                ? group.filter(item => item.checked).map(item => item.value) : input.checked;
            else if (input.type === 'number') result[name] = input.value === '' ? '' : input.valueAsNumber;
            else if (input.multiple) result[name] = [...input.selectedOptions].map(item => item.value);
            else result[name] = input.value;
        }
        return result;
    };
})();
