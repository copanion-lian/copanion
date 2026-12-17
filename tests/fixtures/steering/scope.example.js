// Example expected_return: {decision:"", revision_request:"", freeform_note:""}.
// Adapt the bindings to the actual L3 fields; do not add undeclared fields.
window.configureSteering({
    collectValues: () => ({
        decision: document.querySelector('input[name="decision"]:checked')?.value || '',
        revision_request: document.getElementById('revision-request').value.trim(),
        freeform_note: document.getElementById('iai-steering-feedback').value,
    }),
    validateValues: values => {
        if (!values.decision) return 'Choose how to proceed.';
        if (values.decision === 'revise' && !values.revision_request) return 'Describe the requested revision.';
        return '';
    },
});
