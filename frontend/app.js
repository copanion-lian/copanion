// Chat application state
const state = {
    messages: [],
    progressWidgetHosts: new Map(),
    iaiWidgetHosts: new Map(),
    isStreaming: false,
    waitingForHumanInput: false,  // True when ask_human is waiting for user response
    ws: null,
    wsReconnectAttempts: 0,
    maxReconnectAttempts: 100,        // raised — laptop sleep + reopen should always recover
    wsReconnectTimer: null,           // setTimeout handle for the pending exp-backoff reconnect
    wsHeartbeatTimer: null,           // setInterval handle for client-side ping
    wsHeartbeatIntervalMs: 20000,     // ping cadence
    // When the disconnect banner is visible AND the tab is foreground,
    // we run a short visible countdown that auto-triggers the reattach
    // unless the user clicks the button first. Both fields are reset
    // (timer cleared, seconds=0) whenever the banner hides or the
    // countdown is cancelled.
    reattachCountdownTimer: null,
    reattachSecondsLeft: 0,
    // True while a manual / countdown-triggered reattach is in flight.
    // Used to suppress the auto-restart of the countdown from the OLD
    // socket's onclose handler (which fires after we've already kicked
    // off a fresh connect) so the user's "Reattaching…" button label
    // is not immediately overwritten with "Reattach in 10s".
    wsReattachInFlight: false,
    // Count of consecutive failed reattach attempts (manual or auto).
    // Drives the failure label on the banner button so the user knows
    // their click was received even when the new socket also fails to
    // open (expired auth, server down, etc.).
    wsReattachFailures: 0,
    stepsPanelVisible: true,
    canvasWorkspacePath: '',  // relative path under FILE_BASE_PATH
    canvasViewerFile: null,   // currently viewed file path
    canvasViewerRaw: '',      // raw content of viewed file
    // Set of directory paths the user has explicitly collapsed (or that
    // were auto-collapsed because they were too big on first render).
    // Persists across refreshCanvas re-renders (which fire on every
    // write_file event) so the user's expand/collapse choices stick.
    canvasCollapsedDirs: new Set(),
    // Track which directories we've already auto-collapsed on first
    // sight so subsequent re-renders don't keep collapsing them after
    // the user has manually expanded.
    canvasAutoCollapsedSeen: new Set(),
    // Editor state (Phase 1+2)
    editorMode: 'view',       // 'view' | 'edit'
    editorDirty: false,       // unsaved changes exist
    editorBaseMtime: null,    // mtime ISO string when file was opened
    editorConflict: null,     // { serverContent, serverMtime } if conflict detected
    editorInstance: null,      // CodeMirror EditorView instance
    editorFileType: '',        // file extension for syntax highlighting
    editorEditable: false,     // whether file type supports editing
    currentStepId: 0,
    lastThinkingStepId: null,
    lastThinkingContent: null,
    currentPlan: null,
    currentTurnStep: null,
    subagentProgress: new Map(),
    subagentProgressTruncated: false,
    theme: localStorage.getItem('theme') || 'dark',
    conversationHistory: [],
    currentConversationId: null,
    uploadedFiles: [],  // Track uploaded files for current session
    sessionId: null,  // Session ID for file storage - will be initialized on page load
    // True when the active conversation was loaded from history (clicking
    // a tab in the sidebar). Drives the session-id badge color so the
    // user sees that uploads and tasks will be routed to the historical
    // session id rather than a fresh one. Reset to false by clearConversation
    // (new chat) and by sendMessage after the first send in this slot.
    viewingHistory: false,
    displayName: null  // User display name from gateway
};

// Generate a unique session ID
function generateSessionId() {
    return 'session_' + Date.now() + '_' + Math.random().toString(36).substr(2, 9);
}

// Each tab keeps its own selection across refresh. localStorage remains
// the default for new tabs and browsers upgrading from older versions.
function rememberSessionId(id) {
    try { sessionStorage.setItem('copanion.sessionId', id); } catch (_) {}
    try { localStorage.setItem('copanion.sessionId', id); } catch (_) {}
}

function getOrCreateSessionId() {
    const KEY = 'copanion.sessionId';
    let id = null;
    try { id = sessionStorage.getItem(KEY); } catch (_) {}
    if (!id) {
        try { id = localStorage.getItem(KEY); } catch (_) {}
    }
    if (!id || isSessionDeleted(id)) id = generateSessionId();
    rememberSessionId(id);
    return id;
}

// Tell the server "I am now watching session X" — any in-flight task for
// that session will replay its buffered events; events for any OTHER
// session this WS was previously subscribed to will stop arriving.
//
// Called whenever `state.sessionId` changes: page load, conversation tab
// switch, "clear conversation" (new id). Without this, the server keeps
// pushing events for the old session and the frontend renders them into
// whichever conversation the user happens to be viewing.
//
// Sends `last_seen_seq` so the server only replays events newer than the
// highest seq this client has already rendered for the session. Without
// this, every tab-switch back to a completed task would re-render the
// final assistant bubble (image, etc.), producing duplicates.
function sendSubscribe() {
    if (!state.sessionId) return;
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) return;
    try {
        state.ws.send(JSON.stringify({
            type: 'subscribe',
            session_id: state.sessionId,
            last_seen_seq: getLastSeenSeq(state.sessionId),
            stream_id: getSeenStreamId(state.sessionId),
        }));
    } catch (e) {
        console.warn('subscribe send failed:', e);
    }
}

// Per-session replay cursors survive refresh as {sessionId: {streamId, seq}}.
// Legacy numeric cursors are reset when the server supplies its stream identity.
const _SEEN_SEQ_KEY = 'copanion.lastSeenSeq';

function _loadSeenSeqMap() {
    try {
        const raw = localStorage.getItem(_SEEN_SEQ_KEY);
        return raw ? (JSON.parse(raw) || {}) : {};
    } catch (_) {
        return {};
    }
}

function _saveSeenSeqMap(map) {
    try { localStorage.setItem(_SEEN_SEQ_KEY, JSON.stringify(map)); } catch (_) {}
}

function getLastSeenSeq(sessionId) {
    if (!sessionId) return 0;
    const cursor = _loadSeenSeqMap()[sessionId];
    return typeof cursor === 'number' ? cursor : (cursor?.seq || 0);
}

function getSeenStreamId(sessionId) {
    return _loadSeenSeqMap()[sessionId]?.streamId || null;
}

function rememberSeenStream(sessionId, streamId) {
    if (!sessionId || !streamId) return;
    const map = _loadSeenSeqMap();
    if (map[sessionId]?.streamId !== streamId) {
        map[sessionId] = {streamId, seq: 0};
        _saveSeenSeqMap(map);
    }
}

function bumpLastSeenSeq(sessionId, seq, streamId) {
    if (!sessionId || typeof seq !== 'number') return;
    if (streamId) rememberSeenStream(sessionId, streamId);
    const map = _loadSeenSeqMap();
    const cursor = map[sessionId];
    const previousSeq = typeof cursor === 'number' ? cursor : (cursor?.seq || 0);
    if (previousSeq < seq) {
        map[sessionId] = cursor?.streamId ? {...cursor, seq} : seq;
        _saveSeenSeqMap(map);
    }
}

// DOM Elements
const messagesContainer = document.getElementById('messagesContainer');
const messageInput = document.getElementById('messageInput');
const actionBtn = document.getElementById('actionBtn');
const inputHint = document.getElementById('inputHint');
const statusDot = document.getElementById('statusDot');
const statusText = document.getElementById('statusText');
const toolsCount = document.getElementById('toolsCount');
const stepsContainer = document.getElementById('stepsContainer');
const stepsStatus = document.getElementById('stepsStatus');
const toggleStepsBtn = document.getElementById('toggleStepsBtn');
const rightPanel = document.getElementById('rightPanel');
const historyList = document.getElementById('historyList');
const uploadedFilesTags = document.getElementById('uploadedFilesTags');
const dragOverlay = document.getElementById('dragOverlay');

// Initialize application
document.addEventListener('DOMContentLoaded', () => {
    initTheme();
    loadConversationHistory();
    fetchUserInfo();
    checkServerStatus();

    // Initialize session ID BEFORE opening the WebSocket. The WS onopen
    // handler immediately calls sendSubscribe(), which is a no-op when
    // state.sessionId is null — so without this ordering the very first
    // subscribe never actually goes out, and the client doesn't get
    // resume-style replay until the user manually loads a conversation
    // tab. Cheap to fix; effects are subtle but real.
    if (!state.sessionId) {
        state.sessionId = getOrCreateSessionId();
        console.log('Session ID:', state.sessionId);
    }

    connectWebSocket();
    setupEventListeners();
    autoResizeTextarea();

    // Initialize file upload features
    setupDragAndDrop();
    setupFilesDrawerDismiss();

    // On refresh, the persisted ``state.sessionId`` may already have
    // attachments associated with it on the server (uploaded in a prior
    // tab/session). Auto-restore the matching conversation so the chat
    // panel and the attachments panel agree — without this the user
    // sees an empty chat next to the previous session's attached files,
    // which looks like a bug ("did I lose my chat? are these files
    // still mine?"). Newest-first because saveCurrentConversation
    // ``unshift``-es; matching by sessionId is the precise key (the
    // file panel filters by sessionId too). Fallback to a fresh chat
    // when no saved conversation matches (e.g. the persisted session
    // id is brand-new with no exchanges yet).
    const restored = (state.conversationHistory || []).find(
        c => c && c.sessionId === state.sessionId,
    );
    if (restored) {
        loadConversation(restored.id);
        // loadConversation sets viewingHistory=true; on refresh we
        // want continuation semantics (new messages append to this
        // conversation), so flip it back. The flag is only read in a
        // single place today, but keep behaviour consistent with
        // "the user just refreshed their active chat".
        state.viewingHistory = false;
    } else {
        loadUploadedFiles();
    }
});

// Fetch user info from gateway and update welcome message
async function fetchUserInfo() {
    try {
        const resp = await fetch('/api/userinfo');
        if (resp.ok) {
            const data = await resp.json();
            state.displayName = data.display_name || null;
            // Update welcome greeting if present
            const welcomeGreeting = document.getElementById('welcomeGreeting');
            if (welcomeGreeting && state.displayName) {
                welcomeGreeting.textContent = `Hi, ${state.displayName}!`;
            }
        }
    } catch (e) {
        console.log('Gateway userinfo not available (running without gateway)');
    }
}

// Initialize theme from localStorage
function initTheme() {
    const savedTheme = localStorage.getItem('theme') || 'dark';
    state.theme = savedTheme;
    document.documentElement.setAttribute('data-theme', savedTheme);
    updateThemeToggleIcon();
}

// Toggle between dark and light theme
function toggleTheme() {
    state.theme = state.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', state.theme);
    localStorage.setItem('theme', state.theme);
    updateThemeToggleIcon();
    for (const host of [...state.progressWidgetHosts.values(), ...state.iaiWidgetHosts.values()]) {
        host.frame.contentWindow?.postMessage({
            type: 'iai_widget_theme', theme: state.theme
        }, '*');
    }
}

// Update theme toggle button icon (CSS handles icon switching via data-theme)
function updateThemeToggleIcon() {
    const themeToggle = document.getElementById('themeToggle');
    if (themeToggle) {
        themeToggle.title = state.theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode';
    }
}

// ==================== Conversation History Functions ====================

const DELETED_SESSION_PREFIX = 'copanion.deletedSession.';

function isSessionDeleted(sessionId) {
    try { return !!sessionId && localStorage.getItem(DELETED_SESSION_PREFIX + sessionId) === '1'; }
    catch (_) { return false; }
}

function readConversationHistory() {
    try {
        const saved = localStorage.getItem('conversationHistory');
        return (saved ? JSON.parse(saved) : [])
            .filter(c => !isSessionDeleted(c.sessionId));
    } catch (e) {
        console.error('Failed to load conversation history:', e);
        return [];
    }
}

// Load conversation history from localStorage
function loadConversationHistory() {
    state.conversationHistory = readConversationHistory();
    renderHistoryList();
}

// Apply only the changed record to the latest history, never a tab's stale list.
function saveConversationHistory(conversation = null, deletedId = null) {
    const history = readConversationHistory().filter(c => c.id !== deletedId);
    if (conversation && !isSessionDeleted(conversation.sessionId)) {
        const index = history.findIndex(c => c.id === conversation.id);
        if (index < 0) history.unshift(conversation);
        else history[index] = conversation;
    }
    state.conversationHistory = history.slice(0, 50);
    try {
        localStorage.setItem('conversationHistory', JSON.stringify(state.conversationHistory));
    } catch (e) {
        console.error('Failed to save conversation history:', e);
    }
}

function leaveDeletedConversation() {
    state.messages = [];
    state.currentConversationId = null;
    state.isStreaming = false;
    setActionButtonSend();
    clearConversation();
}

window.addEventListener('storage', event => {
    if (event.storageArea !== localStorage || (event.key !== 'conversationHistory'
            && !event.key?.startsWith(DELETED_SESSION_PREFIX))) return;
    loadConversationHistory();
    if (isSessionDeleted(state.sessionId)) leaveDeletedConversation();
});

// Generate a unique conversation ID
function generateConversationId() {
    return 'conv_' + Date.now() + '_' + Math.random().toString(36).substr(2, 9);
}

// Get a title for the conversation based on the first user message
function getConversationTitle(messages) {
    const firstUserMsg = messages.find(m => m.role === 'user');
    if (firstUserMsg) {
        const text = firstUserMsg.content;
        // Truncate to first 40 characters
        return text.length > 40 ? text.substring(0, 40) + '...' : text;
    }
    return 'New Conversation';
}

// Save current conversation to history
function saveCurrentConversation() {
    if (state.messages.length === 0 || isSessionDeleted(state.sessionId)) return;
    
    const existing = state.conversationHistory.find(c => c.id === state.currentConversationId);
    const now = new Date().toISOString();
    const conversation = {
        ...existing,
        id: state.currentConversationId || generateConversationId(),
        title: getConversationTitle(state.messages),
        messages: [...state.messages],
        createdAt: existing?.createdAt || now,
        updatedAt: now,
        // Keep the session that owns this conversation's uploads and workspace.
        sessionId: state.sessionId,
        workspacePath: state.canvasWorkspacePath || ''
    };
    state.currentConversationId = conversation.id;
    saveConversationHistory(conversation);
    renderHistoryList();
}

// Load a conversation from history
function loadConversation(conversationId) {
    const conversation = state.conversationHistory.find(c => c.id === conversationId);
    if (!conversation || isSessionDeleted(conversation.sessionId)) return;
    
    // Bug fix #2: Save current conversation before switching to another
    if (state.messages.length > 0 && state.currentConversationId !== conversationId) {
        saveCurrentConversation();
    }
    
    state.currentConversationId = conversationId;
    state.messages = orderProgressDetails([...conversation.messages]);

    // Keep refresh, uploads and WebSocket subscriptions on the selected session.
    state.sessionId = conversation.sessionId || conversationId;
    rememberSessionId(state.sessionId);
    state.viewingHistory = true;
    loadUploadedFiles();  // Load files for this session

    // Tell the server we are now watching this session. If the loaded
    // conversation has an in-flight task, the server replays its buffered
    // events; otherwise we just stop receiving events from whatever
    // session we were subscribed to before. Crucial when the user opens a
    // history tab while another tab's task is still running — without
    // this, that task's events would render into the wrong tab.
    state.isStreaming = false;
    setActionButtonSend();
    sendSubscribe();
    
    // Re-render the messages
    clearProgressWidgetHosts();
    messagesContainer.innerHTML = '';
    state.messages.forEach(msg => {
        const messageEl = createMessageElement(msg.role, msg.content, false, msg.timestamp);
        if (msg.reportReference) appendReportReference(messageEl, msg.reportReference);
        if (msg.role === 'assistant' && isGeneratedProgressCard(msg.progressCard)) {
            const progressId = String(msg.progressCard.id || '');
            if (progressId) {
                messageEl.dataset.progressId = progressId;
                messageEl.classList.add('progress-message');
                renderProgressCard(messageEl, msg.progressCard);
            }
        }
        if (msg.iaiWidget) renderIaiWidget(messageEl, msg);
        messagesContainer.appendChild(messageEl);
    });
    
    // Close right panel if open, then re-open at the workspace this
    // historical conversation last used (if any). Without restoring the
    // canvas root, the file panel shows up empty and the user has no way
    // to discover where the agent's deliverables landed.
    const savedWsPath = conversation.workspacePath || '';
    if (state.canvasWorkspacePath && state.canvasWorkspacePath !== savedWsPath) {
        state.canvasWorkspacePath = '';
    }
    if (savedWsPath) {
        // Defer until after the messages re-render so the right panel
        // animates in cleanly.
        setTimeout(() => openCanvas(savedWsPath), 50);
    }

    // Clear steps panel when loading history
    stepsContainer.innerHTML = `
        <div class="steps-empty">
            <div class="steps-empty-icon">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
            </div>
            <p>This is a historical conversation.</p>
            <p class="steps-empty-hint">Steps are not saved in history.</p>
        </div>
    `;
    updateStepsStatus('idle', 'History');
    
    renderHistoryList();
    scrollToBottom(true);
}

// Delete a conversation from history
function confirmSessionDeletion(conv) {
    if (document.getElementById('deleteSessionDialog')) return Promise.resolve(false);
    return new Promise(resolve => {
        const previousFocus = document.activeElement;
        const dialog = document.createElement('dialog');
        dialog.id = 'deleteSessionDialog';
        dialog.className = 'delete-session-dialog';
        dialog.setAttribute('aria-labelledby', 'deleteSessionTitle');
        dialog.setAttribute('aria-describedby', 'deleteSessionDescription');
        dialog.innerHTML = `
            <h2 id="deleteSessionTitle">Delete conversation?</h2>
            <p class="delete-session-name"></p>
            <p id="deleteSessionDescription">This permanently deletes the conversation and its local session folder, including generated files and reports. <strong>This cannot be undone.</strong></p>
            <p class="delete-session-error" role="alert" hidden></p>
            <div class="delete-session-actions">
                <button type="button" data-action="cancel" autofocus>Cancel</button>
                <button type="button" data-action="delete">Delete permanently</button>
            </div>`;
        dialog.querySelector('.delete-session-name').textContent = conv.title || 'Untitled conversation';
        const cancel = dialog.querySelector('[data-action="cancel"]');
        const confirm = dialog.querySelector('[data-action="delete"]');
        const errorText = dialog.querySelector('.delete-session-error');
        let pending = false;
        const finish = deleted => {
            dialog.close();
            dialog.remove();
            if (previousFocus?.isConnected) previousFocus.focus();
            resolve(deleted);
        };
        cancel.addEventListener('click', () => finish(false));
        dialog.addEventListener('cancel', event => {
            event.preventDefault();
            if (!pending) finish(false);
        });
        confirm.addEventListener('click', async () => {
            if (pending) return;
            pending = true;
            cancel.disabled = confirm.disabled = true;
            confirm.textContent = 'Deleting…';
            dialog.setAttribute('aria-busy', 'true');
            errorText.hidden = true;
            try {
                if (!conv.sessionId) throw new Error('This conversation has no session ID. Its local folder cannot be safely identified.');
                const response = await fetch(`/sessions/${encodeURIComponent(conv.sessionId)}?confirmed=true`, {method: 'DELETE'});
                if (!response.ok) {
                    const result = await response.json().catch(() => ({}));
                    throw new Error(result.detail || 'Could not delete session files.');
                }
                finish(true);
            } catch (error) {
                errorText.textContent = `Deletion failed: ${error.message}`;
                errorText.hidden = false;
                pending = false;
                cancel.disabled = confirm.disabled = false;
                confirm.textContent = 'Delete permanently';
                dialog.removeAttribute('aria-busy');
                cancel.focus();
            }
        });
        document.body.appendChild(dialog);
        dialog.showModal();
        cancel.focus();
    });
}

async function deleteConversation(conversationId, event) {
    // Stop the click from propagating to the parent (which would load the conversation)
    if (event) {
        event.stopPropagation();
    }

    // Clean up the per-session seen-seq bookmark for this conversation so
    // the localStorage map does not grow unboundedly across deletes.
    const conv = state.conversationHistory.find(c => c.id === conversationId);
    if (!conv) return;
    const sid = conv && conv.sessionId;
    if (!await confirmSessionDeletion(conv)) return;
    if (sid) {
        // A separate marker prevents delayed saves/events in another tab from
        // reviving a session whose server directory has already been deleted.
        try { localStorage.setItem(DELETED_SESSION_PREFIX + sid, '1'); } catch (_) {}
        const map = _loadSeenSeqMap();
        if (sid in map) {
            delete map[sid];
            _saveSeenSeqMap(map);
        }
    }

    saveConversationHistory(null, conversationId);
    
    // If we deleted the current conversation, start fresh
    if (state.currentConversationId === conversationId) {
        leaveDeletedConversation();
    }
    
    renderHistoryList();
}

// Render the history list in the sidebar
function renderHistoryList() {
    if (!historyList) return;
    
    if (state.conversationHistory.length === 0) {
        historyList.innerHTML = '<div class="history-empty">No conversation history</div>';
        return;
    }
    
    historyList.innerHTML = state.conversationHistory.map(conv => {
        const isActive = conv.id === state.currentConversationId;
        return `
            <div class="history-item ${isActive ? 'active' : ''}" onclick="loadConversation('${conv.id}')">
                <span class="history-item-icon">💬</span>
                <span class="history-item-title" title="${escapeHtml(conv.title)}">${escapeHtml(conv.title)}</span>
                <button class="history-item-delete" onclick="deleteConversation('${conv.id}', event)" title="Delete conversation">
                    🗑️
                </button>
            </div>
        `;
    }).join('');
}

// Helper function to escape HTML
function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

// ==================== End Conversation History Functions ====================

// Setup event listeners
function setupEventListeners() {
    // Enter sends; Shift/Option (Alt)+Enter inserts a newline. Do not submit IME composition.
    messageInput.addEventListener('keydown', (e) => {
        if (e.key !== 'Enter' || e.isComposing || e.keyCode === 229) return;
        e.preventDefault();
        if (e.shiftKey || e.altKey) {
            messageInput.setRangeText('\n', messageInput.selectionStart, messageInput.selectionEnd, 'end');
            messageInput.dispatchEvent(new Event('input', {bubbles: true}));
        } else sendMessage();
    });

    // Auto-resize textarea
    messageInput.addEventListener('input', autoResizeTextarea);
}

// Toggle right panel visibility (unified Steps + Canvas)
function toggleRightPanel() {
    state.stepsPanelVisible = !state.stepsPanelVisible;
    rightPanel.classList.toggle('hidden', !state.stepsPanelVisible);
    const label = toggleStepsBtn.querySelector('span');
    if (label) label.textContent = state.stepsPanelVisible ? 'Hide Panel' : 'Show Panel';
}

// Legacy alias
function toggleStepsPanel() { toggleRightPanel(); }

// ==================== Canvas Workspace Functions ====================

// Open the Canvas workspace for a given path (show panel + switch to Files tab)
function openCanvas(workspacePath) {
    const newPath = workspacePath || '';
    // Reset collapsed-state memory when the root workspace itself changes.
    // Collapsed paths from the old workspace would be meaningless under the
    // new root and would otherwise leak across history-tab switches.
    if (newPath !== state.canvasWorkspacePath) {
        state.canvasCollapsedDirs = new Set();
        state.canvasAutoCollapsedSeen = new Set();
        state._lastCanvasFiles = null;
        // Allow exactly one auto-switch to the Files tab on the FIRST
        // refreshCanvas after this workspace was opened. After that, the
        // user's tab choice is sticky — a write_file event must not steal
        // focus away from the Steps panel (or the editor) on every save.
        state._canvasAutoSwitchPending = true;
    }
    state.canvasWorkspacePath = newPath;
    // Ensure panel is visible
    if (!state.stepsPanelVisible) {
        state.stepsPanelVisible = true;
        rightPanel.classList.remove('hidden');
        const label = toggleStepsBtn.querySelector('span');
        if (label) label.textContent = 'Hide Panel';
    }
    // Update title
    const titleEl = document.getElementById('canvasTitle');
    if (titleEl) {
        const short = workspacePath ? workspacePath.split('/').filter(Boolean).pop() : 'Garage';
        titleEl.textContent = short;
        titleEl.title = workspacePath;
    }
    // Show refresh button
    const refreshBtn = document.getElementById('refreshCanvasBtn');
    if (refreshBtn) refreshBtn.style.display = '';
    // Persist into the active conversation record so reopening this
    // historical conversation later restores the same workspace root.
    _persistWorkspacePathToConversation(workspacePath || '');
    // Load file tree in background; stay on Steps tab until files appear
    refreshCanvas();
}

// Update the active conversation record's workspacePath in-place so the
// next ``loadConversation`` can restore Canvas. No-op when no
// conversation is active yet (e.g. before the first user message).
function _persistWorkspacePathToConversation(wsPath) {
    if (!state.currentConversationId) return;
    const conv = state.conversationHistory.find(c => c.id === state.currentConversationId);
    if (!conv) return;
    if (conv.workspacePath !== wsPath) {
        conv.workspacePath = wsPath || '';
        saveConversationHistory(conv);
    }
}

// Reset the Canvas workspace/viewer state while keeping the right panel
// available. New Chat uses this so Files/Editor never show the previous
// conversation's workspace.
function resetCanvasState() {
    state.canvasWorkspacePath = '';
    state.canvasViewerFile = null;
    state.canvasViewerRaw = '';
    state.canvasCollapsedDirs = new Set();
    state.canvasAutoCollapsedSeen = new Set();
    state._lastCanvasFiles = null;
    state._canvasAutoSwitchPending = false;
    state.editorMode = 'view';
    state.editorDirty = false;
    state.editorBaseMtime = null;
    state.editorConflict = null;
    state.editorFileType = '';
    state.editorEditable = false;
    destroyEditor();
    hideConflictBanner();
}

// Close the Canvas (reset workspace/viewer state, panel stays open on Steps tab)
function closeCanvas() {
    resetCanvasState();
    _persistWorkspacePathToConversation('');
    const titleEl = document.getElementById('canvasTitle');
    if (titleEl) {
        titleEl.textContent = 'Garage';
        titleEl.title = '';
    }
    const refreshBtn = document.getElementById('refreshCanvasBtn');
    if (refreshBtn) refreshBtn.style.display = 'none';
    const tree = document.getElementById('canvasFileTree');
    if (tree) tree.innerHTML = '';
    const empty = document.getElementById('canvasFilesEmpty');
    if (empty) empty.style.display = 'flex';
    const headerEl = document.getElementById('viewerHeader');
    if (headerEl) headerEl.style.display = 'none';
    const nameEl = document.getElementById('viewerFilename');
    if (nameEl) nameEl.textContent = '';
    const contentEl = document.getElementById('viewerContent');
    if (contentEl) {
        contentEl.innerHTML = `
            <div class="canvas-empty">
                <p>No file selected.</p>
                <p class="canvas-empty-hint">Choose a file from the Files tab to preview or edit it.</p>
            </div>
        `;
    }
    const toggleBtn = document.getElementById('editorToggleBtn');
    const saveBtn = document.getElementById('editorSaveBtn');
    const dirtyDot = document.getElementById('editorDirtyDot');
    if (toggleBtn) toggleBtn.style.display = 'none';
    if (saveBtn) saveBtn.style.display = 'none';
    if (dirtyDot) dirtyDot.style.display = 'none';
    switchCanvasTab('steps');
}

// Refresh the file tree from the backend
async function refreshCanvas() {
    const requestedWorkspacePath = state.canvasWorkspacePath;
    if (!requestedWorkspacePath) return;
    const tree = document.getElementById('canvasFileTree');
    const empty = document.getElementById('canvasFilesEmpty');
    if (!tree) return;
    try {
        const resp = await fetch(`/workspace/files?path=${encodeURIComponent(requestedWorkspacePath)}`);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        if (state.canvasWorkspacePath !== requestedWorkspacePath) {
            return;
        }
        // Cache the raw tree so toggleCanvasDir can re-render without
        // refetching from the server on every expand/collapse click.
        state._lastCanvasFiles = data.files || [];
        if (data.files && data.files.length > 0) {
            if (empty) empty.style.display = 'none';
            tree.innerHTML = renderFileTree(data.files);
            // Auto-switch to Files tab ONLY on the first refresh after
            // this workspace was opened (i.e. immediately following
            // openCanvas). Subsequent refreshes triggered by write_file
            // / map_progress / file_changed events must NOT steal focus
            // away from whatever tab the user last clicked — stealing
            // focus on every save is annoying when the user is reading
            // Steps or editing a file in the viewer.
            if (state._canvasAutoSwitchPending) {
                state._canvasAutoSwitchPending = false;
                const activeTab = document.querySelector('.canvas-tab.active');
                if (activeTab && activeTab.dataset.tab === 'steps') {
                    switchCanvasTab('files');
                }
            }
        } else {
            if (empty) empty.style.display = 'flex';
            tree.innerHTML = '';
        }
    } catch (e) {
        console.error('Failed to load workspace files:', e);
        tree.innerHTML = `<div class="canvas-empty"><p>Failed to load files</p></div>`;
    }
}

// Render a file tree from API data
function renderFileTree(files, depth) {
    depth = depth || 0;
    // Auto-collapse threshold: a directory with > AUTO_COLLAPSE_MIN
    // immediate children is collapsed by default the first time we
    // see it. Without this, a per_item/ dir with 189 files dumps
    // everything into the panel and makes the workspace unscannable.
    const AUTO_COLLAPSE_MIN = 20;
    let html = '';
    for (const f of files) {
        if (f.type === 'dir') {
            const dirPath = f.path || f.name;
            const childCount = (f.children && f.children.length) || 0;
            // Apply auto-collapse exactly once per dir per page-lifetime,
            // so re-expanding manually is sticky.
            if (childCount > AUTO_COLLAPSE_MIN
                && !state.canvasAutoCollapsedSeen.has(dirPath)) {
                state.canvasCollapsedDirs.add(dirPath);
                state.canvasAutoCollapsedSeen.add(dirPath);
            }
            const isCollapsed = state.canvasCollapsedDirs.has(dirPath);
            const caret = isCollapsed
                ? '<svg class="ft-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>'
                : '<svg class="ft-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>';
            const countBadge = childCount > 0
                ? `<span class="ft-count">${childCount}</span>`
                : '';
            html += `<div class="file-tree-dir-label" data-dir-path="${escapeHtml(dirPath)}" style="padding-left:${depth * 16 + 8}px" onclick="toggleCanvasDir('${escapeHtml(dirPath)}')" title="${escapeHtml(dirPath)}">
                ${caret}
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>
                <span class="ft-name">${escapeHtml(f.name)}</span>
                ${countBadge}
            </div>`;
            if (!isCollapsed && f.children && f.children.length > 0) {
                html += renderFileTree(f.children, depth + 1);
            }
        } else {
            const sizeStr = formatFileSize(f.size || 0);
            const ext = f.name.split('.').pop().toLowerCase();
            const icon = getFileTreeIcon(ext);
            html += `<div class="file-tree-item" style="padding-left:${depth * 16 + 8}px" onclick="openFileInViewer('${escapeHtml(f.path)}')" title="${escapeHtml(f.path)}">
                ${icon}
                <span class="ft-name">${escapeHtml(f.name)}</span>
                <span class="ft-size">${sizeStr}</span>
            </div>`;
        }
    }
    return html;
}

// Toggle the collapsed/expanded state of a directory in the canvas
// file tree. Re-renders from the cached tree data so we don't refetch
// from the server on every click.
function toggleCanvasDir(dirPath) {
    if (state.canvasCollapsedDirs.has(dirPath)) {
        state.canvasCollapsedDirs.delete(dirPath);
    } else {
        state.canvasCollapsedDirs.add(dirPath);
    }
    // Re-render in place using the cached tree data if available;
    // otherwise fall back to a fresh fetch.
    if (state._lastCanvasFiles) {
        const tree = document.getElementById('canvasFileTree');
        if (tree) tree.innerHTML = renderFileTree(state._lastCanvasFiles);
    } else {
        refreshCanvas();
    }
}

function getFileTreeIcon(ext) {
    const mdExts = ['md', 'txt', 'log'];
    const codeExts = ['py', 'js', 'ts', 'css', 'html', 'json', 'yaml', 'yml', 'sh', 'bash', 'toml', 'cfg', 'ini', 'tex', 'bib', 'r', 'xml'];
    const imgExts = ['png', 'jpg', 'jpeg', 'gif', 'svg', 'webp'];
    if (mdExts.includes(ext)) return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>';
    if (codeExts.includes(ext)) return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>';
    if (imgExts.includes(ext)) return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>';
    return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>';
}

// Open a file in the Editor tab (defaults to view mode)
async function openFileInViewer(filePath) {
    // If we have unsaved changes, confirm before navigating away
    if (state.editorDirty) {
        if (!confirm('You have unsaved changes. Discard them?')) return;
    }
    // Reset editor state
    destroyEditor();
    state.editorMode = 'view';
    state.editorDirty = false;
    state.editorConflict = null;
    hideConflictBanner();

    switchCanvasTab('viewer');
    const headerEl = document.getElementById('viewerHeader');
    const nameEl = document.getElementById('viewerFilename');
    const contentEl = document.getElementById('viewerContent');
    if (headerEl) headerEl.style.display = 'flex';
    if (nameEl) nameEl.textContent = filePath.split('/').pop();
    if (contentEl) contentEl.innerHTML = '<div class="canvas-empty"><p>Loading...</p></div>';

    // Hide editor-specific buttons initially
    const toggleBtn = document.getElementById('editorToggleBtn');
    const saveBtn = document.getElementById('editorSaveBtn');
    const dirtyDot = document.getElementById('editorDirtyDot');
    if (toggleBtn) toggleBtn.style.display = 'none';
    if (saveBtn) saveBtn.style.display = 'none';
    if (dirtyDot) dirtyDot.style.display = 'none';

    // Highlight active file in tree
    document.querySelectorAll('.file-tree-item').forEach(el => el.classList.remove('active'));
    document.querySelectorAll('.file-tree-item').forEach(el => {
        if (el.title === filePath) el.classList.add('active');
    });

    try {
        const resp = await fetch(`/workspace/content?path=${encodeURIComponent(filePath)}`);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        state.canvasViewerFile = data.path;
        state.canvasViewerRaw = data.content || '';
        state.editorBaseMtime = data.modified || null;
        state.editorFileType = (data.extension || '').replace('.', '');

        if (data.type === 'text') {
            // Show edit button for text files (max 500KB for editing)
            const canEdit = data.size < 512000;
            state.editorEditable = canEdit;
            if (toggleBtn && canEdit) toggleBtn.style.display = '';

            const ext = state.editorFileType;
            if (['md', 'txt'].includes(ext)) {
                contentEl.innerHTML = `<div class="rendered-md">${renderCanvasMarkdown(data.content)}</div>`;
            } else {
                contentEl.innerHTML = `<pre class="raw-code">${escapeHtml(data.content)}</pre>`;
            }
        } else if (data.type === 'image') {
            state.editorEditable = false;
            contentEl.innerHTML = `<div class="viewer-image-container">
                <img src="${data.download_url}" alt="${escapeHtml(data.name)}" class="viewer-image" />
            </div>`;
        } else if (data.type === 'pdf') {
            state.editorEditable = false;
            contentEl.innerHTML = `<div class="viewer-pdf-container">
                <iframe src="${data.download_url}" class="viewer-pdf" title="${escapeHtml(data.name)}"></iframe>
            </div>`;
        } else {
            state.editorEditable = false;
            contentEl.innerHTML = `<div class="canvas-empty">
                <p>Binary file: ${escapeHtml(data.name)} (${formatFileSize(data.size)})</p>
                <button class="canvas-action-btn" style="width:auto;padding:6px 12px;font-size:12px" onclick="window.open('${data.download_url}')">Download</button>
            </div>`;
        }
    } catch (e) {
        console.error('Failed to load file:', e);
        if (contentEl) contentEl.innerHTML = `<div class="canvas-empty"><p>Failed to load file</p></div>`;
    }
}

// Copy viewer raw content (also works in edit mode)
function copyViewerContent() {
    let content = state.canvasViewerRaw;
    if (state.editorMode === 'edit') {
        if (state.editorInstance) content = state.editorInstance.state.doc.toString();
        else { const ta = document.getElementById('editorFallback'); if (ta) content = ta.value; }
    }
    if (!content) return;
    navigator.clipboard.writeText(content).then(() => {
        showNotification('Copied to clipboard', 'success');
    }).catch(() => showNotification('Failed to copy', 'error'));
}

// Download the currently viewed file
function downloadViewerFile() {
    if (!state.canvasViewerFile) return;
    window.open(`/download?path=${encodeURIComponent(state.canvasViewerFile)}`);
}

// ==================== Editor Functions (Phase 1+2) ====================

// Get the CodeMirror language extension for a file type
function getEditorLanguage(ext) {
    if (!window.CM) return [];
    const map = {
        'md': () => window.CM.markdown(),
        'txt': () => window.CM.markdown(),
        'py': () => window.CM.python(),
        'json': () => window.CM.jsonLang(),
        'js': () => window.CM.javascript(),
        'ts': () => window.CM.javascript(),
    };
    const fn = map[ext];
    return fn ? [fn()] : [];
}

// CodeMirror is published as about thirty small packages, loaded from esm.sh.
// esm.sh resolves every "^" dependency range to the newest release at the
// time of the request, so pinning only the eight packages imported below let
// the shared core (@codemirror/state, @codemirror/view) load a second time
// in a newer version. An editor built from two copies of the core shows no
// line numbers and no theme and never reports a change. So every package is
// pinned: each address names the exact version of everything behind it.
const CODEMIRROR_VERSIONS = {
    '@codemirror/autocomplete': '6.20.4',
    '@codemirror/commands': '6.11.2',
    '@codemirror/lang-css': '6.3.1',
    '@codemirror/lang-html': '6.4.12',
    '@codemirror/lang-javascript': '6.2.5',
    '@codemirror/lang-json': '6.0.2',
    '@codemirror/lang-markdown': '6.5.3',
    '@codemirror/lang-python': '6.2.1',
    '@codemirror/language': '6.13.1',
    '@codemirror/lint': '6.9.8',
    '@codemirror/search': '6.7.3',
    '@codemirror/state': '6.7.6',
    '@codemirror/streamparser': '6.0.0',
    '@codemirror/theme-one-dark': '6.1.3',
    '@codemirror/view': '6.44.3',
    '@lezer/common': '1.5.7',
    '@lezer/css': '1.3.9',
    '@lezer/highlight': '1.2.5',
    '@lezer/html': '1.3.14',
    '@lezer/javascript': '1.5.8',
    '@lezer/json': '1.0.3',
    '@lezer/lr': '1.4.14',
    '@lezer/markdown': '1.8.3',
    '@lezer/python': '1.1.22',
    '@marijn/find-cluster-break': '1.0.4',
    'codemirror': '6.0.2',
    'crelt': '1.0.7',
    'style-mod': '4.1.5',
    'w3c-keyname': '2.2.8',
};
const CODEMIRROR_VIEW_NEEDS = [
    '@codemirror/state', '@marijn/find-cluster-break', 'crelt', 'style-mod', 'w3c-keyname',
];
const CODEMIRROR_LANGUAGE_NEEDS = [
    ...CODEMIRROR_VIEW_NEEDS, '@codemirror/view', '@codemirror/language', '@codemirror/streamparser',
    '@lezer/common', '@lezer/highlight', '@lezer/lr',
];
// Everything each imported package depends on, directly or not. The list in
// an address has to be exactly that package's own dependencies: with a longer
// one esm.sh serves the shared packages under a second address, twice.
const CODEMIRROR_NEEDS = {
    '@codemirror/state': ['@marijn/find-cluster-break'],
    '@codemirror/view': CODEMIRROR_VIEW_NEEDS,
    '@codemirror/theme-one-dark': CODEMIRROR_LANGUAGE_NEEDS,
    '@codemirror/lang-json': [...CODEMIRROR_LANGUAGE_NEEDS, '@lezer/json'],
    '@codemirror/lang-python': [...CODEMIRROR_LANGUAGE_NEEDS, '@codemirror/autocomplete', '@lezer/python'],
    '@codemirror/lang-javascript': [
        ...CODEMIRROR_LANGUAGE_NEEDS, '@codemirror/autocomplete', '@codemirror/lint', '@lezer/javascript',
    ],
    '@codemirror/lang-markdown': [
        ...CODEMIRROR_LANGUAGE_NEEDS, '@codemirror/autocomplete', '@codemirror/lint',
        '@codemirror/lang-css', '@codemirror/lang-html', '@codemirror/lang-javascript',
        '@lezer/css', '@lezer/html', '@lezer/javascript', '@lezer/markdown',
    ],
    'codemirror': [
        ...CODEMIRROR_LANGUAGE_NEEDS, '@codemirror/autocomplete', '@codemirror/commands',
        '@codemirror/lint', '@codemirror/search',
    ],
};

function codeMirrorUrl(name) {
    const needs = [...CODEMIRROR_NEEDS[name]].sort()
        .map(dep => `${dep}@${CODEMIRROR_VERSIONS[dep]}`).join(',');
    return `https://esm.sh/${name}@${CODEMIRROR_VERSIONS[name]}?deps=${needs}`;
}

// Lazy-load CodeMirror 6 from CDN (only on first edit)
let _cmLoadPromise = null;
function loadCodeMirror() {
    if (window.CM) return Promise.resolve();
    if (_cmLoadPromise) return _cmLoadPromise;
    _cmLoadPromise = (async () => {
        // Race CDN imports against a timeout so the editor doesn't hang forever
        const timeout = new Promise((_, reject) =>
            setTimeout(() => reject(new Error('CDN timeout')), 8000)
        );
        try {
            const modules = await Promise.race([
                Promise.all([
                    import(codeMirrorUrl('@codemirror/view')),
                    import(codeMirrorUrl('@codemirror/state')),
                    import(codeMirrorUrl('codemirror')),
                    import(codeMirrorUrl('@codemirror/theme-one-dark')),
                    import(codeMirrorUrl('@codemirror/lang-markdown')),
                    import(codeMirrorUrl('@codemirror/lang-python')),
                    import(codeMirrorUrl('@codemirror/lang-json')),
                    import(codeMirrorUrl('@codemirror/lang-javascript')),
                ]),
                timeout,
            ]);
            const [
                {EditorView, keymap},
                {EditorState},
                {basicSetup},
                {oneDark},
                {markdown},
                {python},
                {json: jsonLang},
                {javascript},
            ] = modules;
            window.CM = {EditorView, EditorState, basicSetup, keymap, oneDark, markdown, python, jsonLang, javascript};
        } catch (e) {
            console.error('Failed to load CodeMirror:', e);
            _cmLoadPromise = null;  // allow retry
            throw e;
        }
    })();
    return _cmLoadPromise;
}

// Create a CodeMirror editor instance
function createEditor(content, ext) {
    if (!window.CM) {
        console.warn('CodeMirror not loaded yet');
        return null;
    }
    const container = document.getElementById('editorContainer');
    if (!container) return null;

    const {EditorView, EditorState, basicSetup, keymap: cm_keymap, oneDark} = window.CM;

    // Save keybinding (Ctrl+S / Cmd+S)
    const saveKeymap = cm_keymap.of([{
        key: 'Mod-s',
        run: () => { editorSave(); return true; },
    }]);

    const startState = EditorState.create({
        doc: content,
        extensions: [
            basicSetup,
            oneDark,
            saveKeymap,
            ...getEditorLanguage(ext),
            EditorView.updateListener.of(update => {
                if (update.docChanged) {
                    state.editorDirty = true;
                    updateDirtyIndicator();
                }
            }),
            EditorView.theme({
                '&': { height: '100%', fontSize: '12.5px' },
                '.cm-scroller': { overflow: 'auto', fontFamily: "'Menlo','Monaco','Cascadia Code','Courier New',monospace" },
                '.cm-content': { padding: '8px 0' },
            }),
        ],
    });

    const view = new EditorView({ state: startState, parent: container });
    return view;
}

// Destroy the current editor instance
function destroyEditor() {
    if (state.editorInstance) {
        state.editorInstance.destroy();
        state.editorInstance = null;
    }
    const container = document.getElementById('editorContainer');
    if (container) container.innerHTML = '';
}

// Toggle between view and edit mode
async function toggleEditorMode() {
    if (state.editorMode === 'view') {
        // Lazy-load CodeMirror on first edit
        const contentEl = document.getElementById('viewerContent');
        const editorEl = document.getElementById('editorContainer');
        let useFallback = false;
        try {
            if (!window.CM) {
                if (contentEl) contentEl.innerHTML = '<div class="canvas-empty"><p>Loading editor...</p></div>';
                await loadCodeMirror();
            }
            // Switch to edit mode with CodeMirror
            state.editorMode = 'edit';
            if (contentEl) contentEl.style.display = 'none';
            if (editorEl) editorEl.style.display = 'flex';

            // Create CodeMirror instance
            state.editorInstance = createEditor(state.canvasViewerRaw, state.editorFileType);
            if (!state.editorInstance) throw new Error('Editor creation returned null');

            // Update button states
            const toggleBtn = document.getElementById('editorToggleBtn');
            const saveBtn = document.getElementById('editorSaveBtn');
            if (toggleBtn) {
                toggleBtn.title = 'View rendered';
                toggleBtn.classList.add('active');
                // Swap icons: hide edit, show view
                const editIcon = toggleBtn.querySelector('.icon-edit');
                const viewIcon = toggleBtn.querySelector('.icon-view');
                if (editIcon) editIcon.style.display = 'none';
                if (viewIcon) viewIcon.style.display = '';
            }
            if (saveBtn) saveBtn.style.display = '';
        } catch (e) {
            console.error('CodeMirror editor failed, using fallback:', e);
            useFallback = true;
        }

        if (useFallback) {
            // Fall back to a plain textarea
            if (contentEl) contentEl.style.display = 'none';
            if (editorEl) {
                editorEl.style.display = 'flex';
                editorEl.innerHTML = `<textarea class="editor-fallback" id="editorFallback">${escapeHtml(state.canvasViewerRaw)}</textarea>`;
                const ta = document.getElementById('editorFallback');
                if (ta) {
                    ta.addEventListener('input', () => { state.editorDirty = true; updateDirtyIndicator(); });
                    ta.addEventListener('keydown', (e) => { if ((e.ctrlKey || e.metaKey) && e.key === 's') { e.preventDefault(); editorSave(); } });
                }
            }
            state.editorMode = 'edit';
            const toggleBtn = document.getElementById('editorToggleBtn');
            const saveBtn = document.getElementById('editorSaveBtn');
            if (toggleBtn) {
                toggleBtn.title = 'View rendered';
                toggleBtn.classList.add('active');
                // Swap icons: hide edit, show view
                const editIcon = toggleBtn.querySelector('.icon-edit');
                const viewIcon = toggleBtn.querySelector('.icon-view');
                if (editIcon) editIcon.style.display = 'none';
                if (viewIcon) viewIcon.style.display = '';
            }
            if (saveBtn) saveBtn.style.display = '';
            showNotification('Editor loaded (basic mode)', 'info');
        }
    } else {
        // Switch back to view mode
        if (state.editorDirty) {
            if (!confirm('You have unsaved changes. Discard them?')) return;
        }
        state.editorMode = 'view';
        state.editorDirty = false;
        destroyEditor();

        const contentEl = document.getElementById('viewerContent');
        const editorEl = document.getElementById('editorContainer');
        if (editorEl) editorEl.style.display = 'none';

        // Re-render the file content (it was replaced by "Loading editor..." on entry)
        if (contentEl) {
            const ext = state.editorFileType;
            if (['md', 'txt'].includes(ext)) {
                contentEl.innerHTML = `<div class="rendered-md">${renderCanvasMarkdown(state.canvasViewerRaw)}</div>`;
            } else {
                contentEl.innerHTML = `<pre class="raw-code">${escapeHtml(state.canvasViewerRaw)}</pre>`;
            }
            contentEl.style.display = '';
        }

        const toggleBtn = document.getElementById('editorToggleBtn');
        const saveBtn = document.getElementById('editorSaveBtn');
        const dirtyDot = document.getElementById('editorDirtyDot');
        if (toggleBtn) {
            toggleBtn.title = 'Edit file';
            toggleBtn.classList.remove('active');
            // Swap icons: show edit, hide view
            const editIcon = toggleBtn.querySelector('.icon-edit');
            const viewIcon = toggleBtn.querySelector('.icon-view');
            if (editIcon) editIcon.style.display = '';
            if (viewIcon) viewIcon.style.display = 'none';
        }
        if (saveBtn) saveBtn.style.display = 'none';
        if (dirtyDot) dirtyDot.style.display = 'none';
    }
}

// Update the dirty indicator dot
function updateDirtyIndicator() {
    const dot = document.getElementById('editorDirtyDot');
    const saveBtn = document.getElementById('editorSaveBtn');
    if (dot) dot.style.display = state.editorDirty ? '' : 'none';
    if (saveBtn) saveBtn.classList.toggle('dirty', state.editorDirty);
}

// Save the editor content
async function editorSave() {
    if (!state.canvasViewerFile) return;

    // Get content from CodeMirror or fallback textarea
    let content;
    if (state.editorInstance) {
        content = state.editorInstance.state.doc.toString();
    } else {
        const ta = document.getElementById('editorFallback');
        if (ta) content = ta.value;
    }
    if (content === undefined) return;

    const saveBtn = document.getElementById('editorSaveBtn');
    if (saveBtn) saveBtn.classList.add('saving');

    try {
        const resp = await fetch('/workspace/save', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                path: state.canvasViewerFile,
                content: content,
                base_mtime: state.editorBaseMtime || '',
            }),
        });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();

        if (data.status === 'conflict') {
            // Show conflict banner
            state.editorConflict = {
                serverContent: data.server_content,
                serverMtime: data.server_mtime,
            };
            showConflictBanner();
            showNotification('Conflict: file was modified by the agent', 'warning');
        } else {
            // Save succeeded
            state.editorBaseMtime = data.mtime;
            state.editorDirty = false;
            state.canvasViewerRaw = content;
            updateDirtyIndicator();
            showNotification('File saved', 'success');
            // Refresh file tree to show updated size/time
            if (state.canvasWorkspacePath) setTimeout(refreshCanvas, 300);
        }
    } catch (e) {
        console.error('Save failed:', e);
        showNotification('Failed to save file', 'error');
    } finally {
        if (saveBtn) saveBtn.classList.remove('saving');
    }
}

// Show the conflict banner
function showConflictBanner() {
    const banner = document.getElementById('editorConflictBanner');
    if (banner) banner.style.display = 'flex';
}

// Hide the conflict banner
function hideConflictBanner() {
    const banner = document.getElementById('editorConflictBanner');
    if (banner) banner.style.display = 'none';
}

// Conflict resolution: keep the user's version (force save)
async function editorKeepMine() {
    if (!state.canvasViewerFile || !state.editorInstance || !state.editorConflict) return;
    // Update base_mtime to server's latest so the save won't conflict again
    state.editorBaseMtime = state.editorConflict.serverMtime;
    state.editorConflict = null;
    hideConflictBanner();
    await editorSave();
}

// Conflict resolution: accept the AI's version
function editorAcceptTheirs() {
    if (!state.editorConflict) return;
    const serverContent = state.editorConflict.serverContent;
    state.editorBaseMtime = state.editorConflict.serverMtime;
    state.editorConflict = null;
    state.editorDirty = false;
    hideConflictBanner();

    // Update CodeMirror content
    if (state.editorInstance) {
        const {EditorState} = window.CM;
        state.editorInstance.dispatch({
            changes: {
                from: 0,
                to: state.editorInstance.state.doc.length,
                insert: serverContent,
            },
        });
        state.editorDirty = false;
        updateDirtyIndicator();
    }
    state.canvasViewerRaw = serverContent;
    showNotification('Loaded AI version', 'success');
}

// Handle file_changed WebSocket event
function handleFileChanged(data) {
    // If the user is currently viewing/editing this file and it was changed by the agent
    if (data.by === 'agent' && state.canvasViewerFile === data.path) {
        if (state.editorMode === 'edit' && state.editorInstance) {
            // User is editing — fetch the server version and show conflict
            fetch(`/workspace/content?path=${encodeURIComponent(data.path)}`)
                .then(r => r.json())
                .then(fileData => {
                    state.editorConflict = {
                        serverContent: fileData.content || '',
                        serverMtime: fileData.modified,
                    };
                    showConflictBanner();
                    showNotification('File modified by AI agent', 'warning');
                })
                .catch(e => console.error('Failed to fetch updated file:', e));
        } else {
            // User is in view mode — auto-reload
            openFileInViewer(data.path);
        }
    }

    // Auto-refresh file tree
    if (state.canvasWorkspacePath) {
        setTimeout(refreshCanvas, 300);
    }
}

// Switch between canvas tabs
function switchCanvasTab(tabName) {
    document.querySelectorAll('.canvas-tab').forEach(t => t.classList.toggle('active', t.dataset.tab === tabName));
    document.querySelectorAll('.canvas-tab-content').forEach(c => c.classList.remove('active'));
    const target = document.getElementById('canvas' + tabName.charAt(0).toUpperCase() + tabName.slice(1) + 'Tab');
    if (target) target.classList.add('active');
}

// Compute the longest common directory prefix of two FILE_BASE_PATH-relative
// paths. Used to hoist Canvas to a parent that contains both the currently
// open dir and a newly written file, so a single batch task that scatters
// writes across `sessions/<id>/` and `deliverables/` ends up viewing the
// common ancestor (e.g. the workspace root) instead of a scratch subdir.
function commonPathPrefix(a, b) {
    if (!a) return b || '';
    if (!b) return a || '';
    const partsA = a.split('/').filter(Boolean);
    const partsB = b.split('/').filter(Boolean);
    const out = [];
    for (let i = 0; i < Math.min(partsA.length, partsB.length); i++) {
        if (partsA[i] === partsB[i]) out.push(partsA[i]);
        else break;
    }
    return out.join('/');
}

// Auto-detect workspace from tool calls and skill activations
async function detectWorkspace(toolName, toolInput) {
    if (!toolInput) return;
    const input = typeof toolInput === 'string' ? toolInput : JSON.stringify(toolInput);

    // Authoritative signal: the agent's own set_current_workspace tool call.
    // Always override whatever Canvas guessed earlier from a write_file path.
    if (toolName === 'set_current_workspace') {
        let wsPath = null;
        try {
            const parsed = typeof toolInput === 'object' ? toolInput : JSON.parse(toolInput);
            wsPath = parsed.path || parsed.workspace || parsed.directory || null;
        } catch (_) {
            const m = input.match(/"path"\s*:\s*"([^"]+)"/);
            if (m) wsPath = m[1];
        }
        if (wsPath) {
            try {
                const resp = await fetch(`/workspace/resolve?path=${encodeURIComponent(wsPath)}`);
                if (resp.ok) {
                    const result = await resp.json();
                    if (result.accessible && result.exists && result.is_dir && result.relative
                        && result.relative !== state.canvasWorkspacePath) {
                        openCanvas(result.relative);
                    }
                }
            } catch (e) {
                console.warn('Canvas: set_current_workspace resolve failed', e);
            }
        }
        return;
    }

    // Detect workspace from known skill workspace paths (research/*/workspace pattern)
    const wsMatch = input.match(/research\/([^/"]+)\/workspace/);
    if (wsMatch) {
        const wsPath = `research/${wsMatch[1]}/workspace`;
        if (wsPath !== state.canvasWorkspacePath) {
            openCanvas(wsPath);
        }
        return;
    }

    // Detect workspace from activate_skill for deep-research or auto-research
    if (toolName === 'activate_skill') {
        const skillMatch = input.match(/"skill_name"\s*:\s*"(deep-research|auto-research)"/);
        if (skillMatch && !state.canvasWorkspacePath) {
            const lastUserMsg = state.messages.filter(m => m.role === 'user').pop();
            const taskText = lastUserMsg ? lastUserMsg.content : '';
            const dirMatch = taskText.match(/workspace[:\s]*["']?([a-zA-Z0-9_-]+)["']?/i)
                          || taskText.match(/dir[:\s]*["']?([a-zA-Z0-9_-]+)["']?/i);
            if (dirMatch) {
                const wsPath = `research/${dirMatch[1]}/workspace`;
                openCanvas(wsPath);
            }
        }
        return;
    }

    // For write_file / mkdir: if no workspace is set yet, resolve the path via
    // the server and open Canvas automatically at the parent directory. If a
    // workspace IS already set and the new write lands outside it, hoist
    // Canvas to the common ancestor so users see both the scratch scripts
    // and the deliverables in one place.
    const isWriteOp = toolName === 'write_file' || toolName === 'mkdir' || toolName === 'create_file';
    if (isWriteOp) {
        // Extract the path value from the tool input JSON
        let filePath = null;
        try {
            const parsed = typeof toolInput === 'object' ? toolInput : JSON.parse(toolInput);
            filePath = parsed.path || parsed.file_path || parsed.dir || parsed.directory || null;
        } catch (_) {
            // Fallback: grab the first quoted path-looking string
            const m = input.match(/"([^"]*\/[^"]+)"/);
            if (m) filePath = m[1];
        }

        if (filePath) {
            try {
                const resp = await fetch(`/workspace/resolve?path=${encodeURIComponent(filePath)}`);
                if (resp.ok) {
                    const result = await resp.json();
                    if (!(result.accessible && result.exists && result.relative)) return;
                    // Parent directory of the file (or the dir itself for mkdir).
                    const parentRel = result.is_dir
                        ? result.relative
                        : result.relative.split('/').slice(0, -1).join('/');
                    if (!state.canvasWorkspacePath) {
                        if (result.is_dir) openCanvas(result.relative);
                        else if (parentRel) openCanvas(parentRel);
                    } else {
                        // Already have a Canvas root; check whether this write
                        // is inside it. If not, hoist to the common ancestor.
                        const cur = state.canvasWorkspacePath;
                        const isInside = (parentRel + '/').startsWith(cur + '/') || parentRel === cur;
                        if (!isInside) {
                            const ancestor = commonPathPrefix(cur, parentRel);
                            // Refuse to hoist to FILE_BASE_PATH itself (empty string)
                            // — that would expose the whole shared dir.
                            if (ancestor && ancestor !== cur) {
                                openCanvas(ancestor);
                            } else if (!ancestor) {
                                // Cur and new write share no prefix; do not silently
                                // collapse Canvas to root. Refresh only.
                                setTimeout(refreshCanvas, 500);
                            }
                        }
                    }
                }
            } catch (e) {
                console.warn('Canvas auto-detect: resolve failed', e);
            }
        }
        return;
    }

    // Auto-refresh file tree on write_file when workspace is already open
    if (toolName === 'write_file' && state.canvasWorkspacePath) {
        setTimeout(refreshCanvas, 500);
    }
}

// Render markdown for the file viewer
function renderCanvasMarkdown(content) {
    if (!content) return '';
    let html = escapeHtml(content);
    html = html.replace(/```(\w*)\n([\s\S]*?)```/g, '<pre><code>$2</code></pre>');
    html = html.replace(/^#### (.+)$/gm, '<h4>$1</h4>');
    html = html.replace(/^### (.+)$/gm, '<h3>$1</h3>');
    html = html.replace(/^## (.+)$/gm, '<h2>$1</h2>');
    html = html.replace(/^# (.+)$/gm, '<h1>$1</h1>');
    html = html.replace(/^---$/gm, '<hr>');
    html = html.replace(/^&gt; (.+)$/gm, '<blockquote>$1</blockquote>');
    html = html.replace(/!\[([^\]]*)\]\(([^)]+)\)/g, function(m, alt, url) {
        let u = url.replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');
        return `<img src="${fixImageUrl(u)}" alt="${alt}">`;
    });
    html = html.replace(/\[([^\]]+)\]\(([^)]+)\)/g, function(m, text, url) {
        let u = url.replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');
        u = normalizeInternalUrl(u);
        return `<a href="${u}" target="_blank" rel="noopener noreferrer">${text}</a>`;
    });
    html = html.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    html = html.replace(/\*([^*]+)\*/g, '<em>$1</em>');
    html = html.replace(/`([^`]+)`/g, '<code>$1</code>');
    html = html.replace(/(^- .+$\n?)+/gm, function(block) {
        return '<ul>' + block.trim().split('\n').map(l => '<li>' + l.replace(/^- /, '') + '</li>').join('') + '</ul>';
    });
    html = html.replace(/(^\d+\. .+$\n?)+/gm, function(block) {
        return '<ol>' + block.trim().split('\n').map(l => '<li>' + l.replace(/^\d+\. /, '') + '</li>').join('') + '</ol>';
    });
    html = html.replace(/\n/g, '<br>');
    return html;
}

// Handle action button click. During an active task, empty input means
// interrupt; non-empty input means send live steering guidance.
function handleActionClick() {
    const hasText = !!messageInput.value.trim();
    if (state.isStreaming && !state.waitingForHumanInput && !hasText) {
        abortTask();
    } else {
        sendMessage();
    }
}

// Set action button to send state (green, send icon)
function setActionButtonSend() {
    console.log('Setting action button to SEND state');
    actionBtn.dataset.state = 'send';
    actionBtn.title = 'Send message';
    actionBtn.disabled = false;
    if (inputHint) {
        inputHint.innerHTML = '<kbd>Enter</kbd> to send · <kbd>Shift</kbd>/<kbd>Option</kbd> + <kbd>Enter</kbd> for newline';
    }
    state.isStreaming = false;
}

// Set active-task state. The visible button is adaptive: interrupt when the
// input is empty, send when the user has typed steering guidance.
function setActionButtonStop() {
    console.log('Setting action button to ACTIVE state');
    state.isStreaming = true;
    if (!state.waitingForHumanInput) {
        messageInput.placeholder = 'Add guidance while Copanion works... (Enter to steer; Shift/Option+Enter for newline)';
    }
    updateActionButtonForInput();
}

// Set action button to stopping state (gray, stop icon, disabled)
function setActionButtonStopping() {
    console.log('Setting action button to STOPPING state');
    actionBtn.dataset.state = 'stopping';
    actionBtn.disabled = true;
    actionBtn.title = 'Stopping...';
    if (inputHint) {
        inputHint.textContent = 'Stopping at the next safe checkpoint...';
    }
}

// Abort current task
function abortTask() {
    if (!state.isStreaming) return;
    
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.ws.send(JSON.stringify({ type: 'abort' }));
        setActionButtonStopping();
        updateStepsStatus('running', 'Stopping...');
        addStepItem('status', '🛑', 'Stopping', 'Sending stop signal...');
    }
}

// Auto-resize textarea based on content
function autoResizeTextarea() {
    messageInput.style.height = 'auto';
    messageInput.style.height = Math.min(messageInput.scrollHeight, 200) + 'px';
    updateActionButtonForInput();
}

function updateActionButtonForInput() {
    if (!actionBtn) return;
    if (!state.isStreaming || state.waitingForHumanInput) {
        actionBtn.dataset.state = 'send';
        actionBtn.title = 'Send message';
        actionBtn.disabled = false;
        if (inputHint) {
            inputHint.innerHTML = '<kbd>Enter</kbd> to send · <kbd>Shift</kbd>/<kbd>Option</kbd> + <kbd>Enter</kbd> for newline';
        }
        return;
    }
    const hasText = !!messageInput.value.trim();
    if (hasText) {
        actionBtn.dataset.state = 'send';
        actionBtn.title = 'Send steering guidance';
        actionBtn.disabled = false;
        if (inputHint) {
            inputHint.innerHTML = '<kbd>Enter</kbd> to steer · <kbd>Shift</kbd>/<kbd>Option</kbd> + <kbd>Enter</kbd> for newline';
        }
    } else {
        actionBtn.dataset.state = 'stop';
        actionBtn.title = 'Interrupt current task';
        actionBtn.disabled = false;
        if (inputHint) {
            inputHint.textContent = 'Type to steer, or press the square to interrupt';
        }
    }
}

// Fill the chat input with a preset prompt when a capability card is clicked
function fillPrompt(type) {
    const prompts = {
        'general-chat': 'Please tell me a joke',
        'web-search': 'browse this page: https://news.google.com/home?hl=en-US&gl=US&ceid=US:en\nclick the tab "Business" and take a screenshot of its content',
        'schedule-task': 'Check the recent top 10 AI news and send me the report at every 8 am',
        'auto-research': '/auto_research LLM Reasoning: Recursive Formal Verification\nThe Concept: LLMs often suffer from "hallucinated logic"—they sound correct but fail on the final step.\nResearch Idea: Bridging System 1 (Intuition) and System 2 (Logic) via Real-time Formal Mapping.',
        'image-generation': `Can you draw an image with this prompt and show me the figure?

"A 2x2 grid photo collage. 1. A top-down view of a steaming cup of coffee next to a notebook. 2. A close-up of a person's hand writing with a pen in the notebook. 3. A wide shot of the person sitting in a cozy cafe. 4. A portrait of the person smiling at the camera. All images are high-resolution, consistent in color palette (warm tones), and follow a professional, minimalist style."`,
    };
    const text = prompts[type];
    if (text) {
        messageInput.value = text;
        messageInput.focus();
        autoResizeTextarea();
    }
}

// Check server status
async function checkServerStatus() {
    try {
        const response = await fetch('/health');
        const data = await response.json();

        statusDot.classList.remove('disconnected');
        statusDot.classList.add('connected');
        statusText.textContent = 'Connected';
        toolsCount.textContent = data.tools_count || 0;
    } catch (error) {
        statusDot.classList.remove('connected');
        statusDot.classList.add('disconnected');
        statusText.textContent = 'Disconnected';
        toolsCount.textContent = '-';
    }
}

// WebSocket connection
function connectWebSocket() {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${protocol}//${window.location.host}/ws`;

    // Detach handlers from any previous socket before assigning the
    // new one. Without this, the OLD socket's `onclose` will fire
    // shortly after we replace `state.ws`, then re-run
    // `showDisconnectedBanner()` and schedule its own reconnect on top
    // of the one we just started — making manual reattach look like a
    // no-op (button label "Reattaching…" gets overwritten by
    // "Reattach in 10s" and a phantom backoff replaces our fresh
    // socket). Treat the old socket as dead the moment we move on.
    if (state.ws) {
        try {
            state.ws.onopen = null;
            state.ws.onclose = null;
            state.ws.onerror = null;
            state.ws.onmessage = null;
            const rs = state.ws.readyState;
            if (rs === WebSocket.OPEN || rs === WebSocket.CONNECTING) {
                state.ws.close();
            }
        } catch (_) {}
    }

    let ws;
    try {
        ws = new WebSocket(wsUrl);
    } catch (e) {
        console.error('WebSocket constructor threw:', e);
        // Surface the failure on the banner so the user sees their
        // click registered (otherwise the page looks frozen).
        state.wsReattachInFlight = false;
        state.wsReattachFailures += 1;
        markReattachFailed();
        return;
    }
    state.ws = ws;

    ws.onopen = () => {
        if (ws !== state.ws) {
            // A newer connect attempt has already replaced us; drop
            // this one quietly so we don't accidentally drive UI on
            // behalf of a socket the rest of the app no longer knows
            // about.
            try { ws.close(); } catch (_) {}
            return;
        }
        console.log('WebSocket connected');
        state.wsReconnectAttempts = 0;
        state.wsReattachInFlight = false;
        state.wsReattachFailures = 0;
        // Cancel any still-pending exponential-backoff reconnect so it
        // doesn't fire on top of this fresh socket and replace it with
        // a duplicate that immediately closes the one we just opened.
        if (state.wsReconnectTimer) {
            clearTimeout(state.wsReconnectTimer);
            state.wsReconnectTimer = null;
        }
        startWsHeartbeat();
        checkServerStatus();
        hideDisconnectedBanner();
        // Re-attach to any in-flight task for this browser session. The
        // server replies with `{type:"subscribed", active, replay_count}`
        // and (if active) replays buffered events with `replayed:true`.
        sendSubscribe();

        // Send a ping every 5 minutes to keep the worker alive while the page is open
        if (state.wsPingInterval) clearInterval(state.wsPingInterval);
        state.wsPingInterval = setInterval(() => {
            if (state.ws && state.ws.readyState === WebSocket.OPEN) {
                state.ws.send(JSON.stringify({ type: 'ping' }));
            }
        }, 5 * 60 * 1000);
    };

    ws.onclose = () => {
        if (ws !== state.ws) {
            // We were already replaced; let the active socket drive UI.
            return;
        }
        console.log('WebSocket disconnected');
        if (state.wsPingInterval) { clearInterval(state.wsPingInterval); state.wsPingInterval = null; }
        statusDot.classList.remove('connected');
        statusDot.classList.add('disconnected');
        statusText.textContent = 'Disconnected';
        stopWsHeartbeat();

        // A reattach attempt that closed without ever opening is a
        // failure — bump the failure counter so the banner shows the
        // user that their click WAS received but the connection
        // didn't take. Without this the button silently resets to
        // "Reattach in 10s" and looks identical to no-op.
        const wasReattaching = state.wsReattachInFlight;
        state.wsReattachInFlight = false;
        if (wasReattaching) {
            state.wsReattachFailures += 1;
        }

        // The steps panel may be frozen on a stale label like "Resuming…"
        // because the very last thing the WS did before dying was tell
        // the panel that the agent was working on something. Without
        // this clear, that label stays on screen forever — the user
        // sees a spinner that goes nowhere even though the agent may
        // be running fine server-side. Replace it with an honest status
        // and surface a banner with a manual reattach affordance.
        if (state.isStreaming || stepsStatus.textContent === 'Resuming…'
                || stepsStatus.textContent === 'Resuming...') {
            updateStepsStatus('idle', 'Disconnected');
        }
        showDisconnectedBanner();
        if (wasReattaching) {
            markReattachFailed();
        }

        // Attempt to reconnect with exponential backoff (1s, 2s, 4s, 8s,
        // ... capped at 30s). Many users sleep their laptop and resume
        // hours later — keep retrying for a long time so the page just
        // works on wake without a manual refresh.
        if (state.wsReconnectAttempts < state.maxReconnectAttempts) {
            state.wsReconnectAttempts++;
            const delay = Math.min(
                1000 * Math.pow(2, state.wsReconnectAttempts - 1),
                30000
            );
            // Track the pending timer so a manual or countdown-driven
            // reattach can cancel it — otherwise both fire and the
            // second one orphans/replaces the first WebSocket, making
            // the manual click appear to do nothing.
            if (state.wsReconnectTimer) clearTimeout(state.wsReconnectTimer);
            state.wsReconnectTimer = setTimeout(() => {
                state.wsReconnectTimer = null;
                connectWebSocket();
            }, delay);
        }
    };

    ws.onerror = (error) => {
        console.error('WebSocket error:', error);
    };

    ws.onmessage = (event) => {
        const data = JSON.parse(event.data);
        if (data && data.type === 'pong') {
            // Heartbeat reply — nothing to render
            return;
        }
        console.log('WebSocket message received:', data.type, data);
        handleWebSocketMessage(data);
    };
}

// Start a periodic ping so silently-dropped sockets (proxy idle timeout,
// laptop sleep) are detected fast and the onclose handler can trigger a
// reconnect rather than waiting for the next user action to discover
// that the socket is dead.
function startWsHeartbeat() {
    stopWsHeartbeat();
    state.wsHeartbeatTimer = setInterval(() => {
        if (state.ws && state.ws.readyState === WebSocket.OPEN) {
            try {
                state.ws.send(JSON.stringify({ type: 'ping' }));
            } catch (e) {
                console.warn('Heartbeat send failed, forcing reconnect:', e);
                try { state.ws.close(); } catch (_) {}
            }
        }
    }, state.wsHeartbeatIntervalMs);
}

function stopWsHeartbeat() {
    if (state.wsHeartbeatTimer) {
        clearInterval(state.wsHeartbeatTimer);
        state.wsHeartbeatTimer = null;
    }
}

// ==================== Disconnected Banner ====================
//
// Shown when the WebSocket drops. Tells the user the agent is still
// running server-side and offers a manual "Reattach" button so they
// don't have to wait out the exponential backoff (which can be up to
// 30s per attempt).
function _ensureDisconnectedBanner() {
    let banner = document.getElementById('wsDisconnectedBanner');
    if (banner) return banner;
    banner = document.createElement('div');
    banner.id = 'wsDisconnectedBanner';
    banner.className = 'ws-disconnected-banner';
    banner.style.display = 'none';
    banner.innerHTML = `
        <span class="ws-banner-icon">\u26a0\ufe0f</span>
        <span class="ws-banner-text" id="wsBannerText">Disconnected from server. Your task may still be running \u2014 it will
        reattach automatically when the connection is restored.</span>
        <button class="ws-banner-btn" id="wsReattachBtn" type="button">Reattach now</button>
    `;
    const header = document.querySelector('.chat-header');
    if (header && header.parentNode) {
        header.parentNode.insertBefore(banner, header.nextSibling);
    } else {
        document.body.insertBefore(banner, document.body.firstChild);
    }
    // Note: the click listener is installed once at module load via
    // document-level delegation below, so it survives any future DOM
    // rebuilds of the banner (which `_ensureDisconnectedBanner` does
    // not normally trigger, but defence in depth).
    return banner;
}

// Document-level click delegation for the reattach button. Installed
// once and survives the banner being removed/recreated. This is the
// safety net for the "button does nothing" symptom — even if the
// button's inline listener is somehow detached, the delegate still
// fires reattachWebSocket().
document.addEventListener('click', (ev) => {
    const target = ev.target;
    if (target && target.id === 'wsReattachBtn') {
        ev.preventDefault();
        reattachWebSocket();
    }
});

// How long the visible countdown runs after the tab comes back to the
// foreground (or the network comes back online). 10s is long enough
// that the user can hit "Reattach now" or just read the banner before
// it auto-fires, but short enough that they don't have to wait out the
// exponential-backoff schedule (which can be 30s per attempt).
const REATTACH_COUNTDOWN_SECONDS = 10;

function showDisconnectedBanner() {
    const banner = _ensureDisconnectedBanner();
    banner.style.display = 'flex';
    // Don't restart the countdown while a manual / auto reattach is
    // still in flight — otherwise the OLD socket's onclose (which
    // fires AFTER we already kicked off a fresh connect) immediately
    // overwrites "Reattaching…" with "Reattach in 10s" and the
    // click looks like a no-op.
    if (state.wsReattachInFlight) {
        return;
    }
    // If the tab is already in the foreground when the WS drops, start
    // the visible countdown right away. If it's hidden (laptop sleep,
    // background tab) we wait for visibilitychange/online to fire so
    // the user actually sees the countdown when they return.
    if (document.visibilityState === 'visible'
            && navigator.onLine !== false
            && !state.reattachCountdownTimer) {
        startReattachCountdown(REATTACH_COUNTDOWN_SECONDS);
    } else {
        resetReattachButtonLabel();
    }
}

function hideDisconnectedBanner() {
    clearReattachCountdown();
    resetReattachButtonLabel();
    const banner = document.getElementById('wsDisconnectedBanner');
    if (banner) banner.style.display = 'none';
}

function startReattachCountdown(seconds) {
    clearReattachCountdown();
    state.reattachSecondsLeft = seconds;
    updateReattachButtonCountdown();
    state.reattachCountdownTimer = setInterval(() => {
        state.reattachSecondsLeft -= 1;
        if (state.reattachSecondsLeft <= 0) {
            clearReattachCountdown();
            reattachWebSocket();
        } else {
            updateReattachButtonCountdown();
        }
    }, 1000);
}

function clearReattachCountdown() {
    if (state.reattachCountdownTimer) {
        clearInterval(state.reattachCountdownTimer);
        state.reattachCountdownTimer = null;
    }
    state.reattachSecondsLeft = 0;
}

function updateReattachButtonCountdown() {
    const btn = document.getElementById('wsReattachBtn');
    if (!btn) return;
    btn.disabled = false;
    btn.textContent = `Reattach in ${state.reattachSecondsLeft}s`;
    _refreshBannerTextForFailures();
}

function resetReattachButtonLabel() {
    const btn = document.getElementById('wsReattachBtn');
    if (!btn) return;
    btn.disabled = false;
    btn.textContent = state.wsReattachFailures > 0
        ? 'Retry now'
        : 'Reattach now';
    _refreshBannerTextForFailures();
}

// Surface "tried N times, still failing" in the banner text so the user
// knows their click WAS received even when each attempt also fails to
// open (expired auth, server down, etc.). Without this the button text
// silently flips back to "Reattach in 10s" and the whole interaction
// looks indistinguishable from "click did nothing".
function _refreshBannerTextForFailures() {
    const text = document.getElementById('wsBannerText');
    if (!text) return;
    if (state.wsReattachFailures > 0) {
        text.textContent =
            `Disconnected from server. Reattach attempt failed `
            + `(${state.wsReattachFailures} ${state.wsReattachFailures === 1 ? 'try' : 'tries'}). `
            + `The page will keep retrying — click Retry now to try again immediately, `
            + `or reload the page if this persists.`;
    } else {
        text.textContent =
            `Disconnected from server. Your task may still be running \u2014 it will `
            + `reattach automatically when the connection is restored.`;
    }
}

// Called by the WS onclose handler when a reattach attempt closed
// without ever opening. Shows the failure state on the button so the
// user sees something changed even though the new socket also died.
function markReattachFailed() {
    const btn = document.getElementById('wsReattachBtn');
    if (btn) {
        btn.disabled = false;
        btn.textContent = 'Retry now';
    }
    _refreshBannerTextForFailures();
}

// When the user returns to the tab (or the network comes back online)
// while the disconnected banner is showing, start the visible countdown
// so they get clear feedback that a reconnect is about to happen.
function _maybeStartCountdownOnWake() {
    const banner = document.getElementById('wsDisconnectedBanner');
    if (!banner || banner.style.display === 'none') return;
    if (document.visibilityState !== 'visible') return;
    if (navigator.onLine === false) return;
    if (state.reattachCountdownTimer) return;
    startReattachCountdown(REATTACH_COUNTDOWN_SECONDS);
}
document.addEventListener('visibilitychange', _maybeStartCountdownOnWake);
window.addEventListener('online', _maybeStartCountdownOnWake);
window.addEventListener('focus', _maybeStartCountdownOnWake);

// Manual reattach: short-circuit the exponential backoff and try right
// now. The actual socket-replacement / handler-detach logic lives in
// connectWebSocket() so manual and automatic reattaches go through the
// same well-tested path.
function reattachWebSocket() {
    console.log('Manual WS reattach requested');
    clearReattachCountdown();
    // Cancel any still-pending exponential-backoff reconnect — if we
    // don't, it will fire on top of this attempt and the two sockets
    // will race, with the loser's onclose dragging the surviving one
    // back into the disconnected state. This is the root cause of the
    // "clicking Reattach now does nothing" symptom users reported.
    if (state.wsReconnectTimer) {
        clearTimeout(state.wsReconnectTimer);
        state.wsReconnectTimer = null;
    }
    state.wsReconnectAttempts = 0;
    // Flag the in-flight reattach so the OLD socket's onclose (which
    // we detached in connectWebSocket but might still race on some
    // browsers) and the new socket's onclose can distinguish "user
    // clicked → failure" from a regular drop. The flag also tells
    // showDisconnectedBanner not to restart the visible countdown
    // while we're mid-attempt.
    state.wsReattachInFlight = true;
    // Immediate visual feedback so the user knows the click registered
    // even if the actual socket open takes a moment. The detached old
    // socket's onclose can no longer overwrite this label (we null its
    // handlers inside connectWebSocket before allocating the new one).
    const btn = document.getElementById('wsReattachBtn');
    if (btn) {
        btn.textContent = 'Reattaching\u2026';
        btn.disabled = true;
    }
    connectWebSocket();
}

// Handle WebSocket messages
function handleWebSocketMessage(data) {
    console.log('handleWebSocketMessage called with type:', data.type);
    if (isSessionDeleted(data.session_id)) return;

    // Drop events from a session this client is no longer watching. The
    // server tags every broadcast with its session_id; this is the
    // client-side guard against (1) events still in-flight from an old
    // subscription right after the user switches conversation tabs, and
    // (2) any other accidental cross-session leakage. Events without a
    // session_id (status, ack, file_changed, etc.) pass through.
    if (data && data.session_id && state.sessionId
            && data.session_id !== state.sessionId
            && data.type !== 'subscribed') {
        console.log(
            `Dropping event for session ${data.session_id} ` +
            `(active session is ${state.sessionId})`
        );
        return;
    }

    // Persist the highest seq we've processed for this session so a future
    // re-subscribe (tab switch, refresh) tells the server not to replay
    // events we have already rendered. Done BEFORE dispatch so even an
    // event handler that throws still records progress.
    if (data && typeof data.seq === 'number' && data.session_id) {
        bumpLastSeenSeq(data.session_id, data.seq, data.stream_id);
    }

    switch (data.type) {
        case 'subscribed': {
            rememberSeenStream(data.session_id, data.stream_id);
            // Server's reply to our `subscribe` message. Replayed events
            // (with `replayed:true`) follow immediately if there's
            // anything pending. Reset the steps panel so the replay
            // rebuilds it cleanly — without this, replayed events would
            // pile up next to whatever stale UI was on screen at switch
            // time, and the "history" placeholder set by loadConversation
            // could mask the rendering of a still-streaming task or a
            // recently-completed task whose response the user hasn't
            // seen yet (the case of: send a question, switch tabs fast,
            // switch back).
            const active = !!data.active;
            const count = data.replay_count || 0;
            console.log(`Subscribed to session ${data.session_id} — active=${active}, replay=${count}`);
            // Start fresh: any replayed plan_update events rebuild the live
            // plan; without this a stale plan could leak across session tabs.
            const snapshot = data.status_snapshot || {};
            state.currentPlan = null;
            state.currentTurnStep = null;
            state.subagentProgress.clear();
            state.subagentProgressTruncated = false;

            // Action-button state ALWAYS follows the server's `active`
            // flag, regardless of replay count. Otherwise: switch back
            // to a still-running tab whose client already has every
            // event (count=0) leaves the button stuck on green "Send"
            // even though a task is running — clicking it does nothing
            // because the server-side session is already busy.
            if (active) {
                state.isStreaming = true;
                setActionButtonStop();
                updateStepsStatus('running', 'Running');
            } else {
                const hadRunningStatus = !!stepsStatus.querySelector('.status-running');
                const currentStatusText = (stepsStatus.textContent || '').trim();
                state.isStreaming = false;
                state.waitingForHumanInput = false;
                messageInput.placeholder = 'Type your message... (Enter to send; Shift/Option+Enter for newline)';
                removeEmptyStreamingStatusBubble();
                setActionButtonSend();
                if (count > 0 || hadRunningStatus
                        || currentStatusText === 'Disconnected'
                        || currentStatusText === 'Reconnecting') {
                    updateStepsStatus('idle', count > 0 ? 'Loading...' : 'Ready');
                }
            }

            if (count > 0) {
                clearStepsPanel();
                if (active) {
                    addStepItem('status', '🔄', 'Resumed',
                        `Re-attached to in-flight task (${count} step(s) replayed)`);
                } else {
                    addStepItem('status', '📥', 'Loading',
                        `Loading completed task result (${count} step(s) replayed)`);
                }
            } else if (active) {
                // No replay needed but task is live — let the user know
                // we are watching it (the steps panel was just blanked
                // by loadConversation).
                clearStepsPanel();
                addStepItem('status', '🔄', 'Resumed',
                    'Re-attached to in-flight task');
            }
            if (active) {
                state.currentPlan = snapshot.plan || null;
                state.subagentProgressTruncated = !!snapshot.subagents_truncated;
                for (const child of (snapshot.subagents || [])) {
                    updateSubagentProgress(child, false);
                }
                const activeChildren = [...state.subagentProgress.values()]
                    .filter(item => item.status === 'running').length;
                updateConversationStatus(turnStatus(
                    activeChildren > 0
                        ? `${activeChildren} subagent${activeChildren === 1 ? '' : 's'} active`
                        : 'Working…'
                ));
            }
            break;
        }
        case 'status':
            updateStepsStatus('running', data.message);
            addStepItem('status', '🚀', 'Starting', data.message);
            updateConversationStatus(data.message);
            break;

        case 'task_started': {
            // Server-side echo of the user's prompt, replayed on reconnect.
            // Lets a refreshed / new-device client rebuild the user bubble
            // when the original task was issued before the page loaded.
            // Skipped if we already have this message locally (live path,
            // where sendMessage() pushed the prompt before the WS round
            // trip — the common case).
            const taskText = data.task || '';
            if (!taskText) break;
            const lastUser = [...state.messages].reverse().find(m => m.role === 'user');
            if (lastUser && lastUser.content === taskText) break;
            // Remove the welcome card if still showing.
            const welcome = messagesContainer.querySelector('.welcome-message');
            if (welcome) welcome.remove();
            const ts = data.started_at
                ? new Date(data.started_at * 1000).toISOString()
                : new Date().toISOString();
            const msgEl = createMessageElement('user', taskText, false, ts);
            messagesContainer.appendChild(msgEl);
            state.messages.push({ role: 'user', content: taskText, timestamp: ts });
            // Persist the reconstructed conversation so it shows in the
            // history list even if the user never receives final_result.
            saveCurrentConversation();
            scrollToBottom();
            break;
        }

        case 'thinking':
            // Store thinking content and add to steps panel (truncated for display)
            state.lastThinkingContent = data.content;
            state.lastThinkingStepId = addThinkingStep(data.content);
            updateConversationStatus(turnStatus('Thinking…'));
            break;
            
        case 'tool_start':
            addStepItem('tool-start', '🔧', `Tool: ${data.tool_name}`, formatToolInput(data.tool_input), data.tool_name);
            updateConversationStatus(turnStatus(`Running ${data.tool_name}`));
            // Canvas: detect workspace (async — non-blocking)
            detectWorkspace(data.tool_name, data.tool_input).catch(e => console.warn('detectWorkspace error', e));
            break;

        case 'tool_result':
            updateToolResultStep(data.tool_name, data.output, data.success);
            updateConversationStatus(turnStatus(`${data.success === false ? 'Issue with' : 'Finished'} ${data.tool_name}`));
            // Canvas: handle open_canvas tool result
            if (data.tool_name === 'open_canvas' && data.success) {
                try {
                    const result = typeof data.output === 'string' ? JSON.parse(data.output) : data.output;
                    if (result && result.canvas_action === 'open' && result.path) {
                        openCanvas(result.path);
                    }
                } catch (e) {
                    console.warn('Canvas: failed to parse open_canvas result', e);
                }
            }
            // Canvas: refresh file tree on write_file
            if (data.tool_name === 'write_file' && state.canvasWorkspacePath) {
                setTimeout(refreshCanvas, 500);
            }
            break;

        case 'map_progress':
            // Live progress beacon from copanion_sdk's report_progress().
            // Find-or-create a single card keyed by `label` so 189
            // increments render as one updating bar, not 189 lines.
            renderMapProgress(data);
            break;

        case 'subagent_progress': {
            updateSubagentProgress(data);
            const activeChildren = [...state.subagentProgress.values()]
                .filter(item => item.status === 'running').length;
            updateConversationStatus(turnStatus(
                activeChildren > 0
                    ? `${activeChildren} subagent${activeChildren === 1 ? '' : 's'} active`
                    : 'Finalizing delegated work…'
            ));
            break;
        }
            
        case 'step_start':
            state.currentTurnStep = data.step;
            addStepItem('step', '🔄', `Step ${data.step}`, 'Processing...');
            updateConversationStatus(turnStatus('Working…'));
            break;
            
        case 'step_complete':
            // Update the last step item
            break;
            
        case 'final_result':
            finishPendingIaiWidgets();
            // Remove the last thinking step if it contains the same content as final result
            console.log('Received final_result event');
            removeLastThinkingIfDuplicate(data.content);
            finishAssistantMessage(data.content, data.steps, data.tool_calls);
            updateStepsStatus('idle', 'Completed');
            addStepItem('complete', '✅', 'Completed', `${data.steps} steps, ${data.tool_calls} tool calls`);
            state.currentTurnStep = null;
            state.currentPlan = null;
            state.subagentProgress.clear();
            state.subagentProgressTruncated = false;
            state.waitingForHumanInput = false;
            messageInput.placeholder = 'Type your message... (Enter to send; Shift/Option+Enter for newline)';
            setActionButtonSend();
            break;
            
        case 'aborted':
            finishPendingIaiWidgets();
            console.log('Received aborted event');
            finishAssistantMessage(data.message, data.step, data.tool_calls);
            updateStepsStatus('idle', 'Stopped');
            addStepItem('aborted', '🛑', 'Stopped',
                (data.step != null) ? `Task stopped at step ${data.step}` : 'Task stopped');
            state.currentTurnStep = null;
            state.currentPlan = null;
            state.subagentProgress.clear();
            state.subagentProgressTruncated = false;
            state.waitingForHumanInput = false;
            messageInput.placeholder = 'Type your message... (Enter to send; Shift/Option+Enter for newline)';
            setActionButtonSend();
            break;

        case 'abort_received':
            // Server acknowledged abort request, waiting for agent to stop
            addStepItem('status', '⏳', 'Stopping', data.message);
            break;

        case 'iai_widget':
            handleIaiWidget(data);
            break;

        case 'iai_widget_resolved':
            updateIaiWidget(data);
            break;

        case 'iai_widget_error':
            updateIaiWidget({...data, action: 'error'});
            break;

        case 'steer_received':
            addStepItem('status', '↪', 'Steer queued',
                (data.message || '').substring(0, 200));
            updateStepsStatus('running', 'Steer queued');
            break;

        case 'steer_applied':
            addStepItem('status', '↪', 'Steer applied',
                (data.message || `${data.count || 1} update(s)`).substring(0, 200));
            updateStepsStatus('running', 'Adapting...');
            break;

        case 'progress_action_received':
            updateProgressActionState(data);
            if (data.action === 'suggest') receiveReportSteering(data);
            break;

        case 'info':
            // Informational message from server
            addStepItem('status', 'ℹ️', 'Info', data.message);
            break;

        case 'scheduled_result':
            // Result delivered from a background scheduled task
            handleScheduledResult(data);
            break;

        case 'human_response':
            handleHumanResponse(data);
            break;

        case 'ask_human':
            // Agent is asking the user a question via ask_human tool
            handleAskHuman(data.question);
            break;

        case 'error':
            console.log('Received error event:', data.message);
            showError(data.message);
            updateStepsStatus('idle', 'Error');
            addStepItem('error', '❌', 'Error', data.message);
            state.currentTurnStep = null;
            state.currentPlan = null;
            state.subagentProgress.clear();
            state.subagentProgressTruncated = false;
            setActionButtonSend();
            break;

        case 'file_changed':
            handleFileChanged(data);
            break;

        case 'plan_update':
            // Live task plan (CLI-style). Render it in the on-going turn area.
            state.currentPlan = data.plan || null;
            renderInlinePlan();
            break;

        default:
            console.warn('Unhandled WebSocket message type:', data.type, data);
            break;
    }
    
    scrollToBottom();
    scrollStepsToBottom();
}

// Update steps panel status
function updateStepsStatus(status, message) {
    if (status === 'running') {
        stepsStatus.innerHTML = `<span class="status-running">${message}</span>`;
    } else {
        stepsStatus.innerHTML = `<span class="status-idle">${message || 'Idle'}</span>`;
    }
}

// Compose the inline turn-status label shown next to the spinner under the
// Copanion bubble (the "Step N" line). Mirrors the interactive-CLI status:
// the current step plus what the agent is doing right now.
function turnStatus(activity) {
    const n = state.currentTurnStep;
    if (n && activity) return `Step ${n} · ${activity}`;
    if (n) return `Step ${n}`;
    return activity || 'Working…';
}

// Add a thinking step - returns the step ID for later reference
function addThinkingStep(content) {
    // Clear empty state if present
    const emptyState = stepsContainer.querySelector('.steps-empty');
    if (emptyState) {
        emptyState.remove();
    }
    
    const stepId = ++state.currentStepId;
    const time = new Date().toLocaleTimeString();
    
    // Truncate thinking content for display (show preview only)
    const truncatedContent = truncateThinking(content, 800);
    
    const stepDiv = document.createElement('div');
    stepDiv.className = 'step-item thinking';
    stepDiv.dataset.stepId = stepId;
    
    stepDiv.innerHTML = `
        <div class="step-header">
            <span class="step-icon">💭</span>
            <span class="step-title">Thinking</span>
            <span class="step-time">${time}</span>
        </div>
        <div class="step-content">${formatStepContent(truncatedContent)}</div>
    `;
    
    stepsContainer.appendChild(stepDiv);
    scrollStepsToBottom();
    
    return stepId;
}

// Truncate thinking content for display
function truncateThinking(content, maxLength) {
    if (!content) return '';
    if (content.length <= maxLength) return content;
    return content.substring(0, maxLength) + '...';
}

// Remove the last thinking step if it duplicates the final result
function removeLastThinkingIfDuplicate(finalContent) {
    if (!state.lastThinkingStepId || !state.lastThinkingContent) return;
    
    // Check if the thinking content is similar to final content
    // (either exact match or thinking is a subset of final)
    const thinkingNormalized = state.lastThinkingContent.trim().toLowerCase();
    const finalNormalized = finalContent.trim().toLowerCase();
    
    // If they're similar enough, remove the thinking step
    if (thinkingNormalized === finalNormalized || 
        finalNormalized.includes(thinkingNormalized) ||
        thinkingNormalized.includes(finalNormalized) ||
        similarity(thinkingNormalized, finalNormalized) > 0.8) {
        
        const thinkingStep = stepsContainer.querySelector(`[data-step-id="${state.lastThinkingStepId}"]`);
        if (thinkingStep) {
            thinkingStep.remove();
        }
    }
    
    // Reset tracking
    state.lastThinkingStepId = null;
    state.lastThinkingContent = null;
}

// Simple similarity check (compare first N characters)
function similarity(str1, str2) {
    const len = Math.min(str1.length, str2.length, 100);
    if (len === 0) return 0;
    
    let matches = 0;
    for (let i = 0; i < len; i++) {
        if (str1[i] === str2[i]) matches++;
    }
    return matches / len;
}

// Add a step item to the steps panel
function addStepItem(type, icon, title, content, toolName = null) {
    // Clear empty state if present
    const emptyState = stepsContainer.querySelector('.steps-empty');
    if (emptyState) {
        emptyState.remove();
    }
    
    const stepId = ++state.currentStepId;
    const time = new Date().toLocaleTimeString();
    
    const stepDiv = document.createElement('div');
    stepDiv.className = `step-item ${type}`;
    stepDiv.dataset.stepId = stepId;
    if (toolName) {
        stepDiv.dataset.toolName = toolName;
    }
    
    stepDiv.innerHTML = `
        <div class="step-header">
            <span class="step-icon">${icon}</span>
            <span class="step-title">${title}</span>
            <span class="step-time">${time}</span>
        </div>
        <div class="step-content">${formatStepContent(content)}</div>
    `;
    
    stepsContainer.appendChild(stepDiv);
    scrollStepsToBottom();
}

// ---- Map progress card (driven by `map_progress` WS events from
// copanion_sdk.report_progress). One card per `label`; updates in place.
function renderMapProgress(data) {
    const label = String(data.label || 'progress');
    const progressKey = String(data.progress_id || label);
    const cardId = 'map-progress-' + progressKey.replace(/[^a-zA-Z0-9_-]/g, '_');
    let card = document.getElementById(cardId);
    const done = Number.isFinite(Number(data.done)) ? Number(data.done) : 0;
    const total = Number.isFinite(Number(data.total)) ? Number(data.total) : 0;
    const status = String(data.status || '').toLowerCase();
    const isTerminal = (
        (total > 0 && done >= total)
        || ['done', 'complete', 'completed', 'failed', 'finished',
            'cancelled', 'canceled'].includes(status)
    );
    if (isTerminal) {
        if (card) card.remove();
        return;
    }

    const emptyState = stepsContainer.querySelector('.steps-empty');
    if (emptyState) emptyState.remove();
    const time = new Date().toLocaleTimeString();
    if (!card) {
        card = document.createElement('div');
        card.id = cardId;
        card.className = 'step-item map-progress';
        card.innerHTML = `
            <div class="step-header">
                <span class="step-icon">⏳</span>
                <span class="step-title">${escapeHtml(label)}</span>
                <span class="step-time"></span>
            </div>
            <div class="step-content">
                <div class="map-progress-row">
                    <span class="map-progress-count" data-role="count">0 / 0</span>
                    <span class="map-progress-eta" data-role="eta"></span>
                </div>
                <div class="map-progress-bar"><div class="map-progress-fill" data-role="fill" style="width:0%"></div></div>
                <div class="map-progress-note" data-role="note" style="display:none; margin-top:4px; font-size:0.85em; opacity:0.75; font-family:monospace; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;"></div>
            </div>
        `;
        stepsContainer.appendChild(card);
    }
    // Re-appending an existing card moves it to the latest position while
    // preserving one card per label. This keeps active progress visible
    // even after later tool/action messages have arrived.
    stepsContainer.appendChild(card);

    const pct = total > 0 ? Math.min(100, Math.round((Math.min(done, total) / total) * 100)) : 0;
    const title = card.querySelector('.step-title');
    const fill = card.querySelector('[data-role="fill"]');
    const count = card.querySelector('[data-role="count"]');
    const eta = card.querySelector('[data-role="eta"]');
    const note = card.querySelector('[data-role="note"]');
    const icon = card.querySelector('.step-icon');
    const timeEl = card.querySelector('.step-time');
    if (title) title.textContent = label;
    if (timeEl) timeEl.textContent = time;
    if (fill) fill.style.width = `${pct}%`;
    if (count) count.textContent = `${done} / ${total} (${pct}%)`;
    if (eta) {
        if (data.eta_s && data.eta_s > 0) {
            eta.textContent = `· ETA ${formatEta(data.eta_s)}`;
        } else {
            eta.textContent = '';
        }
    }
    if (note) {
        const noteText = (data.note || '').toString().trim();
        if (noteText) {
            note.textContent = '↳ ' + noteText;
            note.style.display = '';
        } else {
            note.style.display = 'none';
        }
    }
    card.classList.remove('map-progress-done');
    if (icon) icon.textContent = '⏳';
    scrollStepsToBottom();
}

function formatEta(seconds) {
    seconds = Math.max(0, Math.round(seconds));
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = seconds % 60;
    if (h > 0) return `${h}h ${m}m`;
    if (m > 0) return `${m}m ${s}s`;
    return `${s}s`;
}

// Update tool result in steps panel
function updateToolResultStep(toolName, output, success) {
    // Find the last tool-start step with matching tool name
    const toolSteps = stepsContainer.querySelectorAll('.step-item.tool-start');
    
    for (let i = toolSteps.length - 1; i >= 0; i--) {
        const step = toolSteps[i];
        if (step.dataset.toolName === toolName) {
            // Add result step after this one
            const resultType = success ? 'tool-result' : 'tool-error';
            const icon = success ? '✓' : '✗';
            const title = success ? `${toolName} Result` : `${toolName} Failed`;
            
            const time = new Date().toLocaleTimeString();
            const resultDiv = document.createElement('div');
            resultDiv.className = `step-item ${resultType}`;
            
            // Check if the output contains a markdown image (e.g. screenshot results)
            const hasImage = output && /!\[[^\]]*\]\([^)]+\)/.test(output);
            let outputHtml;
            if (hasImage) {
                // Render images inline instead of as raw text in <pre>
                outputHtml = formatStepContent(output);
            } else {
                outputHtml = `<div class="tool-output"><pre>${truncateOutput(escapeHtml(output), 500)}</pre></div>`;
            }
            
            resultDiv.innerHTML = `
                <div class="step-header">
                    <span class="step-icon">${icon}</span>
                    <span class="step-title">${title}</span>
                    <span class="step-time">${time}</span>
                </div>
                <div class="step-content">
                    ${outputHtml}
                </div>
            `;
            
            step.after(resultDiv);
            break;
        }
    }
}

// Format tool input for display
function formatToolInput(toolInput) {
    if (!toolInput) return '';
    try {
        const inputStr = typeof toolInput === 'string' ? toolInput : JSON.stringify(toolInput, null, 2);
        return `<div class="tool-input"><pre>${escapeHtml(inputStr)}</pre></div>`;
    } catch {
        return '';
    }
}

function normalizeInternalUrl(url) {
    return url.replace(
        /^\/{2,}(?=download\?path=)/i,
        '/'
    );
}

function withInlineDownload(url) {
    const hashIndex = url.indexOf('#');
    const fragment = hashIndex >= 0 ? url.slice(hashIndex) : '';
    const base = hashIndex >= 0 ? url.slice(0, hashIndex) : url;
    const queryIndex = base.indexOf('?');
    const path = queryIndex >= 0 ? base.slice(0, queryIndex) : base;
    const params = new URLSearchParams(queryIndex >= 0 ? base.slice(queryIndex + 1) : '');
    params.set('inline', '1');
    return `${path}?${params.toString()}${fragment}`;
}

// Fix LLM-generated image URLs.
// LLMs often emit the disk path (sometimes prefixed with "sandbox:") instead of
// the web-accessible /agent-files/ URL.  This helper extracts the filename and
// rewrites the URL so the browser can actually load it.
function fixImageUrl(url) {
    // Strip leading "sandbox:" scheme if present
    let cleaned = normalizeInternalUrl(url.replace(/^sandbox:/, ''));
    // If it looks like a disk path to the tmp directory, extract the filename
    const tmpMatch = cleaned.match(/\/tmp\/([^/]+\.(?:png|jpg|jpeg|gif|webp|svg))$/i);
    if (tmpMatch) {
        return '/agent-files/' + tmpMatch[1];
    }
    // Preserve external protocol-relative URLs after internal routes have been
    // normalized to a single leading slash.
    if (/^\/\//.test(cleaned)) {
        return cleaned;
    }
    if (/^\/download\?/i.test(cleaned)) {
        return withInlineDownload(cleaned);
    }
    // Already a web-routed URL — pass through unchanged
    if (/^(?:https?:\/\/|\/agent-files\/|\/static\/|\/chat-static\/)/i.test(cleaned)) {
        return cleaned;
    }
    // Absolute filesystem paths (e.g. /home/..., /var/...) — serve via
    // the /download endpoint with inline display.
    if (/^\//.test(cleaned)
        && /\.(?:png|jpg|jpeg|gif|webp|svg|bmp)$/i.test(cleaned)) {
        return '/download?path=' + encodeURIComponent(cleaned) + '&inline=1';
    }
    // Relative paths (e.g. "deliverables/cafe_collage.png") — the /download
    // endpoint resolves these against FILE_BASE_PATH on the server side.
    if (!/^[a-zA-Z]+:/.test(cleaned)
        && /\.(?:png|jpg|jpeg|gif|webp|svg|bmp)$/i.test(cleaned)) {
        return '/download?path=' + encodeURIComponent(cleaned) + '&inline=1';
    }
    return url;
}

// Format step content
function formatStepContent(content) {
    if (!content) return '';
    if (content.startsWith('<')) return content; // Already HTML
    
    // Apply markdown formatting
    let formatted = escapeHtml(content);
    
    // Images - match ![alt](url) pattern
    formatted = formatted.replace(/!\[([^\]]*)\]\(([^)]+)\)/g, function(match, alt, url) {
        let unescapedUrl = url.replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');
        unescapedUrl = fixImageUrl(unescapedUrl);
        return `<img src="${unescapedUrl}" alt="${alt}" class="step-image" onclick="openImageModal('${unescapedUrl}')" title="Click to enlarge">`;
    });

    // Links - match [text](url) pattern (after images)
    formatted = formatted.replace(/\[([^\]]+)\]\(([^)]+)\)/g, function(match, text, url) {
        let unescapedUrl = url.replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');
        unescapedUrl = normalizeInternalUrl(unescapedUrl);
        return `<a href="${unescapedUrl}" target="_blank" rel="noopener noreferrer">${text}</a>`;
    });
    
    // Bold
    formatted = formatted.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    
    // Italic
    formatted = formatted.replace(/\*([^*]+)\*/g, '<em>$1</em>');
    
    // Inline code
    formatted = formatted.replace(/`([^`]+)`/g, '<code>$1</code>');
    
    // Line breaks
    formatted = formatted.replace(/\n/g, '<br>');
    
    return `<p>${formatted}</p>`;
}

// Escape HTML
function escapeHtml(text) {
    if (!text) return '';
    return text
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

function removeEmptyStreamingStatusBubble() {
    const assistantMsg = document.querySelector('.message.assistant.streaming');
    if (!assistantMsg) return;
    const contentDiv = assistantMsg.querySelector('.message-content');
    const hasContent = contentDiv && (contentDiv.textContent || '').trim();
    if (!hasContent && assistantMsg.querySelector('.streaming-status')) {
        assistantMsg.remove();
    }
}

// Update conversation panel status (streaming indicator)
function updateConversationStatus(status) {
    let assistantMsg = document.querySelector('.message.assistant.streaming');
    
    if (!assistantMsg) {
        assistantMsg = createMessageElement('assistant', '', true);
        messagesContainer.appendChild(assistantMsg);
        state.isStreaming = true;
    }
    
    const statusDiv = assistantMsg.querySelector('.streaming-status');
    if (statusDiv) {
        statusDiv.innerHTML = `
            <div class="streaming-indicator">
                <div class="streaming-dots">
                    <span></span>
                    <span></span>
                    <span></span>
                </div>
                <span>${status}</span>
            </div>
        `;
    }
    // Keep the live plan panel attached to the (possibly just-created) bubble.
    renderInlinePlan();
    // Keep the in-progress turn at the very bottom of the chat.
    keepStreamingTurnLast();
}

// Status icons mirror the interactive CLI plan rendering.
const PLAN_STATUS_ICONS = { todo: '○', doing: '▶', done: '✓', skipped: '–' };

function buildPlanHtml(plan) {
    const safePlan = plan || {};
    const steps = Array.isArray(safePlan.steps) ? safePlan.steps : [];
    const done = steps.filter(s => s.status === 'done' || s.status === 'skipped').length;
    const goal = safePlan.goal || 'Plan';
    const rows = steps.map(s => {
        const status = s.status || 'todo';
        const icon = PLAN_STATUS_ICONS[status] || '○';
        let desc = escapeHtml(String(s.description || ''));
        if (s.result) {
            desc += ` <span class="plan-result">→ ${escapeHtml(String(s.result))}</span>`;
        }
        return `<div class="plan-step plan-${status}">`
            + `<span class="plan-icon">${icon}</span>`
            + `<span class="plan-desc">${desc}</span></div>`;
    }).join('');
    const children = [...state.subagentProgress.values()].slice(-5);
    const hiddenChildren = Math.max(0, state.subagentProgress.size - children.length);
    const activeChildren = [...state.subagentProgress.values()]
        .filter(child => child.status === 'running').length;
    const childRows = children.map(child => {
        const status = ['running', 'completed', 'failed', 'stopped'].includes(child.status)
            ? child.status : 'running';
        const icon = status === 'completed' ? '✓' : (status === 'failed' ? '!' : (status === 'stopped' ? '–' : '↳'));
        let detail = escapeHtml(String(child.phase || 'working'));
        if (child.activity && child.activity !== child.phase) {
            detail += ` <span class="subagent-activity">· ${escapeHtml(String(child.activity))}</span>`;
        }
        if (Number.isInteger(child.completed) && Number.isInteger(child.total) && child.total > 0) {
            detail += ` <span class="subagent-count">· ${child.completed}/${child.total}</span>`;
        }
        return `<div class="turn-subagent subagent-${escapeHtml(status)}">`
            + `<span class="turn-subagent-icon">${icon}</span>`
            + `<span class="turn-subagent-label">${escapeHtml(String(child.label || child.childId))}</span>`
            + `<span class="turn-subagent-detail">${detail}</span></div>`;
    }).join('');
    const truncationNote = state.subagentProgressTruncated
        ? `<div class="turn-subagent-more">additional subagents omitted</div>`
        : '';
    const childBlock = children.length
        ? `<div class="turn-subagents"><div class="turn-subagents-head">`
            + `<span>Delegated work</span><span>${activeChildren} active</span></div>`
            + (hiddenChildren ? `<div class="turn-subagent-more">… ${hiddenChildren} other subagent(s)</div>` : '')
            + truncationNote + childRows + `</div>`
        : '';
    const planBlock = steps.length
        ? `<div class="turn-plan-head">`
            + `<span class="turn-plan-title">📋 ${escapeHtml(String(goal))}</span>`
            + `<span class="turn-plan-progress">${done}/${steps.length}</span></div>`
            + `<div class="turn-plan-steps">${rows}</div>`
        : '';
    return `${planBlock}${childBlock}`;
}

function updateSubagentProgress(data, render = true) {
    const childId = String(data.child_id || data.label || 'subagent');
    const record = {
        childId,
        label: String(data.label || childId).slice(0, 80),
        phase: String(data.phase || 'working').slice(0, 120),
        activity: String(data.activity || '').slice(0, 120),
        status: ['running', 'completed', 'failed', 'stopped'].includes(data.status)
            ? data.status : 'running',
        completed: Number.isInteger(data.completed) ? data.completed : null,
        total: Number.isInteger(data.total) ? data.total : null,
    };
    state.subagentProgress.delete(childId);
    state.subagentProgress.set(childId, record);
    while (state.subagentProgress.size > 32) {
        const terminal = [...state.subagentProgress.entries()]
            .find(([, value]) => value.status !== 'running');
        if (!terminal) break;
        state.subagentProgress.delete(terminal[0]);
        state.subagentProgressTruncated = true;
    }
    while (state.subagentProgress.size > 32) {
        const oldest = state.subagentProgress.keys().next().value;
        state.subagentProgress.delete(oldest);
        state.subagentProgressTruncated = true;
    }
    if (render) renderInlinePlan();
}

// Render (or update / remove) the live plan panel inside the on-going turn's
// streaming bubble, above the spinner status line — mirroring the CLI plan view.
function renderInlinePlan() {
    const assistantMsg = document.querySelector('.message.assistant.streaming');
    if (!assistantMsg) return;
    const plan = state.currentPlan;
    const hasPlan = !!(plan && Array.isArray(plan.steps) && plan.steps.length);
    const hasSubagents = state.subagentProgress.size > 0;
    let planEl = assistantMsg.querySelector('.turn-plan');
    if (!hasPlan && !hasSubagents) {
        if (planEl) planEl.remove();
        return;
    }
    if (!planEl) {
        planEl = document.createElement('div');
        planEl.className = 'turn-plan';
        const statusDiv = assistantMsg.querySelector('.streaming-status');
        if (statusDiv) {
            assistantMsg.insertBefore(planEl, statusDiv);
        } else {
            assistantMsg.appendChild(planEl);
        }
    }
    planEl.innerHTML = buildPlanHtml(plan);
}

// Keep the in-progress "progress turn" (the streaming assistant bubble holding
// the plan panel + spinner) pinned as the LAST turn in the chat, below any
// progress-update / steering / scheduled messages that arrive mid-task. When
// the turn finalizes the streaming bubble is replaced in place, so the final
// message then naturally becomes the last turn.
function keepStreamingTurnLast() {
    const streaming = document.querySelector('.message.assistant.streaming');
    if (streaming && streaming !== messagesContainer.lastElementChild) {
        messagesContainer.appendChild(streaming);
    }
}

const COPANION_LOGO_PAIR = `
    <img class="brand-logo brand-logo-dark" src="/chat-static/assets/logo-white.png" alt="">
    <img class="brand-logo brand-logo-light" src="/chat-static/assets/logo-black.png" alt="">
`;

// Avatar icons - Modern aesthetic design
const AVATAR_USER = `<svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
    <circle cx="12" cy="8" r="5" fill="white"/>
    <path d="M4 22c0-4.418 3.582-8 8-8s8 3.582 8 8" stroke="white" stroke-width="2.5" fill="none" stroke-linecap="round"/>
</svg>`;

const AVATAR_AI = `<img class="message-logo" src="/chat-static/assets/logo-white.png" alt="">`;

// Create a message element
function createMessageElement(role, content, isStreaming = false, timestamp = null) {
    const messageDiv = document.createElement('div');
    messageDiv.className = `message ${role}${isStreaming ? ' streaming' : ''}`;
    
    const avatar = role === 'user' ? AVATAR_USER : AVATAR_AI;
    const roleName = role === 'user' ? 'You' : 'Copanion';
    const timeStr = formatMessageTime(timestamp);

    // Add "Copy" button for non-empty assistant messages
    const copyBtn = (role === 'assistant' && content && !isStreaming)
        ? `<button class="msg-copy-btn" onclick="copyMessageRaw(this)" title="Copy raw response">
               <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
               Copy
           </button>`
        : '';
    
    messageDiv.innerHTML = `
        <div class="message-header">
            <div class="message-avatar">${avatar}</div>
            <span class="message-role">${roleName}</span>
            <span class="message-time">${timeStr}</span>
        </div>
        <div class="message-content">${formatContent(content)}</div>
        ${isStreaming ? '<div class="streaming-status"></div>' : ''}
        ${copyBtn}
    `;

    // Store raw content for copy
    if (role === 'assistant' && content) {
        messageDiv.dataset.rawContent = content;
    }
    
    return messageDiv;
}

// Copy raw markdown from a message
function copyMessageRaw(btn) {
    const msgDiv = btn.closest('.message');
    const raw = msgDiv ? msgDiv.dataset.rawContent : '';
    if (raw) {
        navigator.clipboard.writeText(raw).then(() => {
            btn.classList.add('copied');
            btn.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg> Copied';
            setTimeout(() => {
                btn.classList.remove('copied');
                btn.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg> Copy';
            }, 2000);
        }).catch(() => showNotification('Failed to copy', 'error'));
    }
}

// Format a timestamp for display in message headers
function formatMessageTime(timestamp) {
    const date = timestamp ? new Date(timestamp) : new Date();
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
    const tzShort = date.toLocaleTimeString([], { timeZoneName: 'short' }).split(' ').pop();
    const dateStr = date.toLocaleDateString([], { year: 'numeric', month: 'short', day: 'numeric' });
    const timeStr = date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    return `${dateStr} ${timeStr} ${tzShort}`;
}

// Format message content (basic markdown support)
function formatContent(content) {
    if (!content) return '';
    
    // Escape HTML
    let formatted = escapeHtml(content);
    
    // Images - must be before other formatting to handle URLs correctly
    formatted = formatted.replace(/!\[([^\]]*)\]\(([^)]+)\)/g, function(match, alt, url) {
        let unescapedUrl = url.replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');
        unescapedUrl = fixImageUrl(unescapedUrl);
        return `<img src="${unescapedUrl}" alt="${alt}" class="chat-image" onclick="openImageModal('${unescapedUrl}')" title="Click to enlarge">`;
    });

    // Links - match [text](url) pattern (must be after images to avoid double-matching)
    formatted = formatted.replace(/\[([^\]]+)\]\(([^)]+)\)/g, function(match, text, url) {
        let unescapedUrl = url.replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');
        unescapedUrl = normalizeInternalUrl(unescapedUrl);
        return `<a href="${unescapedUrl}" target="_blank" rel="noopener noreferrer">${text}</a>`;
    });
    
    // Code blocks
    formatted = formatted.replace(/```(\w*)\n([\s\S]*?)```/g, '<pre><code>$2</code></pre>');

    // Tables: detect consecutive lines with | separators
    formatted = formatted.replace(/((?:^\|.+\|$\n?){2,})/gm, function(table) {
        const rows = table.trim().split('\n').filter(r => r.trim());
        if (rows.length < 2) return table;
        let out = '<div class="table-wrap"><table>';
        let inBody = false;
        rows.forEach((row, i) => {
            if (/^\|[\s\-:|\u2010-\u2015]+\|$/.test(row)) {
                // Separator row — switch from thead to tbody
                if (!inBody) { out += '</thead><tbody>'; inBody = true; }
                return;
            }
            const cells = row.split('|').filter((c, idx, arr) => idx > 0 && idx < arr.length - 1);
            if (i === 0) {
                out += '<thead><tr>' + cells.map(c => `<th>${c.trim()}</th>`).join('') + '</tr>';
            } else {
                if (!inBody) { out += '</thead><tbody>'; inBody = true; }
                out += '<tr>' + cells.map(c => `<td>${c.trim()}</td>`).join('') + '</tr>';
            }
        });
        if (inBody) out += '</tbody>';
        out += '</table></div>';
        return out;
    });

    // Headings (#### before ### before ## before #)
    formatted = formatted.replace(/^#### (.+)$/gm, '<h4>$1</h4>');
    formatted = formatted.replace(/^### (.+)$/gm, '<h3>$1</h3>');
    formatted = formatted.replace(/^## (.+)$/gm, '<h2>$1</h2>');
    formatted = formatted.replace(/^# (.+)$/gm, '<h1>$1</h1>');

    // Horizontal rules
    formatted = formatted.replace(/^---$/gm, '<hr>');

    // Blockquotes
    formatted = formatted.replace(/^&gt; (.+)$/gm, '<blockquote>$1</blockquote>');
    
    // Inline code
    formatted = formatted.replace(/`([^`]+)`/g, '<code>$1</code>');
    
    // Bold
    formatted = formatted.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    
    // Italic
    formatted = formatted.replace(/\*([^*]+)\*/g, '<em>$1</em>');
    
    // Line breaks
    formatted = formatted.replace(/\n/g, '<br>');
    
    return formatted;
}

// Open image in a modal for full-size viewing
function openImageModal(imageUrl) {
    // Create modal if it doesn't exist
    let modal = document.getElementById('imageModal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'imageModal';
        modal.className = 'image-modal';
        modal.innerHTML = `
            <div class="image-modal-content">
                <span class="image-modal-close" onclick="closeImageModal()">&times;</span>
                <img id="modalImage" src="" alt="Full size image">
            </div>
        `;
        document.body.appendChild(modal);
        
        // Close modal when clicking outside the image
        modal.addEventListener('click', function(e) {
            if (e.target === modal) {
                closeImageModal();
            }
        });
    }
    
    document.getElementById('modalImage').src = imageUrl;
    modal.style.display = 'flex';
}

// Close image modal
function closeImageModal() {
    const modal = document.getElementById('imageModal');
    if (modal) {
        modal.style.display = 'none';
    }
}

// Truncate long output
function truncateOutput(output, maxLength) {
    if (!output) return '';
    if (output.length <= maxLength) return output;
    return output.substring(0, maxLength) + '\n... (truncated)';
}

// Finish assistant message - only show final result in conversation
function finishAssistantMessage(content, steps, toolCalls) {
    let assistantMsg = document.querySelector('.message.assistant.streaming');
    const deliveredAt = new Date().toISOString();

    // A streaming placeholder is created near the start of the run. If the
    // user steers the task, or a scheduled result arrives while the agent is
    // still working, those newer transcript messages are appended after that
    // placeholder. In that case, finalizing the old placeholder in place makes
    // the completed answer appear before messages that happened earlier. Drop
    // the stale placeholder and append the final result at the chronological
    // end of the chat instead.
    if (assistantMsg && assistantMsg.nextElementSibling) {
        assistantMsg.remove();
        assistantMsg = null;
    }
    
    if (!assistantMsg) {
        assistantMsg = createMessageElement('assistant', content, false, deliveredAt);
        messagesContainer.appendChild(assistantMsg);
    } else {
        assistantMsg.classList.remove('streaming');
        
        // Remove streaming status
        const statusDiv = assistantMsg.querySelector('.streaming-status');
        if (statusDiv) {
            statusDiv.remove();
        }
        // Remove the live plan panel — it was an in-progress indicator.
        const planEl = assistantMsg.querySelector('.turn-plan');
        if (planEl) {
            planEl.remove();
        }
        
        // Set the final content
        const contentDiv = assistantMsg.querySelector('.message-content');
        contentDiv.innerHTML = formatContent(content);

        // The streaming bubble was created when the agent started working.
        // Once the reply is delivered, show the delivery time in chat history.
        const timeEl = assistantMsg.querySelector('.message-time');
        if (timeEl) {
            timeEl.textContent = formatMessageTime(deliveredAt);
        }

        // Add Copy button for completed assistant messages
        if (content) {
            assistantMsg.dataset.rawContent = content;
            const btn = document.createElement('button');
            btn.className = 'msg-copy-btn';
            btn.title = 'Copy raw response';
            btn.onclick = function() { copyMessageRaw(btn); };
            btn.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg> Copy';
            assistantMsg.appendChild(btn);
        }
    }
    
    // Add message to state
    state.messages.push({
        role: 'assistant',
        content: content,
        timestamp: deliveredAt
    });
    
    // Save conversation to history after each assistant response
    saveCurrentConversation();
    
    state.isStreaming = false;
    messageInput.focus();
}

// Handle a result delivered from a background scheduled task
// Handle ask_human: show the agent's question in the main chat and activate
// the main input box so the user can respond naturally.
function handleAskHuman(question) {
    console.log('Agent is asking for human input:', question);
    const deliveredAt = new Date().toISOString();

    // Show in steps panel
    addStepItem('ask-human', '🙋', 'Agent Needs Input', question);

    // Finalize the current streaming assistant message with the question.
    // This replaces the "Step X/Y" indicator with the actual question text.
    let assistantMsg = document.querySelector('.message.assistant.streaming');
    if (assistantMsg) {
        assistantMsg.classList.remove('streaming');
        const statusDiv = assistantMsg.querySelector('.streaming-status');
        if (statusDiv) statusDiv.remove();
        const contentDiv = assistantMsg.querySelector('.message-content');
        contentDiv.innerHTML = formatContent('🙋 **Agent needs your input:**\n\n' + question);
        const timeEl = assistantMsg.querySelector('.message-time');
        if (timeEl) {
            timeEl.textContent = formatMessageTime(deliveredAt);
        }
    } else {
        // No streaming message — create a fresh assistant message
        assistantMsg = createMessageElement(
            'assistant',
            '🙋 **Agent needs your input:**\n\n' + question,
            false,
            deliveredAt,
        );
        messagesContainer.appendChild(assistantMsg);
    }

    // Enable the main input box for the user's response
    state.isStreaming = false;
    state.waitingForHumanInput = true;
    setActionButtonSend();
    updateStepsStatus('idle', 'Waiting for your input');
    messageInput.placeholder = 'Type your response to the agent... (Enter to send; Shift/Option+Enter for newline)';
    messageInput.focus();

    scrollToBottom();
}

function handleScheduledResult(data) {
    console.log('Received scheduled_result:', data);

    // Clear welcome message if present
    const welcomeMessage = messagesContainer.querySelector('.welcome-message');
    if (welcomeMessage) {
        welcomeMessage.remove();
    }

    // Build a header line with task name and execution time
    const taskName = data.task_name || 'Scheduled Task';
    const executedAt = data.executed_at ? new Date(data.executed_at).toLocaleString() : '';
    const status = data.status || 'success';
    const isError = status !== 'success';

    let headerLine = `📅 **Scheduled Task: ${taskName}**`;
    if (executedAt) {
        headerLine += `\n_Executed at: ${executedAt}_`;
    }
    if (isError) {
        headerLine += `\n⚠️ Status: ${status}`;
        if (data.error) {
            headerLine += ` — ${data.error}`;
        }
    }

    const fullContent = headerLine + '\n\n' + (data.content || '(No result content)');

    // Create a new assistant message bubble
    const msgEl = createMessageElement('assistant', fullContent, false);
    messagesContainer.appendChild(msgEl);

    state.messages.push({
        role: 'assistant',
        content: fullContent,
        timestamp: new Date().toISOString()
    });

    // Save conversation
    saveCurrentConversation();

    // Show a subtle notification
    showNotification(`Scheduled task "${taskName}" delivered results`, 'info');

    // Keep the in-progress turn (if any) below this scheduled result.
    keepStreamingTurnLast();
    scrollToBottom();
}

function handleHumanResponse(data) {
    const content = (data.content || '').trim();
    if (!content) return;

    const deliveredAt = data.timestamp || new Date().toISOString();
    const candidateCard = data.progress_card && typeof data.progress_card === 'object'
        ? data.progress_card
        : null;
    const card = isGeneratedProgressCard(candidateCard) ? candidateCard : null;
    const pending = data.progress_pending && typeof data.progress_pending === 'object'
        ? data.progress_pending
        : null;
    if (!card && pending?.status === 'preparing') return;
    // Plain reports are replayed too. Persist their identity with the transcript
    // so a refresh cannot append another copy of an already displayed report.
    const reportId = typeof data.report_id === 'string' ? data.report_id : '';
    if (!card && reportId) {
        const existing = state.messages.find(message => message.reportId === reportId);
        if (existing) return;
        // Older saved messages lack reportId. Adopt their identity on replay.
        if (data.replayed) {
            const legacy = state.messages.find(message => message.role === 'assistant'
                && !message.reportId && !message.progressCard && !message.progressPending
                && message.content === content);
            if (legacy) {
                legacy.reportId = reportId;
                saveCurrentConversation();
                return;
            }
        }
    }
    const progressId = String(card?.id || pending?.id || '');
    let msgEl = progressId
        ? [...document.querySelectorAll('.message.assistant[data-progress-id]')]
            .find(element => element.dataset.progressId === progressId)
        : null;
    let existingStateMessage = card?.id
        ? state.messages.find(
            message => (message.progressCard?.id || message.progressPending?.id) === card.id
        )
        : null;
    if (!msgEl && card && data.restored_progress_card === true) {
        const legacyIndex = state.messages.findIndex(
            message => message.role === 'assistant'
                && !message.progressCard
                && !message.progressPending
                && message.content === content
        );
        if (legacyIndex >= 0) {
            const assistantElements = [...document.querySelectorAll('.message.assistant')];
            const assistantIndex = state.messages
                .slice(0, legacyIndex + 1)
                .filter(message => message.role === 'assistant').length - 1;
            msgEl = assistantElements[assistantIndex] || null;
            existingStateMessage = state.messages[legacyIndex];
            if (msgEl) {
                msgEl.dataset.progressId = progressId;
                msgEl.classList.add('progress-message');
            }
        }
    }
    const currentRevision = Number(
        msgEl?.querySelector('.progress-card-panel')?.dataset.revision || 0
    );
    if (msgEl && card && Number(card.revision || 0) < currentRevision) return;
    const isUpdate = !!msgEl;

    if (!msgEl) {
        if (card?.id && !isProgressDetailReport(card)) {
            supersedeOlderProgressCards(String(card.id));
        }
        msgEl = createMessageElement('assistant', content, false, deliveredAt);
        if (progressId) {
            msgEl.dataset.progressId = progressId;
            msgEl.classList.add('progress-message');
        }
    } else {
        const contentDiv = msgEl.querySelector('.message-content');
        if (contentDiv) contentDiv.innerHTML = formatContent(content);
    }

    if (card) renderProgressCard(msgEl, card);

    // If this push carries a saved progress report, attach a one-click
    // download link so the user doesn't have to hunt for the file path.
    if (data.report_rel) {
        const url = `/download?path=${encodeURIComponent(data.report_rel)}`;
        const name = data.report_name || 'progress-report.md';
        const linkWrap = document.createElement('div');
        linkWrap.className = 'report-download';
        linkWrap.innerHTML =
            `<a href="${url}" download="${escapeHtml(name)}" ` +
            `title="Download the full progress report">📄 Download full report` +
            ` <span class="report-download-name">${escapeHtml(name)}</span></a>`;
        const panel = msgEl.querySelector('.progress-card-panel');
        const contentDiv = msgEl.querySelector('.message-content');
        if (panel) panel.appendChild(linkWrap);
        else if (contentDiv) contentDiv.appendChild(linkWrap);
    }

    if (!isUpdate) messagesContainer.appendChild(msgEl);

    if (card?.id) {
        if (existingStateMessage) {
            existingStateMessage.content = content;
            existingStateMessage.timestamp = existingStateMessage.timestamp || deliveredAt;
            existingStateMessage.progressCard = card;
            delete existingStateMessage.progressPending;
        } else {
            state.messages.push({
                role: 'assistant', content, timestamp: deliveredAt, progressCard: card
            });
        }
    } else if (pending?.id) {
        state.messages.push({
            role: 'assistant', content, timestamp: deliveredAt, progressPending: pending,
            reportId: reportId || undefined
        });
    } else {
        state.messages.push({role: 'assistant', content, timestamp: deliveredAt,
            reportId: reportId || undefined});
    }

    state.messages = orderProgressDetails(state.messages);
    // Move only misplaced report nodes; leave existing iframe instances alone.
    const reportNodes = new Map([...messagesContainer.querySelectorAll('.message[data-progress-id]')]
        .map(node => [node.dataset.progressId, node]));
    let previousReport = null;
    for (const message of state.messages) {
        const node = reportNodes.get(message.progressCard?.id);
        if (!node) continue;
        if (isProgressDetailReport(message.progressCard) && previousReport
            && progressDetailParent(message.progressCard)
            && reportNodes.has(progressDetailParent(message.progressCard))
            && previousReport.nextElementSibling !== node) {
            previousReport.insertAdjacentElement('afterend', node);
        }
        previousReport = node;
    }
    saveCurrentConversation();
    // Re-pin the in-progress turn below this progress update.
    keepStreamingTurnLast();
    if (card && isProgressDetailReport(card) && !isUpdate && !data.replayed) {
        msgEl.scrollIntoView({behavior: 'smooth', block: 'start'});
    } else {
        scrollToBottom();
    }
}

function isGeneratedProgressCard(card) {
    const contract = card?.iai?.widget_contract;
    const generated = card?.iai?.generated_widget;
    return card?.iai?.generated === true
        && Array.isArray(card.iai.layer_path)
        && ['iai-l4-research-progress-renderer', 'iai-l3-progress-renderer'].includes(card.iai.renderer)
        && ['iai-l1-core-module', 'iai-l0-core-protocol'].includes(card.iai.layer_path[0])
        && contract?.surface === 'progress_card'
        && contract?.planner_id === 'research-progress'
        && contract?.safety?.read_only === true
        && contract?.safety?.allow_html === false
        && contract?.safety?.allow_script === false
        && generated?.render_mode === 'generated'
        && typeof generated.html === 'string'
        && typeof generated.css === 'string'
        && typeof generated.js === 'string';
}

function isProgressDetailReport(card) {
    return card?.iai?.widget_contract?.widget_type === 'progress_detail_report';
}

function progressDetailParent(card) {
    if (!isProgressDetailReport(card)) return '';
    return card.source_report_id || card.source_snapshot_id
        || card.iai?.widget_contract?.display?.source_snapshot_id || '';
}

function orderProgressDetails(messages) {
    const byId = new Map(messages.filter(message => message.progressCard?.id)
        .map(message => [message.progressCard.id, message]));
    const children = new Map();
    for (const message of messages) {
        const parent = progressDetailParent(message.progressCard);
        if (!byId.has(parent) || parent === message.progressCard?.id) continue;
        if (!children.has(parent)) children.set(parent, []);
        children.get(parent).push(message);
    }
    const result = [], visited = new Set();
    const append = message => {
        if (visited.has(message)) return;
        visited.add(message);
        result.push(message);
        for (const child of children.get(message.progressCard?.id) || []) append(child);
    };
    for (const message of messages) {
        if (!byId.has(progressDetailParent(message.progressCard))) append(message);
    }
    // Keep orphaned or malformed historical cards visible as well.
    for (const message of messages) append(message);
    return result;
}

function clearProgressWidgetHosts() {
    for (const host of [...state.progressWidgetHosts.values(), ...state.iaiWidgetHosts.values()]) {
        window.removeEventListener('message', host.onMessage);
    }
    state.progressWidgetHosts.clear();
    state.iaiWidgetHosts.clear();
}

function supersedeOlderProgressCards(currentId) {
    document.querySelectorAll('.message.assistant[data-progress-id]').forEach(element => {
        const progressId = element.dataset.progressId;
        if (!progressId || progressId === currentId) return;
        element.classList.add('progress-message-superseded');
        if (!element.querySelector('.progress-newer-notice')) {
            const notice = document.createElement('p');
            notice.className = 'progress-newer-notice';
            notice.textContent = 'Newer report available';
            element.appendChild(notice);
        }
    });
}

function handleIaiWidget(data) {
    const widget = data.widget;
    if (!widget?.widget_id || widget.render_mode !== 'generated'
        || !['structured_form', 'review_list'].includes(widget.widget_type)) {
        showNotification('Received an invalid steering widget', 'error');
        return;
    }
    messagesContainer.querySelector('.welcome-message')?.remove();
    let message = state.messages.find(item => item.iaiWidget?.widget_id === widget.widget_id
        && item.iaiWidget.invocation_id === widget.invocation_id
        && item.widgetStreamId === data.stream_id);
    if (message) {
        if (message.widgetResult) return;
        const host = state.iaiWidgetHosts.get(widget.widget_id);
        if (host?.message === message) {
            if (data.pending) {
                host.status.textContent = 'Waiting for your input';
                host.status.classList.remove('is-error');
                host.setEnabled(true);
                updateStepsStatus('idle', 'Waiting for your widget response');
                if (document.querySelector('.message.assistant.streaming')) {
                    updateConversationStatus('Waiting for your widget response');
                }
            }
            return;
        }
    } else {
        message = {
            role: 'assistant', content: widget.title, timestamp: new Date().toISOString(),
            iaiWidget: widget, widgetResult: null, widgetStreamId: data.stream_id,
        };
        state.messages.push(message);
    }
    const element = createMessageElement('assistant', widget.title, false, message.timestamp);
    messagesContainer.appendChild(element);
    renderIaiWidget(element, message);
    updateStepsStatus('idle', 'Waiting for your widget response');
    if (document.querySelector('.message.assistant.streaming')) {
        updateConversationStatus('Waiting for your widget response');
    }
    saveCurrentConversation();
    scrollToBottom(true);
}

function renderIaiWidget(element, message) {
    const widget = message.iaiWidget;
    const widgetId = widget.widget_id;
    const sessionId = state.sessionId;
    const previous = state.iaiWidgetHosts.get(widgetId);
    if (previous) window.removeEventListener('message', previous.onMessage);
    element.className = 'message assistant iai-widget-message';
    element.dataset.widgetId = widgetId;
    const panel = document.createElement('section');
    panel.className = 'iai-widget-shell';
    panel.setAttribute('aria-label', widget.title || 'Interactive form');
    panel.dataset.iaiWidgetId = widgetId;
    const header = document.createElement('header');
    header.className = 'iai-widget-header';
    const kicker = document.createElement('div');
    kicker.className = 'iai-widget-kicker shell-eyebrow';
    const brand = document.createElement('span');
    brand.className = 'shell-brand';
    const logo = document.createElement('img');
    logo.src = '/chat-static/assets/report-brand.png';
    logo.alt = 'Copanion';
    logo.width = 24;
    logo.height = 24;
    brand.appendChild(logo);
    kicker.append(brand, document.createTextNode(
        widget.widget_type === 'review_list' ? 'Literature review' : 'Research scope'
    ));
    header.appendChild(kicker);
    const title = document.createElement('h3');
    title.textContent = widget.title || widget.interaction_goal || 'Input needed';
    header.appendChild(title);
    if (widget.display?.summary) {
        const summary = document.createElement('p');
        summary.textContent = String(widget.display.summary);
        header.appendChild(summary);
    }
    const frame = document.createElement('iframe');
    frame.className = 'iai-widget-frame iai-steering-frame';
    frame.title = widget.title;
    frame.setAttribute('sandbox', 'allow-scripts allow-forms');
    frame.setAttribute('referrerpolicy', 'no-referrer');
    const initialHeight = Math.max(240, Math.min(720, Number(widget.height) || 420));
    frame.style.height = `${initialHeight}px`;
    frame.srcdoc = buildProgressWidgetDocument(widgetId, widget, widget.display, widget.controls, true);
    const status = document.createElement('p');
    status.className = 'iai-widget-status';
    status.textContent = 'Waiting for your input';
    status.setAttribute('aria-live', 'polite');
    // Template widgets show transport state inside the third card.
    status.hidden = String(widget.html || '').includes('id="iai-steering-status"');
    let submitting = false;
    const setEnabled = enabled => {
        submitting = !enabled;
        frame.classList.toggle('is-submitting', !enabled && !message.widgetResult);
        frame.classList.toggle('is-complete', !!message.widgetResult);
        frame.setAttribute('aria-disabled', String(!enabled));
        frame.contentWindow?.postMessage({type: 'iai_widget_state', widgetId, enabled,
            status: status.textContent, statusKind: status.classList.contains('is-error') ? 'error' : 'normal'}, '*');
    };
    const send = (action, values, note = '') => {
        if (message.widgetResult || submitting) return;
        if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
            status.textContent = 'Reconnect before responding to this widget.';
            status.classList.add('is-error');
            setEnabled(true);
            return;
        }
        if (!values || typeof values !== 'object' || Array.isArray(values)) {
            status.textContent = 'The widget response must be a JSON object.';
            status.classList.add('is-error');
            setEnabled(true);
            return;
        }
        state.ws.send(JSON.stringify({
            type: 'widget_response', session_id: sessionId, stream_id: message.widgetStreamId,
            widget_id: widgetId, invocation_id: widget.invocation_id,
            planner_id: widget.planner_id, action,
            values, freeform_note: note,
        }));
        status.classList.remove('is-error');
        status.textContent = 'Submitting...';
        setEnabled(false);
    };
    const onMessage = event => {
        if (event.source !== frame.contentWindow || event.data?.widgetId !== widgetId) return;
        const payload = event.data;
        if (payload.type === 'iai_widget_resize') {
            const height = Number(payload.height);
            if (Number.isFinite(height) && height > 0) frame.style.height = `${Math.ceil(height)}px`;
        } else if (payload.type === 'iai_widget_return' && ['submit', 'dismiss'].includes(payload.action)) {
            send(payload.action, payload.action === 'dismiss' ? {} : payload.values,
                typeof payload.freeform_note === 'string' ? payload.freeform_note : '');
        }
    };
    frame.addEventListener('load', () => setEnabled(!message.widgetResult));
    panel.append(header, frame, status);
    element.replaceChildren(panel);
    window.addEventListener('message', onMessage);
    state.iaiWidgetHosts.set(widgetId, {frame, status, onMessage, element, setEnabled, message});
    if (message.widgetResult) {
        status.textContent = message.widgetResult.action === 'submit' ? 'Submitted'
            : message.widgetResult.action === 'dismiss' ? 'Dismissed' : 'Cancelled';
        status.classList.add('is-complete');
        setEnabled(false);
    }
}

function updateIaiWidget(data) {
    const message = state.messages.find(item => item.iaiWidget?.widget_id === data.widget_id
        && item.iaiWidget.invocation_id === data.invocation_id
        && (!data.stream_id || data.stream_id === item.widgetStreamId));
    if (!message) return;
    const currentHost = state.iaiWidgetHosts.get(data.widget_id);
    const host = currentHost?.message === message ? currentHost : null;
    if (data.action === 'error') {
        if (host) {
            host.status.textContent = data.message || 'Widget response was rejected.';
            host.status.classList.add('is-error');
            host.setEnabled(!message.widgetResult);
        }
        return;
    }
    message.widgetResult = {action: data.action, values: data.values || {}};
    if (host) {
        host.status.textContent = data.action === 'submit' ? 'Submitted'
            : data.action === 'dismiss' ? 'Dismissed' : 'Cancelled';
        host.status.classList.remove('is-error');
        host.status.classList.add('is-complete');
        host.setEnabled(false);
    }
    saveCurrentConversation();
}

function finishPendingIaiWidgets() {
    for (const message of state.messages) {
        if (message.iaiWidget && !message.widgetResult) {
            updateIaiWidget({
                widget_id: message.iaiWidget.widget_id,
                invocation_id: message.iaiWidget.invocation_id,
                stream_id: message.widgetStreamId, action: 'cancelled',
            });
        }
    }
}

function buildProgressWidgetDocument(widgetId, generated, display, actions, steering = false) {
    const safeJson = value => JSON.stringify(value || {})
        .replace(/</g, '\\u003c')
        .replace(/>/g, '\\u003e')
        .replace(/&/g, '\\u0026');
    const widgetIdJson = safeJson(widgetId);
    const generatedCss = String(generated.css || '').replace(/<\/style/gi, '<\\/style');
    const generatedJs = String(generated.js || '').replace(/<\/script/gi, '<\\/script');
    const light = document.documentElement.getAttribute('data-theme') === 'light';
    // Preserve the working spike's form components without changing progress shells.
    const hostCss = steering ? `
        :root { color-scheme: ${light ? 'light' : 'dark'}; --iai-accent: ${light ? '#15803d' : '#22c55e'}; --iai-accent-strong: ${light ? '#166534' : '#4ade80'}; --iai-accent-soft: ${light ? '#dcfce7' : '#12351f'}; --iai-accent-text: ${light ? '#ffffff' : '#052e16'}; --iai-text: ${light ? '#111827' : '#f4f4f5'}; --iai-muted: ${light ? '#4b5563' : '#a1a1aa'}; --iai-line: ${light ? '#d1d5db' : '#35353e'}; --iai-surface: ${light ? '#ffffff' : '#111116'}; --iai-surface-soft: ${light ? '#f3f4f6' : '#19191f'}; --iai-danger: #dc2626; --iai-focus: 0 0 0 3px ${light ? 'rgba(21,128,61,.18)' : 'rgba(34,197,94,.2)'}; }
        * { box-sizing: border-box; }
        html, body { margin: 0; min-height: 100%; background: var(--iai-surface); color: var(--iai-text); font-family: ui-sans-serif, system-ui, sans-serif; font-size: 14px; letter-spacing: 0; }
        body { padding: 16px; }
        body, form, fieldset, legend, label, p, span, strong, small, li, dt, dd, h1, h2, h3, h4, h5, h6 { color: var(--iai-text); }
        button, input, textarea, select { font: inherit; color: var(--iai-text); }
        input::placeholder, textarea::placeholder { color: var(--iai-muted); opacity: 1; }
        input:not([type='checkbox']):not([type='radio']), textarea, select { width: 100%; padding: 9px 10px; border: 1px solid var(--iai-line); border-radius: 6px; background: var(--iai-surface); }
        input:focus-visible, textarea:focus-visible, select:focus-visible, button:focus-visible { outline: none; box-shadow: var(--iai-focus); border-color: var(--iai-accent); }
        textarea { resize: vertical; min-height: 88px; }
        button { min-height: 36px; padding: 8px 14px; border: 1px solid var(--iai-line); border-radius: 6px; background: var(--iai-surface-soft); cursor: pointer; font-weight: 650; }
        .iai-widget { display: flex; flex-direction: column; gap: 14px; }
        .iai-title { margin: 0; font-size: 16px; }
        .iai-summary { margin: 0; color: var(--iai-muted); line-height: 1.5; }
        .iai-field { display: flex; flex-direction: column; gap: 6px; }
        .iai-label { color: var(--iai-muted); font-size: 12px; font-weight: 650; }
        .iai-actions { display: flex; justify-content: flex-end; align-items: center; gap: 8px; flex-wrap: wrap; }
        .iai-btn-primary { background: var(--iai-accent); border-color: var(--iai-accent); color: var(--iai-accent-text); }
        .iai-btn-ghost { background: transparent; border-color: transparent; color: var(--iai-muted); }
        .iai-card { padding: 12px; border: 1px solid var(--iai-line); border-radius: 8px; background: var(--iai-surface-soft); }
        .iai-card.selected { border-color: var(--iai-accent); background: var(--iai-accent-soft); }
    ` : `
        :root { color-scheme: ${light ? 'light' : 'dark'}; --iai-accent: ${light ? '#166534' : '#4ade80'}; --iai-text: ${light ? '#111827' : '#f4f4f5'}; --iai-muted: ${light ? '#4b5563' : '#a1a1aa'}; --iai-line: ${light ? '#d1d5db' : '#35353e'}; --iai-surface: ${light ? '#ffffff' : '#111116'}; --iai-surface-soft: ${light ? '#f3f4f6' : '#19191f'}; --iai-warning: ${light ? '#92400e' : '#fbbf24'}; --iai-danger: ${light ? '#b91c1c' : '#f87171'}; }
        * { box-sizing: border-box; }
        html, body { margin: 0; min-height: 100%; background: var(--iai-surface); color: var(--iai-text); font-family: ui-sans-serif, system-ui, sans-serif; font-size: 14px; letter-spacing: 0; }
        body { padding: 16px; }
        button, input, textarea, select { font: inherit; color: var(--iai-text); }
        button { min-height: 36px; padding: 8px 14px; border: 1px solid var(--iai-line); border-radius: 6px; background: var(--iai-surface-soft); cursor: pointer; }
    `;
    const bootstrap = `
        window.widgetDisplay = Object.freeze(${safeJson(display)});
        window.widgetType = ${safeJson(generated.widget_type || '')};
        window.widgetActions = Object.freeze(${safeJson(actions)});
        window.widgetControls = window.widgetActions;
        // Generated steering code may populate the shared action mount itself.
        // Provide it before that code runs, while preserving authored mounts.
        if (${steering} && !document.querySelector('[data-widget-controls]')) {
            const controlsRoot = document.createElement('div');
            controlsRoot.setAttribute('data-widget-controls', '');
            controlsRoot.className = 'iai-actions';
            document.body.appendChild(controlsRoot);
        }
        window.submitWidget = function(values, note) {
            parent.postMessage({type:'iai_widget_return', widgetId:${widgetIdJson}, action:'submit', values:values, freeform_note:String(note || '')}, '*');
        };
        window.dismissWidget = function(note) {
            parent.postMessage({type:'iai_widget_return', widgetId:${widgetIdJson}, action:'dismiss', values:{}, freeform_note:String(note || '')}, '*');
        };
        window.progressActionsEnabled = true;
        window.openProgressEvidence = function(path) {
            parent.postMessage({type:'iai_progress_evidence', widgetId:${widgetIdJson}, path:String(path || '')}, '*');
        };
        document.addEventListener('click', function(event) {
            var trigger = event.target.closest('[data-evidence-path]');
            if (!trigger) return;
            event.preventDefault();
            window.openProgressEvidence(trigger.getAttribute('data-evidence-path'));
        });
        window.submitProgressAction = function(action, values) {
            if (!window.progressActionsEnabled) return;
            parent.postMessage({type: 'iai_progress_action', widgetId: ${widgetIdJson}, action: String(action || ''), values: values || {}}, '*');
        };
        window.addEventListener('message', function(event) {
            var message = event.data || {};
            if (message.type === 'iai_widget_theme') {
                applyTheme(message.theme);
                scheduleContrastRepair();
                return;
            }
            if (message.widgetId !== ${widgetIdJson}) return;
            if (message.type === 'iai_widget_state') {
                document.querySelectorAll('input,textarea,select,button').forEach(function(control) {
                    control.disabled = message.enabled === false;
                });
            }
            if (message.type === 'iai_progress_state') window.progressActionsEnabled = message.enabled !== false;
        });
        function applyTheme(theme) {
            var isLight = theme === 'light';
            var root = document.documentElement;
            root.style.colorScheme = isLight ? 'light' : 'dark';
            root.style.setProperty('--iai-accent', isLight ? '#166534' : '#4ade80');
            root.style.setProperty('--iai-text', isLight ? '#111827' : '#f4f4f5');
            root.style.setProperty('--iai-muted', isLight ? '#4b5563' : '#a1a1aa');
            root.style.setProperty('--iai-line', isLight ? '#d1d5db' : '#35353e');
            root.style.setProperty('--iai-surface', isLight ? '#ffffff' : '#111116');
            root.style.setProperty('--iai-surface-soft', isLight ? '#f3f4f6' : '#19191f');
            root.style.setProperty('--iai-warning', isLight ? '#92400e' : '#fbbf24');
            root.style.setProperty('--iai-danger', isLight ? '#b91c1c' : '#f87171');
            if (${steering}) {
                root.style.setProperty('--iai-accent', isLight ? '#15803d' : '#22c55e');
                root.style.setProperty('--iai-accent-strong', isLight ? '#166534' : '#4ade80');
                root.style.setProperty('--iai-accent-soft', isLight ? '#dcfce7' : '#12351f');
                root.style.setProperty('--iai-accent-text', isLight ? '#ffffff' : '#052e16');
                root.style.setProperty('--iai-danger', '#dc2626');
                root.style.setProperty('--iai-focus', '0 0 0 3px ' + (isLight ? 'rgba(21,128,61,.18)' : 'rgba(34,197,94,.2)'));
            }
        }
        var colorCanvas = document.createElement('canvas');
        colorCanvas.width = colorCanvas.height = 1;
        var colorContext = colorCanvas.getContext('2d', {willReadFrequently: true});
        function parseColor(value) {
            if (!colorContext || !CSS.supports('color', value)) return null;
            colorContext.clearRect(0, 0, 1, 1);
            colorContext.fillStyle = value;
            colorContext.fillRect(0, 0, 1, 1);
            var channels = colorContext.getImageData(0, 0, 1, 1).data;
            return {r: channels[0], g: channels[1], b: channels[2], a: channels[3] / 255};
        }
        function composite(front, back) {
            var a = front.a === undefined ? 1 : front.a;
            return {r: front.r * a + back.r * (1 - a),
                    g: front.g * a + back.g * (1 - a),
                    b: front.b * a + back.b * (1 - a), a: 1};
        }
        function luminance(color) {
            var values = [color.r, color.g, color.b].map(function(channel) {
                var value = channel / 255;
                return value <= 0.04045 ? value / 12.92 : Math.pow((value + 0.055) / 1.055, 2.4);
            });
            return 0.2126 * values[0] + 0.7152 * values[1] + 0.0722 * values[2];
        }
        function contrast(foreground, background) {
            var lighter = Math.max(luminance(foreground), luminance(background));
            var darker = Math.min(luminance(foreground), luminance(background));
            return (lighter + 0.05) / (darker + 0.05);
        }
        function effectiveBackground(element) {
            var layers = [];
            var current = element;
            while (current) {
                var color = parseColor(getComputedStyle(current).backgroundColor);
                if (color) layers.push(color);
                current = current.parentElement;
            }
            var background = parseColor(getComputedStyle(document.documentElement)
                .getPropertyValue('--iai-surface').trim()) || {r:255,g:255,b:255,a:1};
            layers.reverse().forEach(function(layer) { background = composite(layer, background); });
            return background;
        }
        var repairedColors = new Map();
        var repairedSurfaces = new Map();
        function repairSteeringSurfaces() {
            repairedSurfaces.forEach(function(saved, element) {
                saved.forEach(function(item) {
                    if (element.style.getPropertyValue(item.property) !== item.replacement) return;
                    if (item.value) element.style.setProperty(item.property, item.value, item.priority);
                    else element.style.removeProperty(item.property);
                });
            });
            repairedSurfaces.clear();
            if (!${steering}) return;
            const theme = getComputedStyle(document.documentElement);
            const surface = parseColor(theme.getPropertyValue('--iai-surface').trim());
            if (!surface || Math.max(surface.r, surface.g, surface.b) > 100) return;
            const replacementColor = parseColor(theme.getPropertyValue('--iai-surface-soft').trim());
            if (!replacementColor) return;
            const replacement = 'rgb(' + replacementColor.r + ', ' + replacementColor.g + ', ' + replacementColor.b + ')';
            document.querySelectorAll('#iai-steering-fields, #iai-steering-fields *').forEach(function(element) {
                if (!(element instanceof HTMLElement)) return;
                const style = getComputedStyle(element);
                const color = parseColor(style.backgroundColor);
                // Adapt plain white/near-white UI surfaces, preserving images,
                // transparent layers and intentionally colored content.
                if (!color || color.a < .6 || style.backgroundImage !== 'none') return;
                const minimum = Math.min(color.r, color.g, color.b);
                const maximum = Math.max(color.r, color.g, color.b);
                if (minimum < 240 || maximum - minimum > 16) return;
                const changes = [];
                const set = (property, value) => {
                    changes.push({property, value: element.style.getPropertyValue(property),
                        priority: element.style.getPropertyPriority(property), replacement: value});
                    element.style.setProperty(property, value, 'important');
                };
                // Only repair pale borders on a surface that actually needed
                // the white-background fallback. Authored themed surfaces stay intact.
                const border = theme.getPropertyValue('--iai-line').trim();
                const parsedBorder = parseColor(border);
                const borderReplacement = parsedBorder
                    ? 'rgb(' + parsedBorder.r + ', ' + parsedBorder.g + ', ' + parsedBorder.b + ')' : null;
                for (const side of ['top', 'right', 'bottom', 'left']) {
                    const property = 'border-' + side + '-color';
                    const original = parseColor(style.getPropertyValue(property));
                    if (borderReplacement && original && original.a >= .6
                            && Math.min(original.r, original.g, original.b) >= 180
                            && Math.max(original.r, original.g, original.b) - Math.min(original.r, original.g, original.b) <= 40) {
                        set(property, borderReplacement);
                    }
                }
                set('background-color', replacement);
                repairedSurfaces.set(element, changes);
            });
        }
        var contrastObserver;
        function observeContrast() {
            if (contrastObserver) contrastObserver.observe(document.body,
                {subtree: true, childList: true, characterData: true,
                 attributes: true, attributeFilter: ['class', 'style']});
        }
        function repairContrast() {
            // Restore authored colors first so theme changes never retain stale repairs.
            // Ignore our own mutations to avoid a repair/observer feedback loop.
            if (contrastObserver) contrastObserver.disconnect();
            repairSteeringSurfaces();
            repairedColors.forEach(function(saved, element) {
                if (element.style.getPropertyValue('color') !== saved.replacement) return;
                if (saved.value) element.style.setProperty('color', saved.value, saved.priority);
                else element.style.removeProperty('color');
            });
            repairedColors.clear();
            document.body.querySelectorAll('*').forEach(function(element) {
                if (!(element instanceof HTMLElement) || element.matches('script,style')) return;
                var directText = Array.from(element.childNodes).some(function(node) {
                    return node.nodeType === 3 && node.textContent.trim();
                });
                if (!directText && !element.matches('input,textarea,select')) return;
                var foreground = parseColor(getComputedStyle(element).color);
                var background = effectiveBackground(element);
                if (!foreground || !background || contrast(composite(foreground, background), background) >= 4.5) return;
                var dark = {r: 0, g: 0, b: 0};
                var lightColor = {r: 255, g: 255, b: 255};
                var replacement = contrast(dark, background) >= contrast(lightColor, background)
                    ? 'rgb(0, 0, 0)'
                    : 'rgb(255, 255, 255)';
                if (${steering}) {
                    const themed = parseColor(getComputedStyle(document.documentElement).getPropertyValue('--iai-text').trim());
                    if (themed && contrast(themed, background) >= 4.5) {
                        replacement = 'rgb(' + themed.r + ', ' + themed.g + ', ' + themed.b + ')';
                    }
                }
                repairedColors.set(element, {value: element.style.getPropertyValue('color'),
                    priority: element.style.getPropertyPriority('color'), replacement: replacement});
                element.style.setProperty('color', replacement, 'important');
            });
            observeContrast();
            window.__iaiContrastReady = true;
        }
        var contrastFrame = 0;
        function scheduleContrastRepair() {
            if (contrastFrame) return;
            contrastFrame = requestAnimationFrame(function() {
                contrastFrame = 0;
                repairContrast();
            });
        }
        function reportHeight() {
            const height = ${steering} && typeof window.measureSteeringHeight === 'function'
                ? window.measureSteeringHeight() : document.documentElement.scrollHeight;
            parent.postMessage({type: 'iai_widget_resize', widgetId: ${widgetIdJson}, height}, '*');
        }
        if (${steering}) window.resizeSteeringWidget = reportHeight;
        window.addEventListener('load', function() { repairContrast(); reportHeight(); });
        if (window.MutationObserver) {
            contrastObserver = new MutationObserver(scheduleContrastRepair);
            observeContrast();
        }
        if (window.ResizeObserver) new ResizeObserver(reportHeight).observe(document.body);
    `;
    return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:; form-action 'none'"><style>${hostCss}\n${generatedCss}</style></head><body>${String(generated.html || '')}<script>${bootstrap}\n${generatedJs}<\/script></body></html>`;
}

function renderProgressCard(msgEl, card) {
    const evidenceSessionId = state.sessionId;
    let panel = msgEl.querySelector('.progress-card-panel');
    if (!panel) {
        panel = document.createElement('section');
        panel.className = 'progress-card-panel';
        const contentDiv = msgEl.querySelector('.message-content');
        if (contentDiv) contentDiv.insertAdjacentElement('afterend', panel);
        else msgEl.appendChild(panel);
    }
    const contract = card.iai.widget_contract;
    const generated = card.iai.generated_widget;
    const widgetId = String(contract.widget_id || card.id || '');
    const previous = state.progressWidgetHosts.get(widgetId);
    if (previous) window.removeEventListener('message', previous.onMessage);
    panel.dataset.revision = String(card.revision || 0);
    panel.dataset.iaiWidgetType = String(contract.widget_type || '');
    panel.innerHTML = '';
    const frame = document.createElement('iframe');
    frame.className = 'iai-progress-frame';
    frame.title = generated.title || 'Research progress';
    frame.setAttribute('sandbox', 'allow-scripts allow-forms');
    frame.setAttribute('referrerpolicy', 'no-referrer');
    frame.style.height = `${Math.max(240, Math.min(720, Number(generated.height) || 420))}px`;
    frame.srcdoc = buildProgressWidgetDocument(
        widgetId, generated, contract.display || {}, contract.actions || []
    );
    const status = document.createElement('p');
    status.className = 'progress-action-status';
    status.setAttribute('aria-live', 'polite');
    panel.append(frame, status);
    const onMessage = event => {
        if (event.source !== frame.contentWindow) return;
        const payload = event.data || {};
        if (String(payload.widgetId || '') !== widgetId) return;
        if (payload.type === 'iai_progress_evidence') {
            if (typeof payload.path === 'string' && payload.path.length > 0 && payload.path.length <= 500) {
                openProgressEvidenceDialog(evidenceSessionId, card.id, payload.path);
            }
            return;
        }
        if (payload.type === 'iai_widget_resize') {
            frame.style.height = `${Math.max(240, Math.min(720, Number(payload.height) || 420))}px`;
            return;
        }
        if (payload.type !== 'iai_progress_action') return;
        const action = String(payload.action || '');
        const actionContract = contract.actions?.find(item => item?.id === action);
        if (!actionContract) return;
        const values = payload.values && typeof payload.values === 'object'
            ? {...payload.values}
            : {};
        if (action === 'abort' && values.confirmed !== true) return;
        if (action === 'suggest') {
            const message = String(values.message || '');
            if (!message.trim() || message.length > Number(actionContract.max_length || 2000)) return;
            values.message = message;
        }
        if (action === 'request_details') {
            const query = values.query;
            if (actionContract.requires_text || query !== undefined) {
                if (typeof query !== 'string' || !query.trim()
                    || query.length > Math.min(2000, Number(actionContract.max_length || 2000))) return;
                values.query = query;
            }
        }
        if (!sendProgressActionReturn(card, action, values)) {
            status.textContent = 'Reconnect before using this action.';
            return;
        }
        status.textContent = action === 'suggest' ? 'Adjustment queued' : 'Returning to IAI...';
    };
    window.addEventListener('message', onMessage);
    state.progressWidgetHosts.set(widgetId, {frame, status, onMessage});
}

function openProgressEvidenceDialog(sessionId, reportId, path) {
    document.querySelector('.progress-evidence-dialog')?.close();
    const dialog = document.createElement('dialog');
    dialog.className = 'progress-evidence-dialog';
    const header = document.createElement('header');
    const title = document.createElement('h2');
    title.id = 'progress-evidence-title';
    title.textContent = path;
    dialog.setAttribute('aria-labelledby', title.id);
    const close = document.createElement('button');
    close.textContent = 'Close';
    close.addEventListener('click', () => dialog.close());
    const heading = document.createElement('div');
    heading.className = 'progress-evidence-heading';
    const eyebrow = document.createElement('span');
    eyebrow.className = 'progress-evidence-eyebrow';
    eyebrow.textContent = 'EVIDENCE / FILE VIEWER';
    heading.append(eyebrow, title);
    header.append(heading, close);
    const note = document.createElement('p');
    note.className = 'progress-evidence-source';
    const badge = document.createElement('span');
    badge.className = 'progress-evidence-badge';
    badge.textContent = 'Frozen · Read only';
    note.append(badge);
    const viewport = document.createElement('div');
    viewport.className = 'progress-evidence-scroll';
    viewport.tabIndex = 0;
    const text = document.createElement('pre');
    viewport.append(text);
    const status = document.createElement('p');
    status.setAttribute('role', 'status');
    const more = document.createElement('button');
    more.textContent = 'Load more';
    more.hidden = true;
    const footer = document.createElement('footer');
    footer.append(status, more);
    dialog.append(header, note, viewport, footer);
    document.body.append(dialog);
    const controller = new AbortController();
    dialog.addEventListener('close', () => { controller.abort(); dialog.remove(); });
    dialog.showModal();
    close.focus();
    let offset = 0;
    let loading = false;
    async function load() {
        if (loading || offset === null) return;
        loading = true;
        more.disabled = true;
        status.textContent = 'Loading frozen evidence…';
        try {
            const params = new URLSearchParams({path, offset:String(offset)});
            const response = await fetch(`/sessions/${encodeURIComponent(sessionId)}/progress/${encodeURIComponent(reportId)}/evidence?${params}`, {signal:controller.signal});
            if (!response.ok) throw new Error('This evidence is unavailable in the report’s snapshot.');
            const page = await response.json();
            text.append(document.createTextNode(page.content));
            offset = page.next_offset;
            more.hidden = offset === null;
            status.textContent = offset === null ? 'End of file' : 'Scroll to read more';
        } catch (error) {
            if (error.name !== 'AbortError') {
                status.textContent = error.message;
                more.hidden = false;
                more.textContent = 'Retry';
            }
        } finally { loading = false; more.disabled = false; }
    }
    more.addEventListener('click', load);
    viewport.addEventListener('scroll', () => {
        if (viewport.scrollTop + viewport.clientHeight >= viewport.scrollHeight - 80) load();
    });
    load();
}

function sendProgressActionReturn(card, action, values = {}) {
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) return false;
    const contract = card?.iai?.widget_contract;
    const actionContract = contract?.actions?.find(item => item?.id === action);
    if (!actionContract
        || !['iai-l1-core-module', 'iai-l0-core-protocol'].includes(contract.return_to)) return false;
    state.ws.send(JSON.stringify({
        type: 'progress_action_response',
        session_id: state.sessionId,
        progress_id: card.id,
        task_id: actionContract.task_id,
        snapshot_revision: card.revision,
        action,
        values,
        return_to: contract.return_to,
    }));
    return true;
}

function updateProgressActionState(data) {
    const progressId = String(data.progress_id || '');
    const host = state.progressWidgetHosts.get(progressId);
    if (!host) return;
    const terminal = data.action === 'abort';
    if (terminal) {
        host.frame.contentWindow?.postMessage({
            type: 'iai_progress_state', widgetId: progressId, enabled: false
        }, '*');
    }
    host.status.textContent = data.action === 'abort'
        ? 'Abort requested'
        : (data.action === 'suggest'
            ? 'Adjustment queued'
            : 'Generating detailed report...');
}

// Show error in conversation
function showError(errorMessage) {
    let assistantMsg = document.querySelector('.message.assistant.streaming');
    const deliveredAt = new Date().toISOString();
    
    if (assistantMsg) {
        assistantMsg.classList.remove('streaming');
        
        const statusDiv = assistantMsg.querySelector('.streaming-status');
        if (statusDiv) {
            statusDiv.remove();
        }
        
        const contentDiv = assistantMsg.querySelector('.message-content');
        contentDiv.innerHTML = `<span style="color: var(--error-color);">❌ Error: ${escapeHtml(errorMessage)}</span>`;
        const timeEl = assistantMsg.querySelector('.message-time');
        if (timeEl) {
            timeEl.textContent = formatMessageTime(deliveredAt);
        }
    }
    
    setActionButtonSend();
}

// Send message
async function sendMessage() {
    const content = messageInput.value.trim();
    
    if (!content) return;
    if (isSessionDeleted(state.sessionId)) leaveDeletedConversation();

    // ── ask_human response path ──
    // When the agent is waiting for user input via ask_human, the next
    // message from the user is sent as a response, not a new task.
    if (state.waitingForHumanInput) {
        // Add the user's answer to the chat
        const userMessage = createMessageElement('user', content);
        messagesContainer.appendChild(userMessage);
        state.messages.push({ role: 'user', content: content, timestamp: new Date().toISOString() });

        // Persist immediately — if the WS dies before the agent emits
        // its next event, the user's reply is still in the localStorage
        // history list when the page is refreshed.
        saveCurrentConversation();

        // Clear input and restore placeholder
        messageInput.value = '';
        messageInput.placeholder = 'Type your message... (Enter to send; Shift/Option+Enter for newline)';
        autoResizeTextarea();

        // Send response via WebSocket
        if (state.ws && state.ws.readyState === WebSocket.OPEN) {
            state.ws.send(JSON.stringify({
                type: 'ask_human_response',
                response: content,
            }));
        }

        // Update steps panel
        addStepItem('ask-human', '✅', 'User Responded', content.substring(0, 200));

        // Resume streaming state — the agent will continue execution
        state.waitingForHumanInput = false;
        state.isStreaming = true;
        setActionButtonStop();
        updateStepsStatus('running', 'Resuming...');

        scrollToBottom(true);
        return;
    }

    if (state.isStreaming) {
        sendSteerMessage(content);
        return;
    }
    
    // Clear welcome message if present
    const welcomeMessage = messagesContainer.querySelector('.welcome-message');
    if (welcomeMessage) {
        welcomeMessage.remove();
    }
    
    // Clear steps panel for new message
    clearStepsPanel();
    // Reset per-turn live indicators so a new task never shows a stale
    // plan / step from the previous one.
    state.currentPlan = null;
    state.currentTurnStep = null;
    state.subagentProgress.clear();
    state.subagentProgressTruncated = false;
    
    // Add user message
    const userMessage = createMessageElement('user', content);
    messagesContainer.appendChild(userMessage);
    
    state.messages.push({
        role: 'user',
        content: content,
        timestamp: new Date().toISOString()
    });

    // Save the conversation NOW — before sending to the server. Long
    // tasks (auto-research, deep-research) often outlive a single WS
    // session: laptop sleep, network blip, or an idle proxy can sever
    // the socket while the agent keeps running server-side. Previously
    // history was only persisted when the `final_result` event came
    // back through the WS, so a disconnect mid-task meant the chat
    // disappeared entirely on refresh. Persisting on send guarantees
    // the prompt is recoverable from localStorage no matter what.
    saveCurrentConversation();

    // Clear input
    messageInput.value = '';
    autoResizeTextarea();
    
    scrollToBottom(true);
    
    // Mark as streaming and switch to stop button
    state.isStreaming = true;
    setActionButtonStop();
    
    // Send via WebSocket if connected
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        console.log('Sending message with session ID:', state.sessionId);
        state.ws.send(JSON.stringify({ 
            task: content,
            session_id: state.sessionId  // Include session ID for file access
        }));
    } else {
        // WebSocket not open. The HTTP /run endpoint blocks without
        // streaming, which is exactly what produces the "Sending request
        // via HTTP..." stuck-panel symptom users complain about. Push
        // hard on reconnecting before we resort to it.
        addStepItem('status', '⏳', 'Reconnecting',
            'WebSocket disconnected — attempting to reconnect before sending...');
        let reconnected = false;
        for (let attempt = 1; attempt <= 6 && !reconnected; attempt++) {
            await new Promise(resolve => setTimeout(resolve, 1000));
            if (state.ws && state.ws.readyState === WebSocket.OPEN) {
                reconnected = true;
                break;
            }
            // Kick a fresh connect if the socket has fully closed and the
            // backoff timer hasn't fired yet (e.g. just woke from sleep).
            if (!state.ws || state.ws.readyState === WebSocket.CLOSED) {
                connectWebSocket();
            }
        }
        if (reconnected) {
            console.log('WebSocket reconnected, sending via WS');
            addStepItem('status', '✅', 'Reconnected',
                'WebSocket back online — sending request');
            state.ws.send(JSON.stringify({
                task: content,
                session_id: state.sessionId
            }));
        } else {
            // True fallback to non-streaming HTTP. Warn the user explicitly
            // — agent.run() blocks until the entire task is done so the
            // steps panel will not update in the meantime.
            console.warn('WebSocket still not connected, falling back to HTTP');
            addStepItem('status', '⚠️', 'No streaming',
                'WebSocket unavailable — using HTTP fallback. Steps panel will NOT update until the task completes (this can take minutes for long tasks).');
            setActionButtonSend();
            await sendMessageHTTP(content);
        }
    }
}

function appendReportReference(messageEl, reference) {
    const tag = document.createElement('button');
    tag.type = 'button';
    tag.className = 'file-chip-dense message-report-reference';
    const icon = document.querySelector('.upload-btn svg')?.cloneNode(true);
    if (icon) {
        icon.setAttribute('aria-hidden', 'true');
        icon.classList.add('report-attachment-icon');
        tag.appendChild(icon);
    }
    const label = document.createElement('span');
    label.textContent = `Report ${reference.label || reference.title || reference.id}`;
    tag.appendChild(label);
    tag.title = `Attached report: ${reference.title || reference.id}. Click to view.`;
    tag.addEventListener('click', () => {
        const report = [...messagesContainer.querySelectorAll('[data-progress-id]')]
            .find(node => node.dataset.progressId === reference.id);
        report?.scrollIntoView({behavior: 'smooth', block: 'start'});
    });
    messageEl.querySelector('.message-content').before(tag);
}

function receiveReportSteering(data) {
    if (!data.steering_id || typeof data.message !== 'string' || !data.report_reference?.id) return;
    if (state.messages.some(message => message.steeringId === data.steering_id)) return;
    const message = {
        role: 'user', content: data.message,
        timestamp: new Date((data.received_at || Date.now() / 1000) * 1000).toISOString(),
        steeringId: data.steering_id, reportReference: data.report_reference,
    };
    const element = createMessageElement('user', message.content, false, message.timestamp);
    appendReportReference(element, message.reportReference);
    messagesContainer.appendChild(element);
    state.messages.push(message);
    saveCurrentConversation();
    keepStreamingTurnLast();
    if (!data.replayed) {
        addStepItem('status', '↪', 'Steer queued', data.message.substring(0, 200));
        updateStepsStatus('running', 'Steer queued');
        scrollToBottom(true);
    }
}

function sendSteerMessage(content) {
    // Steering is a live amendment to the current task, not a new task.
    // Keep it in the transcript so refresh/reconnect preserves what the user
    // asked Copanion to change while work was in progress.
    const userMessage = createMessageElement('user', content);
    messagesContainer.appendChild(userMessage);
    state.messages.push({
        role: 'user',
        content: content,
        timestamp: new Date().toISOString()
    });
    saveCurrentConversation();

    messageInput.value = '';
    autoResizeTextarea();
    // Keep the in-progress turn below the user's steering message.
    keepStreamingTurnLast();
    scrollToBottom(true);

    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.ws.send(JSON.stringify({
            type: 'steer',
            message: content,
            session_id: state.sessionId
        }));
        addStepItem('status', '↪', 'Steering', content.substring(0, 200));
        updateStepsStatus('running', 'Steering...');
    } else {
        addStepItem('error', '❌', 'Steer failed',
            'WebSocket disconnected — reconnect before steering this running task.');
        showNotification('Reconnect before steering this task', 'error');
    }
}

// Send message via HTTP (fallback)
async function sendMessageHTTP(content) {
    updateConversationStatus('Processing...');
    updateStepsStatus('running', 'Processing...');
    addStepItem('status', '🚀', 'Starting', 'Sending request via HTTP...');
    
    try {
        const response = await fetch('/run', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ task: content })
        });
        
        const data = await response.json();
        
        if (data.success) {
            finishAssistantMessage(data.result, 0, 0);
            updateStepsStatus('idle', 'Completed');
            addStepItem('complete', '✅', 'Completed', 'Task completed successfully');
        } else {
            showError(data.error || 'Task failed');
            updateStepsStatus('idle', 'Error');
            addStepItem('error', '❌', 'Error', data.error || 'Task failed');
        }
    } catch (error) {
        showError(error.message);
        updateStepsStatus('idle', 'Error');
        addStepItem('error', '❌', 'Error', error.message);
    }
}

// Clear steps panel
function clearStepsPanel() {
    state.currentStepId = 0;
    state.lastThinkingStepId = null;
    state.lastThinkingContent = null;
    state.subagentProgress.clear();
    state.subagentProgressTruncated = false;
    stepsContainer.innerHTML = '';
    updateStepsStatus('idle', 'Ready');
}

// Clear conversation
function clearConversation() {
    // Save current conversation to history before clearing (if it has messages)
    if (state.messages.length > 0) {
        saveCurrentConversation();
    }
    
    // Reset state for new conversation
    clearProgressWidgetHosts();
    state.messages = [];
    state.currentConversationId = null;
    state.viewingHistory = false;
    state.waitingForHumanInput = false;
    messageInput.placeholder = 'Type your message... (Enter to send; Shift/Option+Enter for newline)';
    
    // A fresh conversation must not re-attach to the previous task.
    state.sessionId = generateSessionId();
    rememberSessionId(state.sessionId);
    console.log('New conversation session ID:', state.sessionId);
    // Detach from any previous session subscription on the server so its
    // in-flight events stop streaming into this fresh conversation.
    sendSubscribe();
    
    // Clear files in memory (new session has no files yet)
    state.uploadedFiles = [];
    renderUploadedFiles();

    // Reset the canvas Files tab so the new chat doesn't show the
    // previous conversation's workspace tree. closeCanvas() clears
    // state.canvasWorkspacePath, hides the refresh button, resets
    // the panel title back to "Garage", and switches the canvas to
    // the Steps tab. Without this, a user clicking "New Chat" sees
    // a fresh chat + cleared steps + stale file tree from the
    // previous task — confusing.
    closeCanvas();

    messagesContainer.innerHTML = `
        <div class="welcome-message">
            <div class="welcome-icon" aria-hidden="true">
                ${COPANION_LOGO_PAIR}
            </div>
            <p id="welcomeGreeting" class="welcome-greeting">${state.displayName ? `Hi, ${state.displayName}!` : ''}</p>
            <h2 id="welcomeTitle">Welcome to Copanion</h2>
            <p class="welcome-subtitle">Your intelligent assistant for complex tasks</p>
            <div class="capabilities-grid">
                <div class="capability-card" onclick="fillPrompt('general-chat')">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
                    <span>General Chat</span>
                </div>
                <div class="capability-card" onclick="fillPrompt('web-search')">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>
                    <span>Web Search</span>
                </div>
                <div class="capability-card" onclick="fillPrompt('schedule-task')">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
                    <span>Schedule Task</span>
                </div>
                <div class="capability-card" onclick="fillPrompt('auto-research')">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg>
                    <span>Auto Research</span>
                </div>
                <div class="capability-card" onclick="fillPrompt('image-generation')">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>
                    <span>Image Generation</span>
                </div>
            </div>
            <p class="welcome-hint">Type a message below to get started</p>
        </div>
    `;
    
    // Clear steps panel
    stepsContainer.innerHTML = `
        <div class="steps-empty">
            <div class="steps-empty-icon">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
            </div>
            <p>Garage steps will appear here when processing a task.</p>
            <p class="steps-empty-hint">Tool calls, reasoning, and execution details.</p>
        </div>
    `;
    updateStepsStatus('idle', 'Idle');
    
    // Update history list to show no active conversation
    renderHistoryList();
    
    // Nothing is cleared on the server. The next message goes out under a new
    // session id and the server keeps one context per session, so a new chat
    // starts empty by itself. Posting to /context/clear here emptied the
    // context of the conversation being left: coming back to it, the agent had
    // forgotten it, and a task still running in it lost what it had done.
}

// Scroll to bottom of messages
function isNearChatBottom(threshold = 140) {
    const el = messagesContainer;
    if (!el) return true;
    return (el.scrollHeight - el.scrollTop - el.clientHeight) <= threshold;
}

let _chatScrollListenerAttached = false;
function ensureChatScrollListener() {
    if (_chatScrollListenerAttached || !messagesContainer) return;
    _chatScrollListenerAttached = true;
    // Remember whether the user is parked at the bottom. While they have
    // scrolled up to read history we must NOT yank them back down every time
    // the in-progress "progress turn" bubble updates.
    messagesContainer.addEventListener('scroll', () => {
        state.stickToBottom = isNearChatBottom();
    }, { passive: true });
}

// Auto-scroll the chat to the bottom — but only when the user is already at
// the bottom (so reading history isn't interrupted). Pass force=true for
// explicit user actions (sending/steering, opening a conversation) where
// jumping to the latest message is expected.
function scrollToBottom(force = false) {
    ensureChatScrollListener();
    if (force || state.stickToBottom !== false) {
        messagesContainer.scrollTop = messagesContainer.scrollHeight;
    }
}

// Scroll steps panel to bottom
function scrollStepsToBottom() {
    stepsContainer.scrollTop = stepsContainer.scrollHeight;
}

// ==================== File Upload Functions ====================

// Get file icon based on file type
function getFileIcon(filename) {
    const ext = filename.split('.').pop().toLowerCase();
    const icons = {
        // Documents
        'pdf': '📄',
        'doc': '📝',
        'docx': '📝',
        // Spreadsheets
        'xls': '📊',
        'xlsx': '📊',
        'csv': '📊',
        // Images
        'png': '🖼️',
        'jpg': '🖼️',
        'jpeg': '🖼️',
        'gif': '🖼️',
        'bmp': '🖼️',
        'webp': '🖼️',
        // Code
        'py': '🐍',
        'js': '📜',
        'ts': '📜',
        'html': '🌐',
        'css': '🎨',
        'json': '📋',
        // Text
        'txt': '📄',
        'md': '📝',
    };
    return icons[ext] || '📎';
}

// Show upload progress
function showUploadProgress(current, total, fileName) {
    const container = document.getElementById('uploadProgressContainer');
    const bar = document.getElementById('uploadProgressBar');
    const text = document.getElementById('uploadProgressText');
    
    if (!container) return;
    
    container.classList.add('active');
    const percentage = Math.round((current / total) * 100);
    bar.style.setProperty('--progress', `${percentage}%`);
    text.textContent = `${fileName} (${current}/${total})`;
}

// Hide upload progress
function hideUploadProgress() {
    const container = document.getElementById('uploadProgressContainer');
    if (container) {
        container.classList.remove('active');
    }
    const inline = document.getElementById('summaryProgressInline');
    if (inline) inline.hidden = true;
}

// Handle file selection from input
function handleFileSelect(event) {
    const files = event.target.files;
    if (files.length > 0) {
        uploadFiles(Array.from(files));
    }
    // Reset input so same file can be selected again
    event.target.value = '';
}

// ---------- Bulk-upload orchestration (parallel + cancellable) ----------
const UPLOAD_CONCURRENCY = 4;

// Active bulk-upload bookkeeping. Reset between bulk runs.
state._uploadCtrl = state._uploadCtrl || {
    active: false,
    cancelled: false,
    inflight: new Set(),       // XHRs currently uploading
    total: 0,
    completed: 0,
    failed: [],                // [{ file: File, error: string }]
};

// Upload files to server with progress tracking (parallel, cancellable)
async function uploadFiles(files) {
    if (!files || files.length === 0) return;

    // If a previous run is still active, merge into it
    const ctrl = state._uploadCtrl;
    if (ctrl.active) {
        ctrl.total += files.length;
    } else {
        ctrl.active = true;
        ctrl.cancelled = false;
        ctrl.inflight = new Set();
        ctrl.total = files.length;
        ctrl.completed = 0;
        ctrl.failed = [];
    }

    showAggregateProgress();

    const queue = files.slice();
    const workers = [];
    const workerCount = Math.min(UPLOAD_CONCURRENCY, queue.length);

    for (let i = 0; i < workerCount; i++) {
        workers.push((async () => {
            while (queue.length > 0 && !ctrl.cancelled) {
                const file = queue.shift();
                try {
                    const formData = new FormData();
                    formData.append('file', file);
                    formData.append('session_id', state.sessionId);
                    const result = await uploadFileWithProgress(formData, file);
                    if (result && result.success) {
                        state.uploadedFiles.push(result.file);
                    } else {
                        const msg = (result && result.message) || 'Upload failed';
                        ctrl.failed.push({ file, error: msg });
                    }
                } catch (error) {
                    if (!ctrl.cancelled) {
                        ctrl.failed.push({ file, error: error.message || String(error) });
                    }
                } finally {
                    ctrl.completed++;
                    updateAggregateProgress();
                    // Live-update the chip list every few files so the user sees activity
                    if (ctrl.completed % 5 === 0 || ctrl.completed === ctrl.total) {
                        renderUploadedFiles();
                    }
                }
            }
        })());
    }

    await Promise.all(workers);

    hideUploadProgress();

    const successCount = ctrl.completed - ctrl.failed.length;
    if (ctrl.cancelled) {
        showNotification(
            `Upload cancelled · ${successCount} uploaded, ${ctrl.total - ctrl.completed} skipped`,
            'info'
        );
    } else if (ctrl.failed.length > 0) {
        showUploadErrorsBar(ctrl.failed.length);
        showNotification(
            `${successCount} uploaded, ${ctrl.failed.length} failed`,
            ctrl.failed.length > successCount ? 'error' : 'info'
        );
    } else if (successCount > 0) {
        showNotification(`${successCount} file(s) uploaded successfully`, 'success');
    }

    // Final render
    renderUploadedFiles();

    // Mark inactive (but keep `failed` so user can retry)
    ctrl.active = false;
    ctrl.inflight.clear();
}

// Per-file XHR upload (registers itself in ctrl.inflight so cancel works)
function uploadFileWithProgress(formData, file) {
    return new Promise((resolve, reject) => {
        const ctrl = state._uploadCtrl;
        if (ctrl.cancelled) {
            reject(new Error('cancelled'));
            return;
        }
        const xhr = new XMLHttpRequest();
        ctrl.inflight.add(xhr);

        xhr.addEventListener('load', () => {
            ctrl.inflight.delete(xhr);
            if (xhr.status >= 200 && xhr.status < 300) {
                try { resolve(JSON.parse(xhr.responseText)); }
                catch (e) { reject(new Error('Invalid response')); }
            } else {
                reject(new Error(`HTTP ${xhr.status}`));
            }
        });
        xhr.addEventListener('error', () => {
            ctrl.inflight.delete(xhr);
            reject(new Error('Network error'));
        });
        xhr.addEventListener('abort', () => {
            ctrl.inflight.delete(xhr);
            reject(new Error('cancelled'));
        });

        xhr.open('POST', '/files/upload');
        xhr.send(formData);
    });
}

// Aggregated progress (replaces per-file rolling line)
function showAggregateProgress() {
    const container = document.getElementById('uploadProgressContainer');
    if (!container) return;
    container.classList.add('active');
    updateAggregateProgress();
}

function updateAggregateProgress() {
    const ctrl = state._uploadCtrl;
    const bar = document.getElementById('uploadProgressBar');
    const text = document.getElementById('uploadProgressText');
    const inline = document.getElementById('summaryProgressInline');
    if (!bar || !text || !ctrl) return;
    const pct = ctrl.total > 0 ? Math.round((ctrl.completed / ctrl.total) * 100) : 0;
    bar.style.setProperty('--progress', `${pct}%`);
    text.textContent = `Uploading ${ctrl.completed} / ${ctrl.total} · ${pct}%`;
    // Mirror in the always-visible summary strip so the user sees activity
    // even when the drawer is collapsed.
    if (inline) {
        if (ctrl.active) {
            inline.hidden = false;
            inline.textContent = `· uploading ${ctrl.completed}/${ctrl.total} (${pct}%)`;
        } else {
            inline.hidden = true;
        }
    }
}

// Cancel any in-flight uploads (button in progress bar)
function cancelActiveUploads() {
    const ctrl = state._uploadCtrl;
    if (!ctrl || !ctrl.active) return;
    ctrl.cancelled = true;
    for (const xhr of Array.from(ctrl.inflight)) {
        try { xhr.abort(); } catch (_) {}
    }
}

// ---------- Failed-upload bar ----------
function showUploadErrorsBar(count) {
    const bar = document.getElementById('uploadErrorsBar');
    const text = document.getElementById('uploadErrorsText');
    if (!bar || !text) return;
    text.textContent = `${count} upload${count === 1 ? '' : 's'} failed`;
    bar.hidden = false;
    // Refresh the Details-button badge in the always-visible strip
    renderUploadedFiles();
}

function dismissUploadErrors() {
    const bar = document.getElementById('uploadErrorsBar');
    if (bar) bar.hidden = true;
    state._uploadCtrl.failed = [];
    renderUploadedFiles();
}

function showUploadErrorsDetail() {
    const failed = (state._uploadCtrl && state._uploadCtrl.failed) || [];
    if (failed.length === 0) return;
    const lines = failed.slice(0, 25).map(f => `• ${f.file.name} — ${f.error}`);
    if (failed.length > 25) lines.push(`… and ${failed.length - 25} more`);
    alert(`Failed uploads (${failed.length}):\n\n` + lines.join('\n'));
}

function retryFailedUploads() {
    const failed = (state._uploadCtrl && state._uploadCtrl.failed) || [];
    if (failed.length === 0) return;
    const files = failed.map(f => f.file);
    state._uploadCtrl.failed = [];
    dismissUploadErrors();
    uploadFiles(files);
}

// Show notification toast
function showNotification(message, type = 'info') {
    // Remove existing notification
    const existing = document.querySelector('.upload-notification');
    if (existing) existing.remove();
    
    const notification = document.createElement('div');
    notification.className = `upload-notification ${type}`;
    notification.innerHTML = `
        <span class="notification-icon">${type === 'success' ? '✓' : type === 'error' ? '✕' : 'ℹ'}</span>
        <span class="notification-text">${message}</span>
    `;
    document.body.appendChild(notification);
    
    // Trigger animation
    setTimeout(() => notification.classList.add('show'), 10);
    
    // Remove after 3 seconds
    setTimeout(() => {
        notification.classList.remove('show');
        setTimeout(() => notification.remove(), 300);
    }, 3000);
}

// ---------- Always-collapsed render: one strip + on-demand drawer ----------

// Drawer / filter UI state
state._filesUi = state._filesUi || {
    drawerOpen: false,
    search: '',
    sort: 'time-desc',
    selectMode: false,
    selected: new Set(),   // names of selected files
};

function _escHtml(s) {
    return String(s).replace(/[&<>"']/g, c => (
        { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
    ));
}

function _totalFileSize() {
    return state.uploadedFiles.reduce((s, f) => s + (f.size || 0), 0);
}

function _failedCount() {
    return (state._uploadCtrl && state._uploadCtrl.failed)
        ? state._uploadCtrl.failed.length : 0;
}

// Render the small "session: …abc123" badge in the files summary bar.
// Historical note: this badge used to be visible. It was removed in favour
// of restoring Canvas to the historical workspace on `loadConversation`
// (a stronger signal than a tiny session-id chip). The function is kept
// as a no-op so existing call sites stay safe; remove fully once we are
// sure no extension/customisation depends on it.
function renderSessionBadge() {
    const badge = document.getElementById('sessionIdBadge');
    if (badge) badge.hidden = true;
}

// Render the always-visible summary strip + (if open) drawer contents.
function renderUploadedFiles() {
    const area = document.getElementById('fileUploadArea');
    const summaryBar = document.getElementById('filesSummaryBar');
    const drawer = document.getElementById('filesDrawer');
    if (!area || !summaryBar || !drawer) return;

    const count = state.uploadedFiles.length;

    // Prune select-state to existing files
    if (state._filesUi.selected.size > 0) {
        const names = new Set(state.uploadedFiles.map(f => f.name));
        for (const n of Array.from(state._filesUi.selected)) {
            if (!names.has(n)) state._filesUi.selected.delete(n);
        }
    }

    // Summary text
    const countEl = document.getElementById('filesSummaryCount');
    const sepEl = document.getElementById('filesSummarySep');
    const sizeEl = document.getElementById('filesSummarySize');
    if (countEl) {
        countEl.textContent = count === 0
            ? 'No files attached'
            : `${count} file${count === 1 ? '' : 's'} attached`;
    }
    if (sepEl && sizeEl) {
        if (count > 0) {
            sepEl.hidden = false;
            sizeEl.hidden = false;
            sizeEl.textContent = formatFileSize(_totalFileSize());
        } else {
            sepEl.hidden = true;
            sizeEl.hidden = true;
        }
    }

    // Drawer title
    const drawerTitle = document.getElementById('filesDrawerTitle');
    if (drawerTitle) drawerTitle.textContent = `Attached files (${count})`;

    // Session-id badge — see notes in renderSessionBadge().
    renderSessionBadge();

    // Error badge on Details button
    const badge = document.getElementById('detailsErrorBadge');
    const fc = _failedCount();
    if (badge) {
        if (fc > 0) {
            badge.hidden = false;
            badge.textContent = String(fc);
        } else {
            badge.hidden = true;
        }
    }

    // Drawer visibility (auto-close if no files AND no failures)
    const wantOpen = state._filesUi.drawerOpen && (count > 0 || fc > 0);
    state._filesUi.drawerOpen = wantOpen;
    drawer.hidden = !wantOpen;
    area.classList.toggle('drawer-open', wantOpen);
    if (wantOpen) renderFilesDrawer();
}

function renderFilesDrawer() {
    const list = document.getElementById('filesDrawerList');
    const emptyEl = document.getElementById('filesDrawerEmpty');
    if (!list) return;

    const ui = state._filesUi;
    const q = ui.search.trim().toLowerCase();
    let files = state.uploadedFiles.map((f, i) => ({ f, i }));
    if (q) {
        files = files.filter(({ f }) => f.name.toLowerCase().includes(q));
    }

    // Sort
    const cmp = {
        'time-desc': (a, b) => b.i - a.i,
        'time-asc':  (a, b) => a.i - b.i,
        'name-asc':  (a, b) => a.f.name.localeCompare(b.f.name),
        'name-desc': (a, b) => b.f.name.localeCompare(a.f.name),
        'size-desc': (a, b) => (b.f.size || 0) - (a.f.size || 0),
        'size-asc':  (a, b) => (a.f.size || 0) - (b.f.size || 0),
        'type':      (a, b) => {
            const ea = (a.f.name.split('.').pop() || '').toLowerCase();
            const eb = (b.f.name.split('.').pop() || '').toLowerCase();
            return ea.localeCompare(eb) || a.f.name.localeCompare(b.f.name);
        },
    }[ui.sort] || ((a, b) => b.i - a.i);
    files.sort(cmp);

    if (files.length === 0) {
        list.innerHTML = '';
        if (emptyEl) {
            emptyEl.hidden = false;
            emptyEl.textContent = state.uploadedFiles.length === 0
                ? 'No files attached.'
                : 'No files match your search.';
        }
    } else {
        if (emptyEl) emptyEl.hidden = true;
        list.innerHTML = files.map(({ f, i }) => {
            const selected = ui.selected.has(f.name);
            return `
                <div class="file-chip-dense${selected ? ' selected' : ''}" title="${_escHtml(f.name)} · ${formatFileSize(f.size)}">
                    ${ui.selectMode
                        ? `<input type="checkbox" class="chip-check" ${selected ? 'checked' : ''} onclick="toggleFileSelected('${_escAttr(f.name)}')">`
                        : `<span class="chip-icon">${getFileIcon(f.name)}</span>`}
                    <span class="chip-name"><span>${_escHtml(f.name)}</span></span>
                    <span class="chip-size">${formatFileSize(f.size)}</span>
                    <button class="chip-remove" onclick="removeFile(${i})" title="Remove file">×</button>
                </div>
            `;
        }).join('');
    }

    // Bulk-delete button visibility
    const bulkBtn = document.getElementById('filesBulkDeleteBtn');
    const countEl = document.getElementById('filesBulkDeleteCount');
    if (bulkBtn && countEl) {
        if (ui.selectMode && ui.selected.size > 0) {
            bulkBtn.hidden = false;
            countEl.textContent = String(ui.selected.size);
        } else {
            bulkBtn.hidden = true;
        }
    }
    const selBtn = document.getElementById('filesSelectModeBtn');
    if (selBtn) selBtn.classList.toggle('active', ui.selectMode);
}

function _escAttr(s) {
    return String(s).replace(/['"\\]/g, '\\$&');
}

function toggleFilesDrawer() {
    state._filesUi.drawerOpen = !state._filesUi.drawerOpen;
    renderUploadedFiles();
    // Focus search when opening
    if (state._filesUi.drawerOpen) {
        const input = document.getElementById('filesSearchInput');
        if (input) setTimeout(() => input.focus(), 50);
    }
}

function closeFilesDrawer() {
    if (!state._filesUi.drawerOpen) return;
    state._filesUi.drawerOpen = false;
    renderUploadedFiles();
}

function handleFilesSearch(event) {
    state._filesUi.search = event.target.value || '';
    renderFilesDrawer();
}

function handleFilesSort(event) {
    state._filesUi.sort = event.target.value;
    renderFilesDrawer();
}

function toggleFilesSelectMode() {
    state._filesUi.selectMode = !state._filesUi.selectMode;
    if (!state._filesUi.selectMode) state._filesUi.selected.clear();
    renderFilesDrawer();
}

function toggleFileSelected(name) {
    if (state._filesUi.selected.has(name)) state._filesUi.selected.delete(name);
    else state._filesUi.selected.add(name);
    renderFilesDrawer();
}

async function bulkDeleteSelectedFiles() {
    const names = Array.from(state._filesUi.selected);
    if (names.length === 0) return;
    if (!confirm(`Remove ${names.length} selected file(s)?`)) return;

    let removed = 0;
    for (const name of names) {
        try {
            const resp = await fetch(`/files/${encodeURIComponent(name)}?session_id=${state.sessionId}`, { method: 'DELETE' });
            if (resp.ok) {
                const idx = state.uploadedFiles.findIndex(f => f.name === name);
                if (idx !== -1) state.uploadedFiles.splice(idx, 1);
                removed++;
            }
        } catch (e) {
            console.error('Bulk delete failed for', name, e);
        }
    }
    state._filesUi.selected.clear();
    state._filesUi.selectMode = false;
    renderUploadedFiles();
    if (removed > 0) showNotification(`Removed ${removed} file(s)`, 'success');
}

function confirmClearUploadedFiles() {
    const count = state.uploadedFiles.length;
    if (count === 0) return;
    if (!confirm(`Remove all ${count} attached file(s)?`)) return;
    clearUploadedFiles();
}

// Remove a specific file
async function removeFile(index) {
    const file = state.uploadedFiles[index];
    if (!file) return;
    
    try {
        const response = await fetch(`/files/${encodeURIComponent(file.name)}?session_id=${state.sessionId}`, {
            method: 'DELETE',
        });
        
        if (response.ok) {
            state.uploadedFiles.splice(index, 1);
            renderUploadedFiles();
        } else {
            console.error('Failed to delete file');
        }
    } catch (error) {
        console.error('Error deleting file:', error);
    }
}

// Clear all uploaded files
async function clearUploadedFiles() {
    try {
        await fetch(`/files/clear?session_id=${state.sessionId}`, {
            method: 'POST',
        });
        
        state.uploadedFiles = [];
        state._filesUi.selected.clear();
        state._filesUi.selectMode = false;
        renderUploadedFiles();
        showNotification('All files removed', 'success');
    } catch (error) {
        console.error('Error clearing files:', error);
    }
}

// Load files from server
async function loadUploadedFiles() {
    try {
        const response = await fetch(`/files?session_id=${state.sessionId}`);
        const result = await response.json();
        state.uploadedFiles = result.files || [];
        renderUploadedFiles();
    } catch (error) {
        console.error('Error loading files:', error);
    }
}

// Format file size for display
function formatFileSize(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

// Get file icon based on extension
function getFileIcon(filename) {
    const ext = filename.split('.').pop().toLowerCase();
    const icons = {
        'pdf': '📄',
        'doc': '📝', 'docx': '📝',
        'xls': '📊', 'xlsx': '📊', 'csv': '📊',
        'ppt': '📽️', 'pptx': '📽️',
        'txt': '📃', 'md': '📃',
        'json': '📋', 'xml': '📋',
        'py': '🐍', 'js': '📜', 'ts': '📜', 'html': '🌐', 'css': '🎨',
        'jpg': '🖼️', 'jpeg': '🖼️', 'png': '🖼️', 'gif': '🖼️', 'svg': '🖼️',
        'zip': '📦', 'tar': '📦', 'gz': '📦', 'rar': '📦',
    };
    return icons[ext] || '📎';
}

// Setup drag and drop for file upload
function setupDragAndDrop() {
    let dragCounter = 0;
    const titleEl = document.getElementById('dragOverlayTitle');
    const subtitleEl = document.getElementById('dragOverlaySubtitle');

    function _setDragHint(items) {
        if (!titleEl || !subtitleEl) return;
        const n = items ? items.length : 0;
        if (n > 0) {
            titleEl.textContent = `Drop ${n} item${n === 1 ? '' : 's'} to attach`;
            subtitleEl.textContent = 'Folders will be expanded recursively';
        } else {
            titleEl.textContent = 'Drop files here';
            subtitleEl.textContent = 'Files and folders will be uploaded for the agent to access';
        }
    }

    document.addEventListener('dragenter', (e) => {
        // Only react to drags that actually carry files (not text selections, etc.)
        const types = e.dataTransfer && e.dataTransfer.types;
        if (!types || !Array.prototype.includes.call(types, 'Files')) return;
        e.preventDefault();
        dragCounter++;
        if (dragOverlay) {
            _setDragHint(e.dataTransfer.items);
            dragOverlay.classList.add('active');
        }
    });
    
    document.addEventListener('dragleave', (e) => {
        e.preventDefault();
        dragCounter--;
        if (dragCounter <= 0) {
            dragCounter = 0;
            if (dragOverlay) dragOverlay.classList.remove('active');
        }
    });
    
    document.addEventListener('dragover', (e) => {
        e.preventDefault();
    });
    
    document.addEventListener('drop', async (e) => {
        e.preventDefault();
        dragCounter = 0;
        if (dragOverlay) dragOverlay.classList.remove('active');

        const dt = e.dataTransfer;
        if (!dt) return;

        // Prefer the DataTransferItemList API so we can recurse into folders.
        const items = dt.items;
        let files = [];
        if (items && items.length > 0 && typeof items[0].webkitGetAsEntry === 'function') {
            const entries = [];
            for (let i = 0; i < items.length; i++) {
                const entry = items[i].webkitGetAsEntry && items[i].webkitGetAsEntry();
                if (entry) entries.push(entry);
            }
            try {
                files = await collectFilesFromEntries(entries);
            } catch (err) {
                console.warn('Folder traversal failed, falling back to flat file list:', err);
                files = Array.from(dt.files || []);
            }
        } else {
            files = Array.from(dt.files || []);
        }

        if (files.length === 0) return;

        if (files.length > 50) {
            const ok = confirm(`You are about to upload ${files.length} files. Continue?`);
            if (!ok) return;
        }
        uploadFiles(files);
    });
}

// Recursively walk a list of FileSystemEntry objects and return a flat
// array of File objects. Used for folder drag-drop. Soft-caps total files
// to avoid runaway traversal on huge directories.
const MAX_DROP_FILES = 5000;
async function collectFilesFromEntries(entries) {
    const out = [];

    async function walk(entry, prefix = '') {
        if (!entry) return;
        if (out.length >= MAX_DROP_FILES) return;
        if (entry.isFile) {
            await new Promise((resolve) => {
                entry.file(
                    (file) => {
                        // Tag with relative path so the user can see folder structure.
                        // Note: backend currently stores by basename — this is purely
                        // for display in the failed-uploads alert.
                        try { Object.defineProperty(file, '_relPath', { value: prefix + file.name }); } catch (_) {}
                        out.push(file);
                        resolve();
                    },
                    () => resolve(),
                );
            });
        } else if (entry.isDirectory) {
            const reader = entry.createReader();
            // readEntries returns at most 100 entries per call; loop until empty.
            let batch;
            do {
                batch = await new Promise((resolve) => reader.readEntries(resolve, () => resolve([])));
                for (const child of batch) {
                    if (out.length >= MAX_DROP_FILES) break;
                    await walk(child, prefix + entry.name + '/');
                }
            } while (batch.length > 0 && out.length < MAX_DROP_FILES);
        }
    }

    for (const entry of entries) {
        if (out.length >= MAX_DROP_FILES) break;
        await walk(entry);
    }

    if (out.length >= MAX_DROP_FILES) {
        showNotification(`Folder is very large — only the first ${MAX_DROP_FILES} files will be uploaded`, 'info');
    }
    return out;
}

// Close the floating files-drawer popover on outside-click or Escape.
function setupFilesDrawerDismiss() {
    document.addEventListener('mousedown', (e) => {
        if (!state._filesUi || !state._filesUi.drawerOpen) return;
        const area = document.getElementById('fileUploadArea');
        if (area && !area.contains(e.target)) {
            closeFilesDrawer();
        }
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && state._filesUi && state._filesUi.drawerOpen) {
            closeFilesDrawer();
        }
    });
}

// ==================== Token Usage Panel ====================

function openTokenUsage() {
    document.getElementById('tokenModalOverlay').classList.add('active');
    loadTokenUsage();
}

function closeTokenUsage(event) {
    if (event && event.target !== document.getElementById('tokenModalOverlay')) return;
    document.getElementById('tokenModalOverlay').classList.remove('active');
}

async function loadTokenUsage() {
    const days = document.getElementById('tokenDaysSelect').value;
    const body = document.getElementById('tokenModalBody');
    body.innerHTML = '<div class="token-loading">Loading...</div>';

    try {
        const res = await fetch(`/token-usage?days=${days}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        renderTokenUsage(data);
    } catch (e) {
        body.innerHTML = `<div class="token-loading" style="color:var(--error-color)">Failed to load: ${e.message}</div>`;
    }
}

function formatTokenCount(n) {
    if (n >= 1_000_000) return (n / 1_000_000).toFixed(1) + 'M';
    if (n >= 1_000) return (n / 1_000).toFixed(1) + 'K';
    return n.toString();
}

function formatCost(usd) {
    if (usd >= 1) return '$' + usd.toFixed(2);
    if (usd >= 0.01) return '$' + usd.toFixed(3);
    if (usd > 0) return '$' + usd.toFixed(4);
    return '$0.00';
}

function renderTokenUsage(data) {
    const body = document.getElementById('tokenModalBody');
    const { daily, total } = data;
    const cacheRate = total.input_tokens > 0
        ? ((total.cached_input_tokens || 0) / total.input_tokens * 100).toFixed(1)
        : '0.0';
    const hasCost = (total.estimated_cost || 0) > 0;

    // Summary cards — 2 rows
    let html = `<div class="token-summary" style="grid-template-columns:repeat(4,1fr)">
        ${hasCost ? `<div class="token-card">
            <div class="token-card-value">${formatCost(total.estimated_cost || 0)}</div>
            <div class="token-card-label">Estimated Cost</div>
        </div>` : ''}
        <div class="token-card">
            <div class="token-card-value">${formatTokenCount(total.input_tokens)}</div>
            <div class="token-card-label">Input Tokens</div>
        </div>
        <div class="token-card">
            <div class="token-card-value">${formatTokenCount(total.output_tokens)}</div>
            <div class="token-card-label">Output Tokens</div>
        </div>
        <div class="token-card">
            <div class="token-card-value">${total.request_count.toLocaleString()}</div>
            <div class="token-card-label">Requests</div>
        </div>
        <div class="token-card">
            <div class="token-card-value">${formatTokenCount(total.cached_input_tokens || 0)}</div>
            <div class="token-card-label">Cached Input</div>
        </div>
        <div class="token-card">
            <div class="token-card-value">${cacheRate}%</div>
            <div class="token-card-label">Cache Hit Rate</div>
        </div>
        <div class="token-card">
            <div class="token-card-value">${formatTokenCount(total.reasoning_tokens || 0)}</div>
            <div class="token-card-label">Reasoning Tokens</div>
        </div>
        <div class="token-card">
            <div class="token-card-value">${formatTokenCount(total.cache_creation_tokens || 0)}</div>
            <div class="token-card-label">Cache Creation</div>
        </div>
    </div>`;

    if (daily.length === 0) {
        html += '<div class="token-loading">No usage data yet.</div>';
        body.innerHTML = html;
        return;
    }

    // Chart
    const maxTokens = Math.max(...daily.map(d => Math.max(d.input_tokens, d.output_tokens)), 1);
    html += '<div class="token-chart-container"><div class="token-chart">';

    for (const d of daily) {
        const inputPct = (d.input_tokens / maxTokens * 100).toFixed(1);
        const outputPct = (d.output_tokens / maxTokens * 100).toFixed(1);
        const dateLabel = d.date.slice(5); // MM-DD
        const dailyCacheRate = d.input_tokens > 0
            ? ((d.cached_input_tokens || 0) / d.input_tokens * 100).toFixed(0)
            : '0';
        const costLine = (d.estimated_cost || 0) > 0 ? `\nCost: ${formatCost(d.estimated_cost)}` : '';
        html += `<div class="token-chart-col" title="${d.date}\nInput: ${d.input_tokens.toLocaleString()} (${dailyCacheRate}% cached)\nOutput: ${d.output_tokens.toLocaleString()}\nReasoning: ${(d.reasoning_tokens || 0).toLocaleString()}\nRequests: ${d.request_count}${costLine}">
            <div class="token-chart-bars">
                <div class="token-bar token-bar-input" style="height:${inputPct}%"></div>
                <div class="token-bar token-bar-output" style="height:${outputPct}%"></div>
            </div>
            <div class="token-chart-label">${dateLabel}</div>
        </div>`;
    }
    html += '</div></div>';

    // Legend
    html += `<div class="token-chart-legend">
        <span class="token-legend-item"><span class="token-legend-dot token-bar-input"></span> Input</span>
        <span class="token-legend-item"><span class="token-legend-dot token-bar-output"></span> Output</span>
    </div>`;

    // Table
    html += `<div class="token-table-wrap"><table class="token-table">
        <thead><tr><th>Date</th><th>Input</th><th>Cached</th><th>Output</th><th>Reasoning</th><th>Reqs</th>${hasCost ? '<th>Cost</th>' : ''}</tr></thead><tbody>`;
    for (const d of [...daily].reverse()) {
        html += `<tr>
            <td>${d.date}</td>
            <td>${d.input_tokens.toLocaleString()}</td>
            <td>${(d.cached_input_tokens || 0).toLocaleString()}</td>
            <td>${d.output_tokens.toLocaleString()}</td>
            <td>${(d.reasoning_tokens || 0).toLocaleString()}</td>
            <td>${d.request_count}</td>
            ${hasCost ? `<td>${formatCost(d.estimated_cost || 0)}</td>` : ''}
        </tr>`;
    }
    html += '</tbody></table></div>';

    body.innerHTML = html;
}
