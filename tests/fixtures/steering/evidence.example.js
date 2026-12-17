// Example expected_return: {decision:"", keep_paper_ids:[], drop_paper_ids:[], notes:""}.
// display.papers holds real supplied {id,title,relevance,reading_status,selection}.
// Unchanged IDs are omitted from both returned arrays; original records survive.
(() => {
    const papers = window.widgetDisplay.papers || [];
    const review = window.mountSteeringPaperReview(document.getElementById('paper-review'), papers);
    window.configureSteering({
        collectValues: () => ({
            // Submit confirms the current per-paper selection.
            decision: 'approve',
            keep_paper_ids: Array.from(review.getSelections()).filter(([,s]) => s === 'keep').map(([id]) => id),
            drop_paper_ids: Array.from(review.getSelections()).filter(([,s]) => s === 'drop').map(([id]) => id),
            notes: document.getElementById('iai-steering-feedback').value,
        }),
        validateValues: () => '',
    });
})();
