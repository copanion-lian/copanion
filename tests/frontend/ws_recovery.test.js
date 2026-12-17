'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const recovery = require('../../frontend/ws_recovery.js');

test('stream changes reset only the matching tab cursor', () => {
    const firstTab = { session: { streamId: 'old', seq: 210 } };
    const secondTab = { session: { streamId: 'old', seq: 75 } };

    const alignedFirst = recovery.alignCursor(firstTab, 'session', 'new');

    assert.deepEqual(alignedFirst.session, { streamId: 'new', seq: 0 });
    assert.deepEqual(secondTab.session, { streamId: 'old', seq: 75 });
});

test('cursor advances monotonically within one stream', () => {
    const initial = { session: { streamId: 'stream', seq: 10 } };
    const advanced = recovery.bumpCursor(initial, 'session', 'stream', 12);

    assert.equal(advanced.session.seq, 12);
    assert.equal(recovery.bumpCursor(advanced, 'session', 'stream', 11), advanced);
});

test('retry delay remains capped for arbitrarily many attempts', () => {
    assert.equal(recovery.reconnectDelay(1), 1000);
    assert.equal(recovery.reconnectDelay(2), 2000);
    assert.equal(recovery.reconnectDelay(6), 30000);
    assert.equal(recovery.reconnectDelay(1000000), 30000);
});

test('wake retry resets exhausted backoff to the first attempt', () => {
    assert.deepEqual(
        recovery.nextReconnectPlan(32, true),
        { attempt: 1, delayMs: 1000 },
    );
    assert.deepEqual(
        recovery.nextReconnectPlan(32, false),
        { attempt: 32, delayMs: 30000 },
    );
});

test('only an outstanding ping can expire after a suspended timer', () => {
    assert.equal(recovery.pingExpired(120000, 0, 60000), false);
    assert.equal(recovery.pingExpired(70000, 10000, 60000), false);
    assert.equal(recovery.pingExpired(70001, 10000, 60000), true);
    assert.equal(recovery.pongAge(75000, 10000), 65000);
});

test('subscription workspace paths are normalized and traversal is rejected', () => {
    assert.equal(
        recovery.snapshotWorkspacePath({ workspace_path: '/sessions/s/workspaces/t/' }),
        'sessions/s/workspaces/t',
    );
    assert.equal(recovery.snapshotWorkspacePath({ workspace_path: '../outside' }), '');
    assert.equal(recovery.snapshotWorkspacePath({}), '');
});

test('replayed terminal content can be deduplicated against saved history', () => {
    const messages = [
        { role: 'user', content: 'question' },
        { role: 'assistant', content: 'answer' },
    ];
    assert.equal(recovery.latestTurnHasAssistantContent(messages, 'answer'), true);
    assert.equal(recovery.latestTurnHasAssistantContent(messages, 'different'), false);
    assert.equal(
        recovery.latestTurnHasAssistantContent(
            [...messages, { role: 'user', content: 'new question' }],
            'answer',
        ),
        false,
    );
});