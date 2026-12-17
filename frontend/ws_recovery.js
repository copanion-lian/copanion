(function attachWsRecovery(root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) {
        module.exports = api;
    }
    if (root) {
        root.CopanionWsRecovery = api;
    }
}(typeof globalThis !== 'undefined' ? globalThis : this, function buildWsRecovery() {
    'use strict';

    function normalizeCursor(value) {
        if (!value || typeof value !== 'object') {
            return { streamId: null, seq: 0 };
        }
        return {
            streamId: typeof value.streamId === 'string' ? value.streamId : null,
            seq: Number.isFinite(value.seq) ? Math.max(0, value.seq) : 0,
        };
    }

    function alignCursor(map, sessionId, streamId) {
        const current = normalizeCursor(map[sessionId]);
        if (current.streamId === streamId) return map;
        return { ...map, [sessionId]: { streamId, seq: 0 } };
    }

    function bumpCursor(map, sessionId, streamId, seq) {
        const current = normalizeCursor(map[sessionId]);
        if (current.streamId === streamId && current.seq >= seq) return map;
        return {
            ...map,
            [sessionId]: {
                streamId,
                seq: current.streamId === streamId ? Math.max(current.seq, seq) : seq,
            },
        };
    }

    function reconnectDelay(attempt) {
        const exponent = Math.min(Math.max(0, attempt - 1), 5);
        return Math.min(1000 * Math.pow(2, exponent), 30000);
    }

    function nextReconnectPlan(previousAttempt, resetBackoff) {
        const attempt = resetBackoff
            ? 1
            : Math.min(Math.max(0, previousAttempt) + 1, 32);
        return { attempt, delayMs: reconnectDelay(attempt) };
    }

    function pongAge(now, lastPongAt) {
        return Math.max(0, now - lastPongAt);
    }

    function pingExpired(now, pingSentAt, timeoutMs) {
        return pingSentAt > 0 && pongAge(now, pingSentAt) > timeoutMs;
    }

    function snapshotWorkspacePath(snapshot) {
        if (!snapshot || typeof snapshot.workspace_path !== 'string') return '';
        const value = snapshot.workspace_path.replace(/^\/+|\/+$/g, '');
        if (!value || value.split('/').includes('..')) return '';
        return value;
    }

    function latestTurnHasAssistantContent(messages, content) {
        if (!Array.isArray(messages)) return false;
        for (let index = messages.length - 1; index >= 0; index -= 1) {
            const message = messages[index];
            if (!message) continue;
            if (message.role === 'assistant') return message.content === content;
            if (message.role === 'user') return false;
        }
        return false;
    }

    return Object.freeze({
        normalizeCursor,
        alignCursor,
        bumpCursor,
        reconnectDelay,
        nextReconnectPlan,
        pongAge,
        pingExpired,
        snapshotWorkspacePath,
        latestTurnHasAssistantContent,
    });
}));