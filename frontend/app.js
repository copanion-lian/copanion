// Chat application state
const state = {
    messages: [],
    progressWidgetHosts: new Map(),
    iaiWidgetHosts: new Map(),
    isStreaming: false,
    waitingForHumanInput: false,  // True when ask_human is waiting for user response
    pendingQuestionId: '',  // The question the reply box answers (server's question_id)
    stopRequested: false,         // Stop was pressed and the run has not ended yet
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
    // The right panel (the open files) starts closed.
    stepsPanelVisible: false,
    // When the current task started (ms), for the "Working for 12s" label.
    turnStartedAt: null,
    turnModel: null,              // {model, effort} the running task reported
    // Last text shown on the live status line; reused when the live turn is
    // re-created below a message that arrived mid-task.
    lastStatus: '',
    canvasWorkspacePath: '',  // relative path under FILE_BASE_PATH
    // The folder was named by the server as the task's own, and nothing the
    // task made has been seen in it yet.
    canvasRootAnnounced: false,
    // The folder restoreTurnFiles opened as its conversation came on screen,
    // until the call that opens it a moment later has come by.
    canvasReopened: '',
    canvasViewerFile: null,   // currently viewed file path
    canvasViewerRaw: '',      // raw content of viewed file
    // Files Copanion wrote during the running turn, and the file listing
    // from before it started. Together they say which files to offer under
    // the reply.
    turnFiles: new Map(),
    turnTreeBefore: null,
    turnTreeRoot: '',
    // When the task of that turn began, by the server's clock (seconds); 0
    // while that is not known.
    turnSince: 0,
    // This page knows how the turn began (it sent the task, or it found the
    // notes above in the browser's storage) and keeps the notes there.
    turnHeld: false,
    // Editor state (Phase 1+2)
    editorMode: 'view',       // 'view' | 'edit'
    editorDirty: false,       // unsaved changes exist
    editorBaseMtime: null,    // mtime ISO string when file was opened
    editorConflict: null,     // { serverContent, serverMtime } if conflict detected
    editorInstance: null,      // CodeMirror EditorView instance
    editorFileType: '',        // file extension for syntax highlighting
    editorEditable: false,     // whether file type supports editing
    currentPlan: null,
    currentTurnStep: null,
    // Calls that were still running when the live turn was split to let a
    // message in; the bubble that continues the turn takes them over.
    carriedCalls: null,
    subagentProgress: new Map(),
    theme: document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light',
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
    // How far into the server's event stream the thread on screen goes:
    // {sessionId, streamId, seq}. See "What this tab has taken in" below.
    seen: null,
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
    window.Activity?.refresh();
    if (!state.sessionId) return;
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) return;
    const cursor = seenCursor();
    try {
        state.ws.send(JSON.stringify({
            type: 'subscribe',
            session_id: state.sessionId,
            last_seen_seq: cursor.seq,
            stream_id: cursor.streamId,
        }));
    } catch (e) {
        console.warn('subscribe send failed:', e);
    }
}

// ---- What this tab has taken in ----
//
// Every event of a conversation carries a number (`seq`) in the server's
// stream for it. The page keeps the highest number it has applied to the
// thread on screen and asks the server only for what comes after it.
//
// That number describes one copy of the conversation: the thread on screen
// in this tab, and the copy this tab saves in the browser, which records it
// (`seen`). It used to live apart from both, in one map shared by every tab
// that each event moved at once. A second tab then loaded a saved copy that
// could be two seconds old, asked the server to carry on from the newest
// event the first tab had seen, and never got the events in between.
//
// The shared map is still read for conversations saved before the number
// was kept with them.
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

// The cursor a saved conversation carries, or the one the shared map has for
// its session when it carries none.
function cursorFrom(sessionId, saved) {
    let cursor = saved && typeof saved === 'object' ? saved : null;
    if (!cursor && sessionId) {
        const legacy = _loadSeenSeqMap()[sessionId];
        cursor = typeof legacy === 'number' ? {seq: legacy} : (legacy || null);
    }
    const seq = Number(cursor && cursor.seq);
    return {
        sessionId: sessionId || null,
        streamId: (cursor && cursor.streamId) || null,
        seq: seq > 0 ? seq : 0,
    };
}

// The cursor of the conversation on screen.
function seenCursor() {
    if (!state.seen || state.seen.sessionId !== (state.sessionId || null)) {
        state.seen = cursorFrom(state.sessionId, null);
    }
    return state.seen;
}

// The server names the stream it is sending. A different one (the server
// restarted without this conversation's numbering) starts from nothing.
function rememberSeenStream(sessionId, streamId) {
    if (!sessionId || !streamId || sessionId !== state.sessionId) return;
    const cursor = seenCursor();
    if (cursor.streamId !== streamId) {
        cursor.streamId = streamId;
        cursor.seq = 0;
    }
}

// Count an event of the conversation on screen. False when the thread
// already contains it: the same event can reach a tab twice (live and again
// in a replay), and a copy adopted from another tab may be ahead of what
// this tab's socket has delivered so far.
function takeEvent(data) {
    rememberSeenStream(data.session_id, data.stream_id);
    const cursor = seenCursor();
    if (data.seq <= cursor.seq) return false;
    cursor.seq = data.seq;
    scheduleLiveTurnSave();
    return true;
}

// True when a saved copy goes further into the same stream than `mine`.
function cursorAhead(saved, mine) {
    if (!saved || !saved.streamId || !mine) return false;
    if (mine.streamId && mine.streamId !== saved.streamId) return false;
    return Number(saved.seq) > mine.seq;
}

// DOM Elements
const messagesContainer = document.getElementById('messagesContainer');
const messageInput = document.getElementById('messageInput');
const actionBtn = document.getElementById('actionBtn');
const quoteTray = window.Quote.tray(document.getElementById('quoteCards'), updateActionButtonForInput);
const inputHint = document.getElementById('inputHint');
const statusDot = document.getElementById('statusDot');
const statusText = document.getElementById('statusText');
const toolsCount = document.getElementById('toolsCount');
const stepsStatus = document.getElementById('stepsStatus');
const toggleStepsBtn = document.getElementById('toggleStepsBtn');
const rightPanel = document.getElementById('rightPanel');
const historyList = document.getElementById('historyList');
const uploadedFilesTags = document.getElementById('uploadedFilesTags');
const dragOverlay = document.getElementById('dragOverlay');

// The start screen (greeting, centred composer) lasts only while the thread is
// empty. Whatever adds the first item ends it here: a sent message, but also a
// report card or a replayed turn that arrives on its own. Left in place, the
// greeting would keep the page in its centred layout, where the thread cannot
// scroll and the composer is pushed out of the window.
new MutationObserver(() => {
    const welcome = messagesContainer.querySelector(':scope > .welcome-message');
    if (welcome && messagesContainer.children.length > 1) welcome.remove();
}).observe(messagesContainer, {childList: true});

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

    window.Activity?.attach({
        sessionId: () => state.sessionId,
        threadEl: messagesContainer,
        thread: runsInThread,
        hidePanel: () => {
            if (state.stepsPanelVisible) setRightPanelVisible(false);
            window.SideChat?.giveWay();
        },
        openFile: (path, listed) => {
            if (listed) window.Preview?.open(path);
            else window.Preview?.openToolPath(path);
        },
        conversationTitle: sessionId => {
            // A subagent's own session is named after its parent's.
            const found = (state.conversationHistory || []).find(
                c => c && c.sessionId && (sessionId === c.sessionId || sessionId.startsWith(c.sessionId + '.sub')));
            return found ? found.title : '';
        },
        notify: showNotification,
    });
    window.SideChat?.attach();
    window.Quote.offer(messagesContainer, [
        {label: 'Quote', comment: true, run: quoteInMain},
        {label: 'Ask in side chat', run: passage => window.SideChat?.askAbout(passage)},
    ]);
    connectWebSocket();
    setupEventListeners();
    ensureThreadFollowing();
    autoResizeTextarea();

    // Initialize file upload features
    setupDragAndDrop();
    setupFilesDrawerDismiss();
    setupPopupKeys();

    // The file tabs in the side panel (preview.js) call back for the things
    // this file owns: the panel, the editor and the saved conversation.
    if (window.Preview) {
        window.Preview.attach({
            reveal: revealRightPanel,
            hide: () => setRightPanelVisible(false),
            canLeave: leavePreviewedFile,
            isEditing: () => state.editorMode === 'edit',
            onShow: onPreviewShown,
            onChange: persistPreviewTabs,
            notify: showNotification,
        });
    }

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
                welcomeGreeting.textContent = `Hi, ${state.displayName}`;
            }
        }
    } catch (e) {
        console.log('Gateway userinfo not available (running without gateway)');
    }
}

// Initialize theme: the saved choice, else the system setting. The inline
// script in index.html applies the same rule before first paint.
function initTheme() {
    let saved = null;
    try { saved = localStorage.getItem('theme'); } catch (_) {}
    let theme = saved === 'light' || saved === 'dark' ? saved : null;
    if (!theme) {
        theme = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches
            ? 'dark' : 'light';
    }
    state.theme = theme;
    document.documentElement.setAttribute('data-theme', theme);
    updateThemeToggleIcon();
}

// Toggle between dark and light theme
function toggleTheme() {
    state.theme = state.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', state.theme);
    try { localStorage.setItem('theme', state.theme); } catch (_) {}
    updateThemeToggleIcon();
    for (const host of [...state.progressWidgetHosts.values(), ...state.iaiWidgetHosts.values()]) {
        host.frame.contentWindow?.postMessage({
            type: 'iai_widget_theme', theme: state.theme
        }, '*');
    }
    // An open editor was built for the other theme: build it again around
    // the same text.
    if (state.editorInstance) {
        const text = state.editorInstance.state.doc.toString();
        const dirty = state.editorDirty;
        destroyEditor();
        state.editorInstance = createEditor(text, state.editorFileType);
        state.editorDirty = dirty;
        updateDirtyIndicator();
    }
}

// Update theme toggle button icon (CSS handles icon switching via data-theme)
function updateThemeToggleIcon() {
    const themeToggle = document.getElementById('themeToggle');
    if (themeToggle) {
        const label = state.theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode';
        themeToggle.title = label;
        themeToggle.setAttribute('aria-label', label);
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
//
// The thread of a conversation (its messages, the log of a turn that is
// still running) is saved together with the number of events it contains
// (`seen`), and by saveCurrentConversation() alone: it passes `thread`.
// Whatever else writes a conversation notes one detail on it (its workspace,
// the files open beside it), on a record this tab has held since it last
// read or saved the history. The thread in that record may be behind the
// saved one, so the saved thread stays.
function saveConversationHistory(conversation = null, deletedId = null, latest = null, {thread = false} = {}) {
    const history = (latest || readConversationHistory()).filter(c => c.id !== deletedId);
    if (conversation && !isSessionDeleted(conversation.sessionId)) {
        const index = history.findIndex(c => c.id === conversation.id);
        if (index < 0) history.unshift(conversation);
        else if (thread) history[index] = conversation;
        else history[index] = {...conversation, ...savedThread(history[index])};
    }
    state.conversationHistory = history.slice(0, 50);
    writeConversationHistory(state.conversationHistory, conversation ? conversation.id : null);
}

// The part of a saved conversation that is its thread.
function savedThread(saved) {
    const {title, customTitle, messages, liveTurn, seen, updatedAt} = saved;
    return {title, customTitle, messages, liveTurn, seen, updatedAt};
}

// Saved conversations carry the work log of each turn. If the browser's
// storage is full, keep every conversation and drop the logs: first from the
// conversations that are not being saved right now, then from all of them.
function writeConversationHistory(history, keepLogsFor) {
    const shapes = [
        list => list,
        list => list.map(conv => conv.id === keepLogsFor ? conv : stripWorkLogs(conv)),
        list => list.map(stripWorkLogs),
    ];
    let lastError = null;
    for (const shape of shapes) {
        try {
            localStorage.setItem('conversationHistory', JSON.stringify(shape(history)));
            return true;
        } catch (e) {
            lastError = e;
        }
    }
    console.error('Failed to save conversation history:', lastError);
    return false;
}

function stripWorkLogs(conv) {
    if (!conv || !Array.isArray(conv.messages)) return conv;
    const messages = conv.messages
        .filter(message => !(message && message.segment))
        .map(message => {
            if (!message || !message.timeline) return message;
            const {timeline, workedMs, outcome, ...rest} = message;
            return rest;
        });
    const {liveTurn, ...rest} = conv;
    return {...rest, messages};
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
    window.SideChat?.refresh();
    if (!Object.keys(_runs).length) refreshRunsSoon(500);   // that tab may have started a task
    if (isSessionDeleted(state.sessionId)) leaveDeletedConversation();
    else if (event.key === 'conversationHistory') considerSavedCopy();
});

// ---- The same conversation open in more than one tab ----
//
// Each tab holds its own copy of the thread and saves it whole. The server
// sends every tab that watches the conversation the same events, so the
// copies normally agree. They stop agreeing when a tab misses events for
// longer than the server keeps them (it keeps the current task's only): a
// connection that was down while another tab had an exchange. Such a tab
// must not go on from what it has, or its next save would wipe out that
// exchange. The copy saved in the browser records how far it goes (`seen`);
// one that goes further than this tab's thread is taken over, and never
// overwritten.

// The newest saved copy of the conversation on screen, if it goes further
// into the event stream than the thread here.
function newerSavedCopy() {
    if (!state.sessionId) return null;
    const saved = readConversationHistory().find(c => c.sessionId === state.sessionId);
    return saved && cursorAhead(saved.seen, seenCursor()) ? saved : null;
}

// Redraw the thread from that copy and follow the conversation from there.
function adoptSavedCopy(saved) {
    state.conversationHistory = readConversationHistory();
    const viewingHistory = state.viewingHistory;
    state.currentConversationId = saved.id;
    loadConversation(saved.id, {adopt: true});
    state.viewingHistory = viewingHistory;
}

// Another tab saved the conversation that is on screen here. While this tab
// is following a run it receives the same events itself. At rest, a copy
// that is still ahead after a moment holds something this tab did not get.
let _adoptTimer = null;
function considerSavedCopy() {
    if (_adoptTimer || !newerSavedCopy()) return;
    _adoptTimer = setTimeout(() => {
        _adoptTimer = null;
        if (state.isStreaming || state.waitingForHumanInput
                || document.querySelector('.message.assistant.streaming')) return;
        const saved = newerSavedCopy();
        if (saved) adoptSavedCopy(saved);
    }, 600);
}

function quoteInMain(passage) {
    quoteTray.add(passage);
    messageInput.focus();
}

// Generate a unique conversation ID
function generateConversationId() {
    return 'conv_' + Date.now() + '_' + Math.random().toString(36).substr(2, 9);
}

// Get a title for the conversation based on the first user message
function getConversationTitle(messages) {
    const firstUserMsg = messages.find(m => m.role === 'user');
    if (firstUserMsg) {
        const {text: words, quotes} = window.Quote.split(firstUserMsg.content);
        const text = words || quotes.find(quote => quote.comment)?.comment || '';
        // Truncate to first 40 characters
        return text.length > 40 ? text.substring(0, 40) + '...' : text;
    }
    return 'New conversation';
}

// Save current conversation to history
function saveCurrentConversation() {
    if (state.messages.length === 0 || isSessionDeleted(state.sessionId)) return;

    const history = readConversationHistory();
    // One conversation per session: a tab that showed this session before it
    // had a saved copy joins the copy another tab has made since.
    const existing = history.find(c => c.id === state.currentConversationId)
        || (state.currentConversationId ? null : history.find(c => c.sessionId === state.sessionId));
    const cursor = seenCursor();
    // Another tab's copy goes further than this thread does: it stays. This
    // tab is about to catch up (the same events are on their way to it) and
    // saves again then.
    if (existing && cursorAhead(existing.seen, cursor)) return;
    const now = new Date().toISOString();
    const conversation = {
        ...existing,
        id: state.currentConversationId || existing?.id || generateConversationId(),
        title: existing?.customTitle || getConversationTitle(state.messages),
        // The messages as they are now, each one copied. What happens to a
        // message later (the server's echo of it arrives, files are attached
        // to it) reaches the saved conversation with the next save and the
        // count of events that goes with it, not before.
        messages: state.messages.map(message => ({...message})),
        createdAt: existing?.createdAt || now,
        updatedAt: now,
        // Keep the session that owns this conversation's uploads and workspace.
        sessionId: state.sessionId,
        workspacePath: state.canvasWorkspacePath || '',
        contextUsage: window.ContextMeter?.current() || undefined,
        // Work log of the turn that is still running, so a refresh mid-task
        // can rebuild it (the server only replays events it has not sent yet).
        liveTurn: liveTurnSnapshot() || undefined,
        // How far into the server's event stream this copy goes. Whoever
        // loads it (this tab after a refresh, another tab) asks the server
        // for the events after that.
        seen: {streamId: cursor.streamId, seq: cursor.seq}
    };
    state.currentConversationId = conversation.id;
    saveConversationHistory(conversation, null, history, {thread: true});
    _savedSeen = {sessionId: cursor.sessionId, streamId: cursor.streamId, seq: cursor.seq};
    renderHistoryList();
}

// The live turn's log changes with every tool call; saving the whole history
// on each event would be wasteful, so batch the writes.
let _liveTurnSaveTimer = null;
let _savedSeen = null;   // the cursor the saved copy carries: {sessionId, streamId, seq}
function scheduleLiveTurnSave() {
    if (_liveTurnSaveTimer) return;
    _liveTurnSaveTimer = setTimeout(() => {
        _liveTurnSaveTimer = null;
        persistLiveTurn();
    }, 2000);
}

// Save when the saved copy is behind the thread: the running turn has
// logged more, or events were applied that the copy does not count yet
// (they would be sent again after a refresh).
function persistLiveTurn() {
    if (state.messages.length === 0) return;
    const cursor = seenCursor();
    const counted = _savedSeen && _savedSeen.sessionId === cursor.sessionId
        && _savedSeen.streamId === cursor.streamId && _savedSeen.seq === cursor.seq;
    if (currentLiveTurn() || !counted) saveCurrentConversation();
}

// The thread and the number of events it contains are saved together, a
// moment after they change: write them before leaving.
window.addEventListener('pagehide', persistLiveTurn);

// Load a conversation from history. `adopt` redraws the conversation that is
// already on screen from a newer saved copy and leaves the panel as it is.
function loadConversation(conversationId, options = {}) {
    const conversation = state.conversationHistory.find(c => c.id === conversationId);
    if (!conversation || isSessionDeleted(conversation.sessionId)) return;
    if (!options.adopt && !leaveConversationFiles()) return;
    
    // Bug fix #2: Save current conversation before switching to another
    if (state.messages.length > 0 && state.currentConversationId !== conversationId) {
        saveCurrentConversation();
    }
    
    state.currentConversationId = conversationId;
    // The thread goes on from copies of the saved messages: the saved
    // conversation stays as it was saved, event count included.
    state.messages = orderProgressDetails(conversation.messages.map(message => ({...message})));

    // Keep refresh, uploads and WebSocket subscriptions on the selected session.
    state.sessionId = conversation.sessionId || conversationId;
    rememberSessionId(state.sessionId);
    // The thread is drawn from this copy; the server continues it from the
    // event this copy ends with.
    state.seen = cursorFrom(state.sessionId, conversation.seen);
    _savedSeen = conversation.seen ? {...state.seen} : null;
    state.viewingHistory = true;
    window.ContextMeter?.show(conversation.contextUsage);
    window.SideChat?.refresh();
    if (!options.adopt) quoteTray.clear();   // they are passages of the one being left
    loadUploadedFiles();  // Load files for this session

    // Tell the server we are now watching this session. If the loaded
    // conversation has an in-flight task, the server replays its buffered
    // events; otherwise we just stop receiving events from whatever
    // session we were subscribed to before. Crucial when the user opens a
    // history tab while another tab's task is still running — without
    // this, that task's events would render into the wrong tab.
    // A question the conversation being left was waiting on stays open on
    // the server; this box no longer answers it.
    state.isStreaming = false;
    state.waitingForHumanInput = false;
    messageInput.placeholder = PLACEHOLDER.idle;
    setActionButtonSend();
    sendSubscribe();
    
    // Re-render the messages
    clearProgressWidgetHosts();
    messagesContainer.innerHTML = '';
    state.messages.forEach(msg => {
        messagesContainer.appendChild(renderStoredMessage(msg));
    });
    // A turn that was still running when this conversation was last saved:
    // rebuild its work log so the events the server replays next continue it.
    state.turnStartedAt = null;
    state.lastStatus = '';
    state.carriedCalls = null;
    restoreLiveTurn(conversation.liveTurn);

    // Show the workspace this conversation last used (if any). Without it
    // the user has no way to discover where the agent's deliverables landed.
    // The panel itself stays as the user left it.
    const savedWsPath = conversation.workspacePath || '';
    if (options.adopt) {
        // Same conversation: the panel, a file being edited in it and what
        // was noted about the files of the turn in flight all stay.
        if (savedWsPath && savedWsPath !== state.canvasWorkspacePath) {
            setTimeout(() => openCanvas(savedWsPath, {quiet: true}), 50);
        }
    } else {
        // File tabs belong to a conversation: drop the previous one's.
        if (state.editorMode === 'edit') leaveEditMode();
        const openFiles = conversation.preview;
        if (savedWsPath) {
            if (state.canvasWorkspacePath && state.canvasWorkspacePath !== savedWsPath) {
                state.canvasWorkspacePath = '';
            }
            // Defer until after the messages re-render.
            setTimeout(() => openCanvas(savedWsPath, {quiet: true}), 50);
            window.Preview?.reset();
        } else {
            closeCanvas();
        }
        // Bring back the files this conversation had open.
        window.Preview?.restore(openFiles);
        if (!window.Preview?.activePath()) setRightPanelVisible(false);
        // What was noted about the files of its turn in flight, if it has one.
        restoreTurnFiles(savedWsPath);
    }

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

// The ⋯ menu of a conversation: one menu for the whole list.
let _historyMenuFor = null;
let _renamingConversation = false;

function openHistoryMenu(conversationId, event) {
    event.stopPropagation();
    const menu = document.getElementById('historyMenu');
    _historyMenuFor = conversationId;
    menu.showPopover();
    const button = event.currentTarget.getBoundingClientRect();
    const {offsetWidth: width, offsetHeight: height} = menu;
    const below = button.bottom + 4;
    menu.style.left = `${Math.max(8, button.right - width)}px`;
    menu.style.top = `${below + height > innerHeight - 8 ? button.top - height - 4 : below}px`;
}

function pickHistoryMenu(action) {
    document.getElementById('historyMenu').hidePopover();
    if (action === 'rename') renameConversation(_historyMenuFor);
    else deleteConversation(_historyMenuFor);
}

// Rename in place. An empty name goes back to the first message's text.
function renameConversation(conversationId) {
    const conv = state.conversationHistory.find(c => c.id === conversationId);
    const item = historyList.querySelector(`.history-item[data-id="${conversationId}"]`);
    if (!conv || !item) return;
    const input = document.createElement('input');
    input.className = 'history-item-input';
    input.value = conv.title || '';
    input.maxLength = 120;
    input.setAttribute('aria-label', 'Conversation name');
    input.addEventListener('click', event => event.stopPropagation());
    let done = false;
    const finish = save => {
        if (done) return;
        done = true;
        _renamingConversation = false;
        const name = input.value.trim();
        if (save && name !== conv.title) setConversationTitle(conversationId, name);
        // Only the field is replaced. The press that ended the edit may be on
        // another conversation, whose click a new list would swallow.
        const title = state.conversationHistory.find(c => c.id === conversationId)?.title || conv.title;
        label.textContent = label.title = title;
        input.replaceWith(label);
        historyList._renderedHtml = null;
        updateChatTitle();
    };
    input.addEventListener('keydown', event => {
        event.stopPropagation();
        if (event.isComposing || event.keyCode === 229) return;
        if (event.key === 'Enter') finish(true);
        else if (event.key === 'Escape') finish(false);
    });
    input.addEventListener('blur', () => finish(true));
    const label = item.querySelector('.history-item-title');
    label.replaceWith(input);
    _renamingConversation = true;
    input.focus();
    input.select();
}

function setConversationTitle(conversationId, name) {
    state.conversationHistory = readConversationHistory().map(conv => {
        if (conv.id !== conversationId) return conv;
        const {customTitle, ...rest} = conv;
        return name ? {...rest, customTitle: name, title: name}
            : {...rest, title: getConversationTitle(conv.messages || [])};
    });
    writeConversationHistory(state.conversationHistory, conversationId);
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

// Draw one saved message, including what was attached to it: the folded work
// log of its turn, a report reference, a progress card or a steering widget.
function renderStoredMessage(msg) {
    const messageEl = createMessageElement(msg.role, msg.content, false, msg.timestamp);
    if (msg.role === 'assistant') {
        if (msg.segment) messageEl.classList.add('turn-segment');
        if (msg.error) {
            markMessage(messageEl, 'error');
            messageBody(messageEl).textContent = msg.content || '';
        }
        if (msg.askHuman) markMessage(messageEl, 'ask');
        if (msg.model) applyModelLabel(messageEl, {model: msg.model, effort: msg.effort});
        if (Array.isArray(msg.timeline) && msg.timeline.length && window.Transcript) {
            window.Transcript.renderStatic(messageEl, msg);
        }
    }
    if (msg.role === 'user' && !msg.steer && !msg.steeringId && !msg.answersQuestion) window.MessageEdit?.offer(messageEl);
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
    if (msg.role === 'assistant' && Array.isArray(msg.files) && msg.files.length && window.Preview) {
        messageBody(messageEl)?.after(window.Preview.chips(msg.files));
    }
    return messageEl;
}

function restoreLiveTurn(snapshot) {
    if (!snapshot || !window.Transcript || !Array.isArray(snapshot.entries)) return;
    if (!snapshot.entries.length && !snapshot.held) return;
    const el = createMessageElement('assistant', '', true);
    messagesContainer.appendChild(el);
    window.Transcript.restore(el, snapshot);
    state.turnStartedAt = snapshot.startedAt || null;
    setStreamingStatusText(el, 'Reconnecting…');
}

const HISTORY_MORE_ICON = '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5.5" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="18.5" cy="12" r="1.6"/></svg>';

// ---- Which conversations have a task under way ----
//
// This page only gets the events of the conversation on screen, so the server
// is asked about the others: when something here or in another tab may have
// changed the answer, and every few seconds while a task runs anywhere.

const RUN_LABEL = {running: 'Running', queued: 'Waiting for another conversation', question: 'Waiting for your answer'};
const RUN_EVENTS = new Set(['subscribed', 'status', 'task_started', 'ask_human', 'ask_human_answered', 'final_result', 'aborted', 'error']);
let _runs = {};          // session id -> a key of RUN_LABEL
let _runsTimer = null;
let _runsAsked = 0;

function refreshRunsSoon(delay = 100) {
    clearTimeout(_runsTimer);
    _runsTimer = setTimeout(refreshRuns, delay);
}

async function refreshRuns() {
    const asked = ++_runsAsked;
    try {
        const response = await fetch('/sessions/running');
        const runs = response.ok ? (await response.json()).running || {} : {};
        if (asked !== _runsAsked) return;
        _runs = runs;
        renderHistoryList();
    } catch (_) { /* The server is away: keep what was known and ask again. */ }
    if (asked === _runsAsked && !document.hidden && Object.keys(_runs).length) refreshRunsSoon(4000);
}

document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshRunsSoon(); });

function runMark(conv) {
    const label = RUN_LABEL[_runs[conv.sessionId || conv.id]];
    return label ? `<span class="history-item-run" data-run="${_runs[conv.sessionId || conv.id]}" role="img" aria-label="${label}" title="${label}"></span>` : '';
}

// Render the history list in the sidebar
function renderHistoryList() {
    if (!historyList || _renamingConversation) return;
    let html;
    if (state.conversationHistory.length === 0) {
        html = '<div class="history-empty">No conversations yet</div>';
    } else {
        html = state.conversationHistory.map(conv => {
            const isActive = conv.id === state.currentConversationId;
            const title = escapeHtml(conv.title || 'Untitled conversation');
            return `<div class="history-item${isActive ? ' active' : ''}" data-id="${conv.id}" onclick="loadConversation('${conv.id}')">`
                + `<span class="history-item-title" title="${title}">${title}</span>`
                + runMark(conv)
                + `<button class="history-item-more" type="button" onclick="openHistoryMenu('${conv.id}', event)" title="More" aria-label="More actions for ${title}">${HISTORY_MORE_ICON}</button>`
                + `</div>`;
        }).join('');
    }
    // Saves happen often while a task runs; leave the list alone (and any
    // hover or focus in it) when nothing in it changed.
    if (historyList._renderedHtml !== html) {
        historyList.innerHTML = html;
        historyList._renderedHtml = html;
    }
    updateChatTitle();
}

// The header shows the title of the conversation on screen.
function updateChatTitle() {
    const titleEl = document.getElementById('chatTitle');
    if (!titleEl) return;
    const conv = state.conversationHistory.find(c => c.id === state.currentConversationId);
    const title = (conv && conv.title)
        || (state.messages.length ? getConversationTitle(state.messages) : 'New conversation');
    titleEl.textContent = title;
    titleEl.title = title;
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
    window.addEventListener('resize', autoResizeTextarea);
}

// What each run in the thread did and which files came of it, for the
// Activity panel.
function runsInThread() {
    return [...messagesContainer.querySelectorAll(':scope > .message.assistant')].map(el => {
        const turn = window.Transcript.turnFor(el);
        const live = el.classList.contains('streaming') && window.Preview && state.turnTreeBefore;
        return {
            entries: turn ? turn.entries : [],
            files: live ? window.Preview.changedSince(state.turnTreeBefore, [...state.turnFiles.keys()])
                : [...el.querySelectorAll(':scope > .message-files [data-open-file]')].map(chip => chip.dataset.openFile),
        };
    });
}

// Show or hide the right panel, which holds the open files.
function setRightPanelVisible(visible) {
    state.stepsPanelVisible = !!visible;
    rightPanel.classList.toggle('hidden', !visible);
    if (visible) {
        window.Activity?.giveWay();
        window.SideChat?.giveWay();
    }
    if (!toggleStepsBtn) return;
    toggleStepsBtn.title = visible ? 'Hide side panel' : 'Show side panel';
    toggleStepsBtn.setAttribute('aria-pressed', String(!!visible));
}

function toggleRightPanel() {
    setRightPanelVisible(!state.stepsPanelVisible);
}

// Legacy alias
function toggleStepsPanel() { toggleRightPanel(); }

// Opening a file is asking for the panel.
function revealRightPanel() {
    if (!state.stepsPanelVisible) setRightPanelVisible(true);
}

// preview.js started or stopped showing a file: keep the editor's idea of
// "the current file" in step with the tab in front.
function onPreviewShown(info) {
    state.canvasViewerFile = info ? info.path : null;
    state.canvasViewerRaw = info ? info.content : '';
    state.editorBaseMtime = info ? info.modified : null;
    state.editorFileType = info ? info.ext : '';
    state.editorEditable = !!(info && info.editable);
    const toggleBtn = document.getElementById('editorToggleBtn');
    if (toggleBtn) toggleBtn.style.display = state.editorEditable ? '' : 'none';
}

// Asked by preview.js before another tab takes the pane.
function leavePreviewedFile() {
    if (state.editorMode !== 'edit') return true;
    if (state.editorDirty && !confirm('You have unsaved changes. Discard them?')) return false;
    leaveEditMode();
    return true;
}

// Asked before another conversation, or a new one, takes the place of the one
// on screen. A conversation that was deleted is left without a question:
// there is nothing to stay on.
function leaveConversationFiles() {
    if (!state.messages.length || isSessionDeleted(state.sessionId)) return true;
    return leavePreviewedFile();
}

// A reload or a closed tab would drop unsaved edits without a word, so the
// browser asks first. The listener is there only while there is something to
// lose: a page that always has one is never kept for back/forward.
function warnBeforeUnload(event) {
    event.preventDefault();
    event.returnValue = '';
}

function syncUnloadWarning() {
    if (state.editorDirty) window.addEventListener('beforeunload', warnBeforeUnload);
    else window.removeEventListener('beforeunload', warnBeforeUnload);
}

// Remember which files are open with the conversation, so coming back to it
// brings them back.
function persistPreviewTabs(snapshot) {
    if (!state.currentConversationId) return;
    const conv = state.conversationHistory.find(c => c.id === state.currentConversationId);
    if (!conv) return;
    conv.preview = snapshot;
    saveConversationHistory(conv);
}

// ── Files a turn produced ──
function beginTurnFiles() {
    state.turnFiles = new Map();
    state.turnTreeBefore = window.Preview ? window.Preview.treeSnapshot() : null;
    state.turnTreeRoot = state.canvasWorkspacePath || '';
    state.turnSince = 0;
    state.turnHeld = true;
    pruneKeptTurnFiles();
    keepTurnFiles();
}

// The server says when a task began: as it starts, or in the replay of what
// the page missed. If the notes are about an earlier task, this one was sent
// from another page: they start over, and are that page's to keep.
function noteTurnStarted(data) {
    const since = Number(data && data.started_at);
    if (!(since > 0) || since === state.turnSince) return;
    if (state.turnSince) {
        state.turnFiles = new Map();
        state.turnTreeBefore = null;
        state.turnTreeRoot = '';
        state.turnHeld = false;
    }
    state.turnSince = since;
    keepTurnFiles();
}

// What the workspace held before the turn's work, brought up to a listing of
// the folder now on show. A turn that began before the folder was known takes
// the first listing it gets. When the panel has moved to a wider folder, what
// turns up outside the old folder counts as having been there already. Both
// times `listing` leaves out the files changed since the task began, when
// that moment is known: the turn may well have made them.
function mergedBaseline(before, oldRoot, root, listing) {
    if (!before) return listing;
    if (oldRoot !== root) {
        for (const [path, stamp] of listing) {
            const inOldFolder = !!oldRoot && path.startsWith(oldRoot + '/');
            if (!inOldFolder && !before.has(path)) before.set(path, stamp);
        }
    }
    return before;
}

// Each listing that arrives during a turn.
function noteTurnBaseline(root) {
    if (!state.isStreaming || !window.Preview) return;
    const listing = window.Preview.treeSnapshot(state.turnSince);
    if (!listing) return;
    const known = state.turnTreeBefore ? state.turnTreeBefore.size : -1;
    const moved = state.turnTreeRoot !== root;
    state.turnTreeBefore = mergedBaseline(state.turnTreeBefore, state.turnTreeRoot, root, listing);
    state.turnTreeRoot = root;
    if (moved || state.turnTreeBefore.size !== known) keepTurnFiles();
}

// The notes on the turn in flight are kept in the browser, one entry for a
// conversation (by its session), from the moment the task is sent until its
// reply is in. A turn that ends while another conversation is on screen, or
// while the page is closed, then gets the same files under its reply as one
// that was watched. Only the newest few entries stay, and a listing too long
// to keep is left out: such a turn's files are told by when they changed.
const TURN_FILES_PREFIX = 'copanion.turnFiles.';
const TURN_FILES_KEPT = 5;
const TURN_FILES_MAX_CHARS = 150000;

function keepTurnFiles() {
    if (!state.turnHeld || !state.sessionId || !window.Preview) return;
    const notes = {
        at: Date.now(),
        reported: [...state.turnFiles.keys()],
        // Tool state and Copanion's own records never count as a turn's files.
        before: state.turnTreeBefore
            ? [...state.turnTreeBefore].filter(([path]) => !window.Preview.isQuiet(path)) : null,
        root: state.turnTreeRoot,
        since: state.turnSince,
        // The folder on show, if it is one the server named for the task and
        // nothing the task made has been seen in it yet.
        announced: state.canvasRootAnnounced ? state.canvasWorkspacePath : '',
    };
    const key = TURN_FILES_PREFIX + state.sessionId;
    const short = JSON.stringify({...notes, before: null});
    const full = notes.before ? JSON.stringify(notes) : short;
    for (const text of full.length > TURN_FILES_MAX_CHARS ? [short] : [full, short]) {
        try {
            localStorage.setItem(key, text);
            return;
        } catch (_) { /* storage is full: try without the listing */ }
    }
    forgetTurnFiles(state.sessionId);
}

function forgetTurnFiles(sessionId) {
    try { localStorage.removeItem(TURN_FILES_PREFIX + sessionId); } catch (_) {}
}

// Notes of turns that never came to an end here (the server restarted, the
// conversation was deleted) would stay for good.
function pruneKeptTurnFiles() {
    try {
        const kept = [];
        for (let i = 0; i < localStorage.length; i++) {
            const key = localStorage.key(i);
            if (!key || !key.startsWith(TURN_FILES_PREFIX)) continue;
            let at = 0;
            try { at = Number(JSON.parse(localStorage.getItem(key)).at) || 0; } catch (_) {}
            kept.push({key, at});
        }
        kept.sort((a, b) => b.at - a.at).slice(TURN_FILES_KEPT - 1)
            .forEach(entry => localStorage.removeItem(entry.key));
    } catch (_) {}
}

// Another conversation takes the screen (or the page has just loaded): pick
// up the notes on its turn in flight, if it has one. `folder` is the one the
// panel showed for it last.
function restoreTurnFiles(folder) {
    let notes = null;
    try { notes = JSON.parse(localStorage.getItem(TURN_FILES_PREFIX + state.sessionId)); } catch (_) {}
    const kept = notes && typeof notes === 'object' ? notes : null;
    const list = value => (Array.isArray(value) ? value : []);
    state.turnFiles = new Map(list(kept && kept.reported).map(path => [String(path), true]));
    state.turnTreeBefore = null;
    if (kept && Array.isArray(kept.before)) {
        state.turnTreeBefore = new Map(kept.before
            .filter(entry => Array.isArray(entry) && entry.length === 2)
            .map(([path, stamp]) => [String(path), String(stamp)]));
    }
    state.turnTreeRoot = kept ? String(kept.root || '') : '';
    state.turnSince = kept ? Number(kept.since) || 0 : 0;
    state.turnHeld = !!kept;
    // The replay that follows goes by the folder on show, as the turn did
    // when it was watched: the folder is opened now, as what it was (one the
    // server named, with nothing made in it yet, is left for the folder the
    // task writes to).
    state.canvasReopened = '';
    if (kept && folder) {
        openCanvas(folder, {quiet: true, announced: kept.announced === folder});
        state.canvasReopened = folder;
    }
}

// Once the turn in flight has made a file in the folder the server named,
// that folder is the one its work goes to.
function settleWorkspace() {
    if (!state.isStreaming || !state.canvasRootAnnounced || !window.Preview) return;
    const made = state.turnFiles.size > 0
        || (!!state.turnTreeBefore && window.Preview.changedSince(state.turnTreeBefore, []).length > 0);
    if (!made) return;
    state.canvasRootAnnounced = false;
    keepTurnFiles();
}

// Offer the files a turn produced as chips under its reply: the ones Copanion
// wrote with its file tool, plus whatever is new or different in the
// workspace listing (files made by the commands it ran).
async function attachTurnFiles(messageEl, record) {
    if (!window.Preview || !messageEl || !record) return;
    const reported = [...state.turnFiles.keys()];
    const notes = {before: state.turnTreeBefore, root: state.turnTreeRoot, since: state.turnSince};
    state.turnFiles = new Map();
    state.turnTreeBefore = null;
    state.turnSince = 0;
    state.turnHeld = false;
    forgetTurnFiles(state.sessionId);
    const conversationId = state.currentConversationId;
    if (state.canvasWorkspacePath) await refreshCanvas();
    if (state.currentConversationId !== conversationId || !messageEl.isConnected) return;
    // A turn that was not watched all the way may have no listing from before
    // its work, or one of another folder than the panel shows by now.
    const listing = window.Preview.treeSnapshot(notes.since);
    const before = listing
        ? mergedBaseline(notes.before, notes.root, state.canvasWorkspacePath, listing) : notes.before;
    const files = window.Preview.changedSince(before, reported).slice(0, 24);
    const body = messageBody(messageEl);
    if (!files.length || !body) return;
    record.files = files;
    messageEl.querySelectorAll(':scope > .message-files').forEach(node => node.remove());
    body.after(window.Preview.chips(files));
    saveCurrentConversation();
    scrollToBottom();
}

// ==================== Canvas Workspace Functions ====================

// Follow a workspace folder: its listing says which files a turn made and
// which names in the thread are files. `quiet` marks a call that no file
// Copanion wrote led to.
// `announced` marks a folder the server named before anything was made in it.
function openCanvas(workspacePath, options) {
    const quiet = !!(options && options.quiet);
    const newPath = workspacePath || '';
    // loadConversation opens the conversation's folder a moment after the
    // conversation. When restoreTurnFiles has opened it already, that call
    // has nothing left to do, and by then the replay of the turn may have
    // moved the panel to where the work went: it must not move it back. (A
    // move to a folder around the one on show is the turn's own.)
    if (state.canvasReopened && quiet && !(options && options.announced)) {
        const around = state.canvasWorkspacePath.startsWith(newPath + '/');
        if (newPath === state.canvasReopened) state.canvasReopened = '';
        if (!around) return;
    }
    state.canvasRootAnnounced = !!(options && options.announced);
    state.canvasWorkspacePath = newPath;
    keepTurnFiles();
    // Persist into the active conversation record so reopening this
    // historical conversation later restores the same workspace root.
    _persistWorkspacePathToConversation(workspacePath || '');
    // List the folder in the background.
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
// available. New Chat uses this so the panel never shows the previous
// conversation's files.
function resetCanvasState() {
    state.canvasWorkspacePath = '';
    state.canvasRootAnnounced = false;
    if (window.Transcript) window.Transcript.setRoot('');
    state.canvasViewerFile = null;
    state.canvasViewerRaw = '';
    state.editorMode = 'view';
    state.editorDirty = false;
    state.editorBaseMtime = null;
    state.editorConflict = null;
    state.editorFileType = '';
    state.editorEditable = false;
    state.turnFiles = new Map();
    state.turnTreeBefore = null;
    state.turnSince = 0;
    state.turnHeld = false;
    leaveEditMode();
    if (window.Preview) window.Preview.reset();
}

// Forget the workspace and close its files.
function closeCanvas() {
    resetCanvasState();
    _persistWorkspacePathToConversation('');
}

// List the folder again shortly, once for a burst of tool calls.
let canvasRefreshTimer = null;
function scheduleCanvasRefresh() {
    if (canvasRefreshTimer || !state.canvasWorkspacePath) return;
    canvasRefreshTimer = setTimeout(() => {
        canvasRefreshTimer = null;
        refreshCanvas();
    }, 500);
}

// List the workspace folder again.
let canvasListingAsked = 0;
let canvasListingShown = 0;
async function refreshCanvas() {
    const requestedWorkspacePath = state.canvasWorkspacePath;
    if (!requestedWorkspacePath) return;
    const ticket = ++canvasListingAsked;
    try {
        const resp = await fetch(`/workspace/files?path=${encodeURIComponent(requestedWorkspacePath)}`);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        if (state.canvasWorkspacePath !== requestedWorkspacePath) return;
        // Two listings can cross on the way back: the newer one stands.
        if (ticket < canvasListingShown) return;
        canvasListingShown = ticket;
        // The work log shows paths inside the workspace without its prefix.
        if (window.Transcript && data.root) window.Transcript.setRoot(data.root);
        if (window.Preview) {
            // The names Copanion mentions become links from this listing.
            const changed = window.Preview.noteTree(data.files || [], requestedWorkspacePath, data.root);
            for (const path of changed) {
                offerServerVersion(path);
                window.Preview.fileChanged({path});
            }
            window.Preview.linkify(messagesContainer);
            noteTurnBaseline(requestedWorkspacePath);
            settleWorkspace();
            window.Activity?.threadChanged();
        }
    } catch (e) {
        console.error('Failed to load workspace files:', e);
    }
}

// Copy viewer raw content (also works in edit mode)
function copyViewerContent() {
    let content = state.canvasViewerRaw;
    if (state.editorMode === 'edit') {
        if (state.editorInstance) content = state.editorInstance.state.doc.toString();
        else { const ta = document.getElementById('editorFallback'); if (ta) content = ta.value; }
    }
    // An empty file is copied like any other, so that the click is answered.
    navigator.clipboard.writeText(content || '').then(() => {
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
    // One Dark belongs to the dark theme and gives the editor its syntax
    // colours there; in the light theme the editor keeps CodeMirror's light
    // colours. In both, the surfaces come from the page, so the editor sits
    // in the panel instead of forming a differently tinted block inside it.
    const dark = state.theme === 'dark';
    const surfaces = EditorView.theme({
        '&': { backgroundColor: 'var(--bg-0)', ...(dark ? {} : { color: 'var(--text-0)' }) },
        '.cm-gutters': { backgroundColor: 'var(--bg-0)', color: 'var(--text-2)', border: 'none' },
        '.cm-activeLine': { backgroundColor: 'var(--surface-hover)' },
        '.cm-activeLineGutter': { backgroundColor: 'transparent', color: 'var(--text-1)' },
    }, {dark});

    // Save keybinding (Ctrl+S / Cmd+S)
    const saveKeymap = cm_keymap.of([{
        key: 'Mod-s',
        run: () => { editorSave(); return true; },
    }]);

    const startState = EditorState.create({
        doc: content,
        extensions: [
            basicSetup,
            // Before One Dark: of two themes, the earlier one wins.
            surfaces,
            ...(dark ? [oneDark] : []),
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
                // Same type as the read-only source view, so text stays put
                // when switching between viewing and editing.
                '.cm-scroller': { overflow: 'auto', fontFamily: 'var(--font-mono)', lineHeight: '1.6' },
                '.cm-content': { padding: '8px 0' },
            }, {dark}),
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
        if (!window.CM) {
            const path = state.canvasViewerFile;
            if (contentEl) contentEl.innerHTML = '<div class="canvas-empty"><p>Loading editor...</p></div>';
            try {
                await loadCodeMirror();
            } catch (e) {
                console.error('CodeMirror could not be loaded, using fallback:', e);
                useFallback = true;
            }
            // Another file may be in front by now, one still loading or too
            // large to edit: the editor would hold only a part of it.
            if (state.canvasViewerFile !== path || !state.editorEditable || state.editorMode !== 'view') return;
        }
        if (!useFallback) {
            try {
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
        // The rendered/source switch belongs to the file view, not the editor.
        document.getElementById('viewerHeader')?.classList.add('is-editing');
    } else {
        // Switch back to view mode
        if (state.editorDirty) {
            if (!confirm('You have unsaved changes. Discard them?')) return;
        }
        leaveEditMode();
        // The pane showed "Loading editor…" on the way in: draw the file again.
        if (window.Preview) window.Preview.renderActive();
    }
}

// Close the editor and give the pane back to the file view. Whether unsaved
// edits may be dropped is the caller's decision.
function leaveEditMode() {
    state.editorMode = 'view';
    state.editorDirty = false;
    state.editorConflict = null;
    destroyEditor();
    hideConflictBanner();
    const contentEl = document.getElementById('viewerContent');
    const editorEl = document.getElementById('editorContainer');
    if (editorEl) editorEl.style.display = 'none';
    if (contentEl) contentEl.style.display = '';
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
    if (saveBtn) {
        saveBtn.style.display = 'none';
        saveBtn.classList.remove('dirty');
    }
    if (dirtyDot) dirtyDot.style.display = 'none';
    document.getElementById('viewerHeader')?.classList.remove('is-editing');
    syncUnloadWarning();
}

// Update the dirty indicator dot
function updateDirtyIndicator() {
    const dot = document.getElementById('editorDirtyDot');
    const saveBtn = document.getElementById('editorSaveBtn');
    if (dot) dot.style.display = state.editorDirty ? '' : 'none';
    if (saveBtn) saveBtn.classList.toggle('dirty', state.editorDirty);
    syncUnloadWarning();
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
    const path = state.canvasViewerFile;

    const saveBtn = document.getElementById('editorSaveBtn');
    if (saveBtn) saveBtn.classList.add('saving');

    try {
        const resp = await fetch('/workspace/save', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                path: path,
                content: content,
                base_mtime: state.editorBaseMtime || '',
            }),
        });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();

        if (state.canvasViewerFile !== path) {
            // Another file is in front by now: leave its editor alone.
            if (data.status === 'conflict') {
                showNotification(`Not saved: Copanion changed ${path.split('/').pop()}`, 'warning');
            } else {
                window.Preview?.updateContent(path, content, data.mtime);
                showNotification('File saved', 'success');
                scheduleCanvasRefresh();
            }
        } else if (data.status === 'conflict') {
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
            if (window.Preview) window.Preview.updateContent(path, content, data.mtime);
            updateDirtyIndicator();
            showNotification('File saved', 'success');
            scheduleCanvasRefresh();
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
    if (!state.canvasViewerFile || !state.editorConflict) return;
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
    } else {
        // The plain text box that stands in when CodeMirror did not load.
        const box = document.getElementById('editorFallback');
        if (box) box.value = serverContent;
        updateDirtyIndicator();
    }
    state.canvasViewerRaw = serverContent;
    if (window.Preview) window.Preview.updateContent(state.canvasViewerFile, serverContent, state.editorBaseMtime);
    showNotification("Loaded Copanion's version", 'success');
}

// The file being edited has changed on the server: fetch that version and let
// the user choose. The user's own save, or a change already offered, is not news.
function offerServerVersion(path) {
    const editingIt = () => state.editorMode === 'edit' && state.canvasViewerFile === path;
    if (!editingIt()) return;
    fetch(`/workspace/content?path=${encodeURIComponent(path)}`)
        .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then(fileData => {
            if (!editingIt() || fileData.modified === state.editorBaseMtime) return;
            if (state.editorConflict && state.editorConflict.serverMtime === fileData.modified) return;
            state.editorConflict = {
                serverContent: fileData.content || '',
                serverMtime: fileData.modified,
            };
            showConflictBanner();
            showNotification('Copanion changed this file', 'warning');
        })
        .catch(e => console.error('Failed to fetch updated file:', e));
}

// Handle file_changed WebSocket event
function handleFileChanged(data) {
    const path = String(data.path || '');
    if (data.by === 'agent' && path) {
        // Counted towards the files offered under this turn's reply.
        if (data.deleted) state.turnFiles.delete(path);
        else state.turnFiles.set(path, true);
        keepTurnFiles();
    }
    if (data.by === 'agent' && !data.deleted) offerServerVersion(path);
    // An open tab reloads, or gets a dot when it is in the background.
    if (window.Preview) window.Preview.fileChanged(data);

    // A file Copanion writes says which folder to follow.
    const written = data.by === 'agent' && !!path && !data.deleted;
    const adopted = written && adoptWorkspaceFor(path);
    if (written) settleWorkspace();
    if (!adopted) scheduleCanvasRefresh();
}

// The server names the folder a task works in. This is how files left by the
// commands Copanion runs get listed, which no file event announces.
function handleWorkspaceAnnounced(data) {
    const folder = String((data && data.path) || '').replace(/^\/+|\/+$/g, '');
    if (!folder) return;
    const current = state.canvasWorkspacePath;
    // Nothing on show yet, or only an earlier task's folder in which nothing
    // was made (a turn that just answered): this one takes its place.
    if (!current || (state.canvasRootAnnounced && folder !== current)) {
        openCanvas(folder, {quiet: true, announced: true});
        return;
    }
    if (folder === current || folder.startsWith(current + '/')) return;
    // A folder next to the one on show (the next task of the conversation),
    // or one around it: widen to the folder that holds both.
    const ancestor = commonPathPrefix(current, folder);
    if (ancestor && ancestor !== current) openCanvas(ancestor, {quiet: true});
}

// Show the folder of a file Copanion just wrote. detectWorkspace looks at a
// tool call before it runs, when a new file does not exist yet, so a turn
// that only creates files would otherwise never show its folder. Same rule
// as there: the file's folder first, then the nearest folder that holds
// everything written so far, but never the shared root.
function adoptWorkspaceFor(path) {
    const folder = path.split('/').slice(0, -1).join('/');
    if (!folder) return false;
    const current = state.canvasWorkspacePath;
    if (!current) {
        openCanvas(folder);
        return true;
    }
    if (folder === current || folder.startsWith(current + '/')) return false;
    const ancestor = commonPathPrefix(current, folder);
    if (ancestor && ancestor !== current) {
        openCanvas(ancestor);
        return true;
    }
    // Nothing in common with the folder the server named, and nothing made
    // there yet: the work is going somewhere else, so show that instead.
    if (!ancestor && state.canvasRootAnnounced) {
        openCanvas(folder);
        return true;
    }
    return false;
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
    const sessionId = state.sessionId;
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
                    if (state.sessionId !== sessionId) return;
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
                    if (state.sessionId !== sessionId) return;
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

// Handle action button click. During an active task, empty input means
// interrupt; non-empty input means send live steering guidance.
//
// The click that sends turns the same button into Stop, under the pointer. A
// second click that belongs to that gesture (the other half of a double
// click, or anything too soon after it to be a decision) is not a Stop.
const SEND_CLICK_GRACE_MS = 400;
let _sendClick = null;   // {at, count}: the click that last sent something

function handleActionClick(event) {
    const count = event && typeof event.detail === 'number' ? event.detail : 0;
    const hasText = !!messageInput.value.trim();
    if (state.isStreaming && !state.waitingForHumanInput && !hasText) {
        if (_sendClick) {
            const sameDoubleClick = count > 1 && count === _sendClick.count + 1;
            if (sameDoubleClick || performance.now() - _sendClick.at < SEND_CLICK_GRACE_MS) return;
        }
        abortTask();
    } else {
        _sendClick = {at: performance.now(), count};
        sendMessage();
    }
}

const PLACEHOLDER = {
    idle: 'Ask Copanion to do something',
    steer: 'Steer Copanion while it works',
    reply: 'Reply to Copanion',
};
const HINT = {
    idle: '',
    steer: 'Enter sends this to the running task',
    stop: 'Type to steer the task, or press the square to stop it',
    stopping: 'Stopping at the next safe checkpoint',
};

// Set action button to send state
function setActionButtonSend() {
    actionBtn.dataset.state = 'send';
    actionBtn.title = 'Send message';
    actionBtn.setAttribute('aria-label', 'Send message');
    actionBtn.disabled = false;
    if (inputHint) inputHint.textContent = HINT.idle;
    state.isStreaming = false;
    state.stopRequested = false;
    // With nothing running the box does not steer: it asks for a task, or
    // for the reply to a question that is still open.
    if (!state.waitingForHumanInput) messageInput.placeholder = PLACEHOLDER.idle;
}

// Set active-task state. The visible button is adaptive: interrupt when the
// input is empty, send when the user has typed steering guidance.
function setActionButtonStop() {
    state.isStreaming = true;
    if (!state.waitingForHumanInput) {
        messageInput.placeholder = PLACEHOLDER.steer;
    }
    updateActionButtonForInput();
}

// Set action button to stopping state (stop icon, disabled)
function setActionButtonStopping() {
    actionBtn.dataset.state = 'stopping';
    actionBtn.disabled = true;
    actionBtn.title = 'Stopping';
    actionBtn.setAttribute('aria-label', 'Stopping');
    if (inputHint) inputHint.textContent = HINT.stopping;
}

// Abort current task
function abortTask() {
    if (!state.isStreaming) return;

    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
        // Nothing can be asked of the run from here. Say so and leave the
        // page as it is; Stop works again once the connection is back.
        showNotification('Reconnect before stopping this task', 'error');
        return;
    }
    state.ws.send(JSON.stringify({ type: 'abort' }));
    // From here until the run ends the page says "Stopping" and takes no
    // more input for this run, whatever the run still reports.
    state.stopRequested = true;
    setActionButtonStopping();
    updateStepsStatus('running', 'Stopping...');
    if (document.querySelector('.message.assistant.streaming')) {
        updateConversationStatus('Stopping…');
    }
}

// Auto-resize textarea based on content
function autoResizeTextarea() {
    // An empty box takes its height from the stylesheet, which differs between
    // the start screen and a conversation. Only typed text needs measuring.
    messageInput.style.height = '';
    if (messageInput.value) {
        messageInput.style.height = Math.min(messageInput.scrollHeight, 200) + 'px';
    }
    updateActionButtonForInput();
}

function updateActionButtonForInput() {
    if (!actionBtn) return;
    const setButton = (stateName, label) => {
        actionBtn.dataset.state = stateName;
        actionBtn.title = label;
        actionBtn.setAttribute('aria-label', label);
        actionBtn.disabled = false;
    };
    if (!state.isStreaming || state.waitingForHumanInput) {
        setButton('send', 'Send message');
        if (inputHint) inputHint.textContent = HINT.idle;
        return;
    }
    if (state.stopRequested) {
        setActionButtonStopping();
        return;
    }
    if (quoteTray.compose(messageInput.value.trim())) {
        setButton('send', 'Send steering guidance');
        if (inputHint) inputHint.textContent = HINT.steer;
    } else {
        setButton('stop', 'Interrupt current task');
        if (inputHint) inputHint.textContent = HINT.stop;
    }
}

// Fill the chat input with a preset prompt when a suggestion is clicked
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
        if (window.ModelPicker) window.ModelPicker.refresh();
        // Re-attach to any in-flight task for this browser session. The
        // server replies with `{type:"subscribed", active, replay_count}`
        // and (if active) replays buffered events with `replayed:true`.
        // While the connection was down another tab may have had a whole
        // exchange in this conversation, which the server no longer replays:
        // start from that tab's saved copy then.
        const newer = newerSavedCopy();
        if (newer) adoptSavedCopy(newer);
        else sendSubscribe();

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
        window.MessageEdit?.release();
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
        <span class="ws-banner-text" id="wsBannerText">Disconnected from the server. A running task keeps going, and this page reattaches when the connection is back.</span>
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
            `Disconnected from the server. Reattaching failed `
            + `(${state.wsReattachFailures} ${state.wsReattachFailures === 1 ? 'try' : 'tries'}). `
            + `The page keeps retrying. Choose Retry now to try again straight away, `
            + `or reload the page if this goes on.`;
    } else {
        text.textContent =
            `Disconnected from the server. A running task keeps going, and this `
            + `page reattaches when the connection is back.`;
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
    // The reply to a subscription is no exception: one for the conversation
    // left a moment ago would put that one's plan and state on this one.
    if (data && data.session_id && state.sessionId
            && data.session_id !== state.sessionId) {
        console.log(
            `Dropping event for session ${data.session_id} ` +
            `(active session is ${state.sessionId})`
        );
        return;
    }

    if (RUN_EVENTS.has(data.type)) refreshRunsSoon();
    window.Activity?.onEvent(data);
    window.ContextMeter?.onEvent(data);

    // Note the highest seq applied to this thread so a future re-subscribe
    // (tab switch, refresh) tells the server not to replay events it already
    // shows. Done BEFORE dispatch so even an event handler that throws still
    // records progress. An event the thread already contains stops here.
    if (data && typeof data.seq === 'number' && data.session_id) {
        if (!takeEvent(data)) {
            console.log(`Dropping event ${data.seq} (${data.type}): already in this thread`);
            return;
        }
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

            // Action-button state ALWAYS follows the server's `active`
            // flag, regardless of replay count. Otherwise: switch back
            // to a still-running tab whose client already has every
            // event (count=0) leaves the button stuck on green "Send"
            // even though a task is running — clicking it does nothing
            // because the server-side session is already busy.
            if (active) {
                state.isStreaming = true;
                // The page has just re-synced with the server and cannot tell
                // whether an earlier Stop got through; offer Stop again.
                state.stopRequested = false;
                // Nor whether a question it was showing is still open: the
                // server says so right after the replay if it is (ask_human
                // with `pending`), and the reply box comes back then.
                state.waitingForHumanInput = false;
                setActionButtonStop();
                updateStepsStatus('running', 'Running');
                // The start of the task is not sent again to a page that has
                // seen it, and the page forgets it with the conversation.
                if (!state.turnStartedAt && data.started_at) {
                    state.turnStartedAt = Math.min(Number(data.started_at) * 1000, Date.now());
                }
            } else {
                const hadRunningStatus = !!stepsStatus.querySelector('.status-running');
                const currentStatusText = (stepsStatus.textContent || '').trim();
                state.isStreaming = false;
                state.waitingForHumanInput = false;
                messageInput.placeholder = PLACEHOLDER.idle;
                // With nothing left to replay, a live turn still on screen
                // will never finish: keep its work log as a folded segment.
                // With a replay coming, the replayed events continue it.
                if (count === 0) settleOrphanedLiveTurn();
                else removeEmptyStreamingStatusBubble();
                setActionButtonSend();
                if (count > 0 || hadRunningStatus
                        || currentStatusText === 'Disconnected'
                        || currentStatusText === 'Reconnecting') {
                    updateStepsStatus('idle', count > 0 ? 'Loading...' : 'Ready');
                }
            }

            if (active) {
                state.currentPlan = snapshot.plan || null;
                for (const child of (snapshot.subagents || [])) {
                    updateSubagentProgress(child, false);
                }
                const activeChildren = state.subagentProgress.size;
                updateConversationStatus(turnStatus(
                    activeChildren > 0
                        ? `${activeChildren} subagent${activeChildren === 1 ? '' : 's'} active`
                        : 'Working…'
                ));
            }
            break;
        }
        case 'status': {
            const text = data.message === 'Starting task execution' ? 'Starting…' : (data.message || 'Working…');
            updateStepsStatus('running', 'Running');
            updateConversationStatus(text);
            break;
        }

        case 'task_started': {
            noteTurnStarted(data);
            // Server-side echo of the user's prompt, replayed on reconnect.
            // Lets a refreshed / new-device client rebuild the user bubble
            // when the original task was issued before the page loaded.
            // Skipped if we already have this message locally (live path,
            // where sendMessage() pushed the prompt before the WS round
            // trip — the common case).
            // The elapsed-time label counts from the browser's own send time
            // when it has one; a replayed start can only use the server's.
            if (data.model) {
                state.turnModel = {model: String(data.model), effort: String(data.reasoning_effort || '')};
            }
            if (data.started_at && (data.replayed || !state.turnStartedAt)) {
                const startedMs = Number(data.started_at) * 1000;
                if (Number.isFinite(startedMs)) state.turnStartedAt = Math.min(startedMs, Date.now());
            }
            const taskText = data.task || '';
            if (!taskText) break;
            // An edited message replaces the one it was made from, and all
            // that followed. A replay may find that already done.
            const known = !data.rewound ? claimOwnMessage(taskText, 'task', data.seq, data.turn_id)
                : data.replayed && state.messages.some(m => m.echoed === data.seq && m.content === taskText);
            if (!known) {
                if (data.rewound) window.MessageEdit?.cut(data.rewound);
                // Remove the welcome card if still showing.
                const welcome = messagesContainer.querySelector('.welcome-message');
                if (welcome) welcome.remove();
                const ts = data.started_at
                    ? new Date(data.started_at * 1000).toISOString()
                    : new Date().toISOString();
                const msgEl = createMessageElement('user', taskText, false, ts);
                window.MessageEdit?.offer(msgEl);
                messagesContainer.appendChild(msgEl);
                state.messages.push({
                    role: 'user', content: taskText, timestamp: ts,
                    ...(typeof data.seq === 'number' ? {echoed: data.seq} : {}),
                    ...(data.turn_id ? {turnId: data.turn_id} : {}),
                });
                // Persist the reconstructed conversation so it shows in the
                // history list even if the user never receives final_result.
                saveCurrentConversation();
                scrollToBottom();
            }
            // A task this tab did not send and is not yet following: it was
            // started from another tab or device. Follow it like one's own.
            if (!data.replayed && !state.isStreaming) followRunStartedElsewhere();
            break;
        }

        case 'thinking': {
            // Text the model wrote this step. With tool calls it is a note
            // about the work and stays in the transcript. Without them it is
            // normally the answer, which final_result delivers next: hold it
            // back until we know, so the answer is not shown twice.
            const turn = liveTurn();
            if (data.has_tool_calls === false) {
                turn.holdNote(data.content);
                updateConversationStatus('Wrapping up…');
            } else {
                turn.addNote(data.content);
                updateConversationStatus('Thinking…');
            }
            scheduleLiveTurnSave();
            break;
        }

        case 'tool_start': {
            liveTurn().addTool({id: data.tool_call_id, name: data.tool_name, input: data.tool_input});
            updateConversationStatus(window.Transcript.statusFor(data.tool_name, data.tool_input));
            // Canvas: detect workspace (async — non-blocking)
            detectWorkspace(data.tool_name, data.tool_input).catch(e => console.warn('detectWorkspace error', e));
            scheduleLiveTurnSave();
            break;
        }

        case 'tool_result':
        case 'tool_error': {
            const failed = data.type === 'tool_error' || data.success === false;
            const turn = liveTurn();
            turn.finishTool({id: data.tool_call_id, name: data.tool_name, output: data.output, success: !failed});
            // Calls can run side by side: keep naming one that is still going.
            const stillRunning = turn.lastRunning();
            updateConversationStatus(stillRunning
                ? window.Transcript.statusFor(stillRunning.name, stillRunning.input)
                : 'Thinking…');
            // Canvas: handle open_canvas tool result
            if (data.tool_name === 'open_canvas' && !failed) {
                try {
                    const result = typeof data.output === 'string' ? JSON.parse(data.output) : data.output;
                    if (result && result.canvas_action === 'open' && result.path) {
                        openCanvas(result.path);
                    }
                } catch (e) {
                    console.warn('Canvas: failed to parse open_canvas result', e);
                }
            }
            // Canvas: list the folder again. Any tool can leave files behind
            // (a command most of all), so this is not only for write_file.
            scheduleCanvasRefresh();
            scheduleLiveTurnSave();
            break;
        }

        case 'tool_stdout': {
            // Live output of the command that is running.
            const turn = currentLiveTurn();
            if (turn) turn.appendStdout(data.chunk);
            break;
        }

        case 'map_progress':
            // Live progress beacon from copanion_sdk's report_progress().
            // Find-or-create a single bar keyed by `label` so 189
            // increments render as one updating bar, not 189 lines.
            renderMapProgress(data);
            break;

        case 'subagent_progress': {
            updateSubagentProgress(data);
            const activeChildren = state.subagentProgress.size;
            updateConversationStatus(turnStatus(
                activeChildren > 0
                    ? `${activeChildren} subagent${activeChildren === 1 ? '' : 's'} active`
                    : 'Finalizing delegated work…'
            ));
            break;
        }

        case 'step_start': {
            state.currentTurnStep = data.step;
            // Another step means the text held back was a note, not the answer.
            const turn = currentLiveTurn();
            if (turn) turn.flushHeld();
            updateConversationStatus('Thinking…');
            break;
        }

        case 'forcing_continuation': {
            // The agent's own completion check decided the work is not done.
            const turn = liveTurn();
            turn.flushHeld();
            turn.addStatus('Not done yet, continuing.');
            updateConversationStatus('Thinking…');
            scheduleLiveTurnSave();
            break;
        }

        case 'stopping': {
            // The run is ending early; a summary of what was done follows.
            const reasons = {
                max_steps: 'Reached the step limit.',
                timeout: 'Reached the time limit.',
                budget: 'Reached the budget limit.',
                llm_error: 'The model call failed.',
            };
            liveTurn().addStatus(`${reasons[data.reason] || 'Stopping early.'} Writing up what was done.`);
            updateConversationStatus('Wrapping up…');
            break;
        }

        case 'start':
        case 'budget':
        case 'workflow_status':
        case 'step_complete':
        case 'backend_ready':   // the multi-user gateway has reached this user's worker
            // Bookkeeping events with nothing to show in the transcript.
            break;

        case 'final_result':
            finishPendingIaiWidgets();
            finishAssistantMessage(data.content, data.steps, data.tool_calls, {used: turnModelFrom(data), ...turnTimesFrom(data)});
            updateStepsStatus('idle', 'Completed');
            state.currentTurnStep = null;
            state.currentPlan = null;
            state.subagentProgress.clear();
            state.waitingForHumanInput = false;
            messageInput.placeholder = PLACEHOLDER.idle;
            setActionButtonSend();
            break;
            
        case 'aborted':
            finishPendingIaiWidgets();
            finishAssistantMessage(data.message, data.step, data.tool_calls, {outcome: 'stopped', used: turnModelFrom(data), ...turnTimesFrom(data)});
            updateStepsStatus('idle', 'Stopped');
            state.currentTurnStep = null;
            state.currentPlan = null;
            state.subagentProgress.clear();
            state.waitingForHumanInput = false;
            messageInput.placeholder = PLACEHOLDER.idle;
            setActionButtonSend();
            break;

        case 'abort_received':
            // Server acknowledged abort request, waiting for agent to stop
            if (document.querySelector('.message.assistant.streaming')) {
                updateConversationStatus('Stopping…');
            }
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

        case 'steer_received': {
            // The server's word that guidance reached the run. Sent from this
            // tab, it is already in the thread; from another tab or device it
            // joins the thread here.
            const guidance = String(data.message || '');
            if (guidance && !claimOwnMessage(guidance, 'steer', data.seq)) {
                showSteerMessage(guidance, {
                    timestamp: data.received_at ? new Date(data.received_at * 1000).toISOString() : null,
                    echoed: data.seq,
                });
                scrollToBottom();
            }
            updateStepsStatus('running', 'Steer queued');
            break;
        }

        case 'rewind_refused':
            window.MessageEdit?.release(data.message);
            break;

        case 'steer_applied':
            // The running task has now read the guidance.
            if (state.isStreaming) liveTurn().addStatus('Picked up your guidance.');
            updateStepsStatus('running', 'Adapting...');
            break;

        case 'progress_action_received':
            updateProgressActionState(data);
            if (data.action === 'suggest') receiveReportSteering(data);
            break;

        case 'info': {
            // Informational message from server
            const turn = currentLiveTurn();
            if (turn) turn.addStatus(data.message);
            else if (data.message) showNotification(data.message, 'info');
            break;
        }

        case 'scheduled_result':
            // Result delivered from a background scheduled task
            handleScheduledResult(data);
            break;

        case 'human_response':
            handleHumanResponse(data);
            break;

        case 'ask_human':
            // Agent is asking the user a question via ask_human tool
            handleAskHuman(data);
            break;

        case 'ask_human_answered':
            handleQuestionAnswered(data);
            break;

        case 'error':
            console.log('Received error event:', data.message);
            window.MessageEdit?.release();
            showError(data.message);
            if (window.ModelPicker && /^(Unknown model|Invalid (model|reasoning_effort))/.test(String(data.message || ''))) {
                window.ModelPicker.refresh({force: true});
            }
            updateStepsStatus('idle', 'Error');
            state.currentTurnStep = null;
            state.currentPlan = null;
            state.subagentProgress.clear();
            setActionButtonSend();
            break;

        case 'file_changed':
            handleFileChanged(data);
            break;

        case 'workspace':
            handleWorkspaceAnnounced(data);
            break;

        case 'plan_update':
            // Live task plan (CLI-style). Render it in the on-going turn area.
            state.currentPlan = data.plan || null;
            renderInlinePlan();
            break;

        case 'context_usage':
            // Shown by context_meter.js.
            break;

        default:
            console.warn('Unhandled WebSocket message type:', data.type, data);
            break;
    }
    
    scrollToBottom();
}

// The header's status label. It is the one place that says whether a task
// is running; the reconnect logic and the tests read its text.
const QUIET_STATUSES = new Set(['Idle', 'Ready', 'History']);
function updateStepsStatus(status, message) {
    let text = message || 'Idle';
    // Same rule as the transcript's status line: once Stop is pressed the
    // header says so until the run has ended.
    if (status === 'running' && state.stopRequested) text = 'Stopping...';
    if (status === 'running') {
        stepsStatus.innerHTML = `<span class="status-running">${escapeHtml(text)}</span>`;
    } else {
        // Resting states say nothing useful; keep the header quiet.
        const quiet = QUIET_STATUSES.has(text) ? ' status-quiet' : '';
        stepsStatus.innerHTML = `<span class="status-idle${quiet}">${escapeHtml(text)}</span>`;
    }
}

// Text for the live status line under the running turn.
function turnStatus(activity) {
    return activity || 'Working…';
}

// ---- The running turn's work log (see transcript.js) ----

// The live turn, if one is on screen.
function currentLiveTurn() {
    const el = document.querySelector('.message.assistant.streaming');
    return el && window.Transcript ? window.Transcript.turnFor(el) : null;
}

// The live turn, creating the streaming bubble first when an event arrives
// before anything else has (a replay, a reconnect).
function liveTurn() {
    let el = document.querySelector('.message.assistant.streaming');
    if (!el) {
        updateConversationStatus(state.lastStatus || 'Working…');
        el = document.querySelector('.message.assistant.streaming');
    }
    const turn = window.Transcript.attach(el, {startedAt: state.turnStartedAt || Date.now()});
    adoptCarriedCalls(el);
    return turn;
}

// Calls that were still going when the live turn was split carry on in the
// bubble that continues it.
function adoptCarriedCalls(el) {
    const carried = state.carriedCalls;
    if (!el || !carried || !carried.length) return;
    state.carriedCalls = null;
    window.Transcript.attach(el, {startedAt: state.turnStartedAt || Date.now()}).adopt(carried);
}

function liveTurnSnapshot() {
    const turn = currentLiveTurn();
    return turn && (turn.hasEntries() || turn.held) ? turn.snapshot() : null;
}

// Fold the running turn's log where it stands and save it as a segment of
// the transcript. Returns false when there was nothing logged.
//
// With carryRunning, calls that have not finished are not folded away with
// the rest: the run goes on, their results are still to come, and they are
// shown, still running, in the bubble that continues the turn. The calls
// named in `ending` are the exception and end here. Without carryRunning
// (the run is over) finish() closes every call.
function sealLiveTurn(outcome, {carryRunning = false, ending = []} = {}) {
    const el = document.querySelector('.message.assistant.streaming');
    const turn = currentLiveTurn();
    if (!el || !turn || !(turn.hasEntries() || turn.held)) return false;
    if (carryRunning) {
        // Only calls that carry on: there is no work done so far to fold.
        if (!turn.hasSettled(ending)) return false;
        state.carriedCalls = (state.carriedCalls || []).concat(turn.releaseRunning(ending));
    }
    const saved = turn.finish({outcome: outcome || 'worked'});
    el.classList.remove('streaming');
    el.classList.add('turn-segment');
    el.querySelectorAll('.streaming-status, .turn-plan, .turn-progress').forEach(node => node.remove());
    state.messages.push({
        role: 'assistant', content: '', segment: true,
        timestamp: new Date().toISOString(), ...saved,
    });
    state.turnStartedAt = Date.now();
    return true;
}

// A message is about to join the transcript while a turn is running (the
// user steers, a progress report or a scheduled result arrives). The work
// logged so far stays above it as a folded segment, and the turn carries on
// in a fresh bubble below it. With nothing logged yet, the placeholder is
// simply moved down by keepStreamingTurnLast().
//
// A command that is still running goes down with the turn. `ending` names
// the calls that stay above instead, because the message is their own.
function splitLiveTurnForInsert({ending = []} = {}) {
    if (sealLiveTurn('worked', {carryRunning: true, ending})) state.resumeLiveTurn = true;
}

// Calls whose visible result is a message in the thread. If that message is
// inserted while its call is still open (a form waits for the user), the
// call ends with the work above the message.
const MESSAGE_CALLS = ['response_to_human', 'report_progress', 'render_html_widget'];

// A live turn is on screen but the server says nothing is running and has
// nothing left to replay (it restarted, or its event buffer is gone).
function settleOrphanedLiveTurn() {
    state.carriedCalls = null;
    const turn = currentLiveTurn();
    if (turn && (turn.hasEntries() || turn.held)) {
        turn.addStatus('This run ended before the page could reconnect to it.');
        sealLiveTurn('stopped');
        saveCurrentConversation();
    } else {
        removeEmptyStreamingStatusBubble();
    }
}

// The final answer often repeats the last thing the model wrote.
function isSameAsAnswer(note, answer) {
    const a = String(note || '').trim().toLowerCase();
    const b = String(answer || '').trim().toLowerCase();
    if (!a || !b) return false;
    return a === b || b.includes(a) || a.includes(b) || similarity(a, b) > 0.8;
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

// ---- Progress bars (driven by `map_progress` WS events from
// copanion_sdk.report_progress). One bar per `label`, updated in place,
// shown in the running turn just above its status line.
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
        if (card) {
            const host = card.parentElement;
            card.remove();
            if (host && host.classList.contains('turn-progress') && !host.children.length) host.remove();
        }
        return;
    }

    let bubble = document.querySelector('.message.assistant.streaming');
    if (!bubble) {
        updateConversationStatus(state.lastStatus || 'Working…');
        bubble = document.querySelector('.message.assistant.streaming');
    }
    let host = bubble.querySelector('.turn-progress');
    if (!host) {
        host = document.createElement('div');
        host.className = 'turn-progress';
        bubble.insertBefore(host, bubble.querySelector('.streaming-status'));
    }
    if (!card) {
        card = document.createElement('div');
        card.id = cardId;
        card.className = 'map-progress';
        card.innerHTML = `
            <div class="map-progress-row">
                <span class="map-progress-label"></span>
                <span class="map-progress-count" data-role="count"></span>
                <span class="map-progress-eta" data-role="eta"></span>
            </div>
            <div class="map-progress-bar"><div class="map-progress-fill" data-role="fill" style="width:0%"></div></div>
            <div class="map-progress-note" data-role="note" hidden></div>
        `;
    }
    // One bar per label; a bar left in an earlier bubble moves to this one.
    if (card.parentElement !== host) host.appendChild(card);

    const pct = total > 0 ? Math.min(100, Math.round((Math.min(done, total) / total) * 100)) : 0;
    const title = card.querySelector('.map-progress-label');
    const fill = card.querySelector('[data-role="fill"]');
    const count = card.querySelector('[data-role="count"]');
    const eta = card.querySelector('[data-role="eta"]');
    const note = card.querySelector('[data-role="note"]');
    if (title) title.textContent = label;
    if (fill) fill.style.width = `${pct}%`;
    if (count) count.textContent = `${done} / ${total} (${pct}%)`;
    if (eta) eta.textContent = data.eta_s && data.eta_s > 0 ? `${formatEta(data.eta_s)} left` : '';
    if (note) {
        const noteText = (data.note || '').toString().trim();
        note.textContent = noteText;
        note.hidden = !noteText;
    }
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

// Escape HTML
function escapeHtml(text) {
    if (!text) return '';
    return String(text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

function removeEmptyStreamingStatusBubble() {
    const assistantMsg = document.querySelector('.message.assistant.streaming');
    if (!assistantMsg) return;
    // A bubble that already holds a work log is not empty.
    const turn = currentLiveTurn();
    if (turn && (turn.hasEntries() || turn.held)) return;
    const contentDiv = messageBody(assistantMsg);
    const hasContent = contentDiv && (contentDiv.textContent || '').trim();
    if (!hasContent && assistantMsg.querySelector('.streaming-status')) {
        if (turn) turn.discard();
        assistantMsg.remove();
    }
}

// Write the status line of a streaming bubble. Only the text changes, so the
// activity mark keeps animating instead of restarting on every event.
function setStreamingStatusText(assistantMsg, status) {
    const statusDiv = assistantMsg.querySelector('.streaming-status');
    if (!statusDiv) return;
    let textEl = statusDiv.querySelector('.streaming-text');
    if (!textEl) {
        statusDiv.innerHTML = `
            <div class="streaming-indicator">
                <div class="streaming-dots" aria-hidden="true">
                    <span></span><span></span><span></span><span></span>
                </div>
                <span class="streaming-text"></span>
            </div>
        `;
        textEl = statusDiv.querySelector('.streaming-text');
    }
    textEl.textContent = status;
}

// Update conversation panel status (streaming indicator)
function updateConversationStatus(status) {
    // After Stop the run may still report a step it had under way. The line
    // keeps saying "Stopping" instead of going back to "Thinking".
    if (state.stopRequested) status = 'Stopping…';
    let assistantMsg = document.querySelector('.message.assistant.streaming');
    
    if (!assistantMsg) {
        assistantMsg = createMessageElement('assistant', '', true);
        messagesContainer.appendChild(assistantMsg);
        state.isStreaming = true;
        // Show the calls that are still going at once, not when their
        // results arrive.
        adoptCarriedCalls(assistantMsg);
    }
    state.lastStatus = status;
    state.resumeLiveTurn = false;
    setStreamingStatusText(assistantMsg, status);
    // Keep the live plan panel attached to the (possibly just-created) bubble.
    renderInlinePlan();
    // Keep the in-progress turn at the very bottom of the chat.
    keepStreamingTurnLast();
}

// Status icons mirror the interactive CLI plan rendering.
const PLAN_STATUS_ICONS = { todo: '○', doing: '●', done: '✓', skipped: '–' };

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
            desc += ` <span class="plan-result">${escapeHtml(String(s.result))}</span>`;
        }
        return `<div class="plan-step plan-${status}">`
            + `<span class="plan-icon">${icon}</span>`
            + `<span class="plan-desc">${desc}</span></div>`;
    }).join('');
    // Only the subagents still at work; the Activity panel keeps the others.
    const active = [...state.subagentProgress.values()];
    const children = active.slice(-5);
    const more = active.length - children.length;
    const childRows = children.map(child => {
        let detail = escapeHtml(child.phase);
        if (child.activity && child.activity !== child.phase) {
            detail += `, <span class="subagent-activity">${escapeHtml(child.activity)}</span>`;
        }
        if (child.completed !== null && child.total > 0) {
            detail += `, <span class="subagent-count">${child.completed}/${child.total}</span>`;
        }
        return `<div class="turn-subagent">`
            + `<span class="turn-subagent-icon">●</span>`
            + `<span class="turn-subagent-label">${escapeHtml(child.label)}</span>`
            + `<span class="turn-subagent-detail">${detail}</span></div>`;
    }).join('');
    const childBlock = children.length
        ? `<div class="turn-subagents"><div class="turn-subagents-head">`
            + `<span>Delegated work</span><span>${active.length} active</span></div>`
            + (more ? `<div class="turn-subagent-more">${more} more subagent${more === 1 ? '' : 's'}</div>` : '')
            + childRows + `</div>`
        : '';
    const planBlock = steps.length
        ? `<div class="turn-plan-head">`
            + `<span class="turn-plan-title">${escapeHtml(String(goal))}</span>`
            + `<span class="turn-plan-progress">${done}/${steps.length}</span></div>`
            + `<div class="turn-plan-steps">${rows}</div>`
        : '';
    return `${planBlock}${childBlock}`;
}

// Keeps the subagents that are running; one that has ended leaves the list.
function updateSubagentProgress(data, render = true) {
    const childId = String(data.child_id || data.label || 'subagent');
    if (['completed', 'failed', 'stopped'].includes(data.status)) {
        state.subagentProgress.delete(childId);
    } else {
        state.subagentProgress.set(childId, {
            label: String(data.label || childId).slice(0, 80),
            phase: String(data.phase || 'working').slice(0, 120),
            activity: String(data.activity || '').slice(0, 120),
            completed: Number.isInteger(data.completed) ? data.completed : null,
            total: Number.isInteger(data.total) ? data.total : null,
        });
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

// Keep the in-progress turn (the streaming assistant bubble holding the work
// log, the plan panel and the status line) as the LAST turn in the chat, below
// any progress-update / steering / scheduled messages that arrive mid-task.
// If the turn's log was folded away to make room for such a message
// (splitLiveTurnForInsert), start the bubble that continues it.
function keepStreamingTurnLast() {
    const streaming = document.querySelector('.message.assistant.streaming');
    if (streaming) {
        if (streaming !== messagesContainer.lastElementChild) messagesContainer.appendChild(streaming);
        return;
    }
    if (state.resumeLiveTurn) {
        state.resumeLiveTurn = false;
        if (state.isStreaming && !state.waitingForHumanInput) {
            updateConversationStatus(state.lastStatus || 'Working…');
        }
    }
}

const COPANION_LOGO_PAIR = `
    <img class="brand-logo brand-logo-dark" src="/chat-static/assets/logo-white.png" alt="">
    <img class="brand-logo brand-logo-light" src="/chat-static/assets/logo-black.png" alt="">
`;

const COPY_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="12" height="12" rx="2.5"/><path d="M5 15H4.5A1.5 1.5 0 0 1 3 13.5v-9A1.5 1.5 0 0 1 4.5 3h9A1.5 1.5 0 0 1 15 4.5V5"/></svg>';
const CHECK_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>';
const COPY_BUTTON_HTML = `<button type="button" class="msg-copy-btn" onclick="copyMessageRaw(this)" title="Copy the reply as Markdown">${COPY_ICON}<span>Copy</span></button>`;

// The reply's own body. Notes inside the work log share its typography
// class, so only direct children count.
function messageBody(el) {
    return el ? el.querySelector(':scope > .message-content') : null;
}

// Create a message element.
//
// Assistant turns have no avatar or name: they are the page's main text. A
// user message is a quiet bubble on the right. Under each sits a meta row
// with the time (and, for finished replies, a copy button).
function createMessageElement(role, content, isStreaming = false, timestamp = null) {
    const messageDiv = document.createElement('div');
    messageDiv.className = `message ${role}${isStreaming ? ' streaming' : ''}`;
    
    const isAssistant = role === 'assistant';
    const timeStr = formatMessageTime(timestamp);
    const copyBtn = (isAssistant && content && !isStreaming) ? COPY_BUTTON_HTML : '';
    // What the user typed is shown as typed; replies are Markdown.
    const body = isAssistant ? formatContent(content) : window.Quote.html(content);
    
    messageDiv.innerHTML = `
        <div class="message-content">${body}</div>
        ${isStreaming ? '<div class="streaming-status"></div>' : ''}
        <div class="message-meta">${copyBtn}<span class="message-time">${timeStr}</span></div>
    `;

    // Store raw content for copy
    if (isAssistant && content) {
        messageDiv.dataset.rawContent = content;
    }
    
    return messageDiv;
}

// Model, reasoning effort and context limits picked in the composer. Empty
// when the user has not picked any: the server then uses its defaults.
function modelSelection() {
    return {
        ...window.ModelPicker?.payload(),
        ...window.ContextMeter?.payload(window.ModelPicker?.current()),
    };
}

// Name the model that wrote a reply, next to its time.
function applyModelLabel(messageEl, used) {
    const meta = messageEl?.querySelector(':scope > .message-meta');
    const info = used && window.ModelPicker ? window.ModelPicker.describe(used.model, used.effort) : null;
    if (!meta || !info) return;
    let label = meta.querySelector('.message-model');
    if (!label) {
        label = document.createElement('span');
        label.className = 'message-model';
        meta.appendChild(label);
    }
    const name = document.createElement('span');
    name.className = 'message-model-name';
    name.textContent = info.model;
    name.title = info.model;    // a long id is cut short on the page
    label.replaceChildren(name);
    if (info.effort) {
        const effort = document.createElement('span');
        effort.className = 'message-model-effort';
        effort.textContent = info.effort;
        label.appendChild(effort);
    }
}

// Label a reply that is not an ordinary answer: an error, or a question the
// agent is waiting on.
function markMessage(messageEl, kind) {
    const text = kind === 'error' ? 'Something went wrong' : 'Copanion needs your reply';
    messageEl.classList.add(kind === 'error' ? 'is-error' : 'needs-reply');
    let label = messageEl.querySelector('.message-label');
    if (!label) {
        label = document.createElement('div');
        label.className = 'message-label';
        const contentDiv = messageBody(messageEl);
        if (contentDiv) contentDiv.before(label);
        else messageEl.prepend(label);
    }
    label.textContent = text;
}

// Turn a streaming bubble into a finished reply: no status line or live
// indicators, final text, delivery time and a copy button.
function settleMessageElement(messageEl, content, deliveredAt, asPlainText = false) {
    messageEl.classList.remove('streaming');
    messageEl.querySelectorAll('.streaming-status, .turn-plan, .turn-progress').forEach(node => node.remove());
    const contentDiv = messageBody(messageEl);
    if (contentDiv) {
        if (asPlainText) contentDiv.textContent = content || '';
        else contentDiv.innerHTML = formatContent(content);
    }
    const timeEl = messageEl.querySelector('.message-time');
    if (timeEl) timeEl.textContent = formatMessageTime(deliveredAt);
    if (content) {
        messageEl.dataset.rawContent = content;
        const meta = messageEl.querySelector('.message-meta');
        if (meta && !meta.querySelector('.msg-copy-btn')) {
            meta.insertAdjacentHTML('afterbegin', COPY_BUTTON_HTML);
        }
    }
}

// Copy raw markdown from a message
function copyMessageRaw(btn) {
    const msgDiv = btn.closest('.message');
    const raw = msgDiv ? msgDiv.dataset.rawContent : '';
    if (raw) {
        navigator.clipboard.writeText(raw).then(() => {
            btn.classList.add('copied');
            btn.innerHTML = `${CHECK_ICON}<span>Copied</span>`;
            setTimeout(() => {
                btn.classList.remove('copied');
                btn.innerHTML = `${COPY_ICON}<span>Copy</span>`;
            }, 2000);
        }).catch(() => showNotification('Could not copy', 'error'));
    }
}

// Format a timestamp for the line under a message: the time for today,
// with the date for older messages. The hour style (12 or 24) follows the
// browser's locale; the wording stays English like the rest of the page.
function formatMessageTime(timestamp) {
    const date = timestamp ? new Date(timestamp) : new Date();
    if (Number.isNaN(date.getTime())) return '';
    let hourCycle;
    try {
        hourCycle = new Intl.DateTimeFormat(undefined, {hour: 'numeric'}).resolvedOptions().hourCycle;
    } catch (_) { /* default to the en-US style */ }
    const timeOptions = {hour: 'numeric', minute: '2-digit'};
    if (hourCycle) timeOptions.hourCycle = hourCycle;
    const timeStr = date.toLocaleTimeString('en-US', timeOptions);
    const now = new Date();
    if (date.toDateString() === now.toDateString()) return timeStr;
    const dateOptions = date.getFullYear() === now.getFullYear()
        ? {month: 'short', day: 'numeric'}
        : {year: 'numeric', month: 'short', day: 'numeric'};
    return `${date.toLocaleDateString('en-US', dateOptions)}, ${timeStr}`;
}

// Format message content as Markdown (see markdown.js).
function formatContent(content) {
    if (!content) return '';
    if (typeof window.renderMarkdown === 'function') return window.renderMarkdown(content);
    return escapeHtml(content).replace(/\n/g, '<br>');
}

// Open image in a modal for full-size viewing
function openImageModal(imageUrl) {
    // Create modal if it doesn't exist
    let modal = document.getElementById('imageModal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'imageModal';
        modal.className = 'image-modal';
        modal.setAttribute('role', 'dialog');
        modal.setAttribute('aria-modal', 'true');
        modal.setAttribute('aria-label', 'Picture');
        modal.innerHTML = `
            <div class="image-modal-content">
                <button type="button" class="image-modal-close" onclick="closeImageModal()" aria-label="Close picture">&times;</button>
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
    if (!imageModalShown()) popupOpeners.set(modal, document.activeElement);
    modal.style.display = 'flex';
    modal.querySelector('.image-modal-close').focus();
}

// Close image modal
function closeImageModal() {
    const modal = imageModalShown();
    if (!modal) return;
    modal.style.display = 'none';
    returnPopupFocus(modal);
}

// ==================== Popups over the page ====================
// The enlarged picture and the token usage dialog are plain elements laid
// over the page. (The delete confirmation and the evidence viewer are native
// <dialog>s, which do all of this by themselves.) Each takes focus when it
// opens, keeps Tab inside while it is open, and on closing gives focus back
// to what had it before.

const popupOpeners = new Map();   // popup -> the element that had focus when it opened

function imageModalShown() {
    const modal = document.getElementById('imageModal');
    return modal && getComputedStyle(modal).display !== 'none' ? modal : null;
}

function tokenUsageShown() {
    const overlay = document.getElementById('tokenModalOverlay');
    return overlay && overlay.classList.contains('active') ? overlay : null;
}

// The picture is drawn over the dialog when both are open.
function topPopup() {
    return imageModalShown() || tokenUsageShown();
}

function returnPopupFocus(popup) {
    const opener = popupOpeners.get(popup);
    popupOpeners.delete(popup);
    if (opener && opener !== document.body && opener.isConnected && typeof opener.focus === 'function') {
        opener.focus({preventScroll: true});
    }
}

// Escape closes one thing, whatever is on top: the picture, then the token
// usage dialog, then the attached-files popover.
function closeTopPopup() {
    if (document.querySelector('dialog[open]')) return false;   // closes itself
    if (imageModalShown()) closeImageModal();
    else if (tokenUsageShown()) closeTokenUsage();
    else if (state._filesUi && state._filesUi.drawerOpen) closeFilesDrawer();
    else return false;
    return true;
}

// The controls Tab stops at inside a popup, in order.
function popupStops(popup) {
    return [...popup.querySelectorAll('button, select, input, textarea, a[href]')]
        .filter(el => !el.disabled && el.getClientRects().length);
}

function setupPopupKeys() {
    // Save works wherever the focus is while a file is being edited; the
    // editor itself handles the key first.
    document.addEventListener('keydown', (e) => {
        if (!(e.metaKey || e.ctrlKey) || e.altKey || e.shiftKey || e.key.toLowerCase() !== 's') return;
        if (e.defaultPrevented || state.editorMode !== 'edit') return;
        e.preventDefault();
        editorSave();
    });
    document.addEventListener('keydown', (e) => {
        if (e.defaultPrevented) return;
        if (e.key === 'Escape') {
            if (closeTopPopup()) e.preventDefault();
            return;
        }
        if (e.key !== 'Tab') return;
        // Tab goes round the controls of the open popup and nowhere else.
        const popup = topPopup();
        if (!popup || document.querySelector('dialog[open]')) return;
        const stops = popupStops(popup);
        if (!stops.length) return;
        e.preventDefault();
        const at = stops.indexOf(document.activeElement);
        const next = e.shiftKey ? (at <= 0 ? stops.length - 1 : at - 1) : (at + 1) % stops.length;
        stops[next].focus();
    });
    // Focus sent elsewhere while a popup is open (the page focuses the
    // message box when a run ends) comes back to the popup.
    document.addEventListener('focusin', (e) => {
        const popup = topPopup();
        if (!popup || popup.contains(e.target) || document.querySelector('dialog[open]')) return;
        const home = popup.querySelector('[tabindex="-1"]') || popupStops(popup)[0];
        if (home) home.focus();
    });
}

// Truncate long output
function truncateOutput(output, maxLength) {
    if (!output) return '';
    if (output.length <= maxLength) return output;
    return output.substring(0, maxLength) + '\n... (truncated)';
}

// What a turn ran on. The event that ends the turn says; the start of the
// turn said so too, but a page reloaded during the turn, or showing another
// conversation when it started, was not there for that.
function turnModelFrom(data) {
    if (data && data.model) {
        return {model: String(data.model), effort: String(data.reasoning_effort || '')};
    }
    return state.turnModel;
}

// When a turn that ended while the page was elsewhere began and ended. One
// that was watched to its end goes by the page's own clock.
function turnTimesFrom(data) {
    const startedAt = Number(data.started_at) * 1000, endedAt = Number(data.finished_at) * 1000;
    return data.replayed && startedAt > 0 && endedAt >= startedAt ? {startedAt, endedAt} : {};
}

// Finish the running turn: fold its work log and show the answer under it.
function finishAssistantMessage(content, steps, toolCalls, options = {}) {
    // Calls carried over from a split that have no bubble yet end with the turn.
    if (state.carriedCalls && state.carriedCalls.length) liveTurn();
    let assistantMsg = document.querySelector('.message.assistant.streaming');
    const deliveredAt = new Date(options.endedAt || Date.now()).toISOString();
    const outcome = options.outcome || 'worked';
    let saved = null;

    // The streaming bubble normally sits last (keepStreamingTurnLast). If
    // newer transcript messages ended up after it anyway, finalizing it in
    // place would put the answer before messages that happened earlier: keep
    // its log where it is and append the answer at the chronological end.
    if (assistantMsg && assistantMsg.nextElementSibling) {
        if (!sealLiveTurn(outcome)) {
            const stale = currentLiveTurn();
            if (stale) stale.discard();
            assistantMsg.remove();
        }
        assistantMsg = null;
    }
    
    if (!assistantMsg) {
        assistantMsg = createMessageElement('assistant', content, false, deliveredAt);
        messagesContainer.appendChild(assistantMsg);
    } else {
        const turn = currentLiveTurn();
        if (turn) {
            // The last thing the model wrote is usually the answer itself.
            turn.settleAgainst(content, isSameAsAnswer);
            if (turn.hasEntries()) saved = turn.finish({outcome, startedAt: options.startedAt, endedAt: options.endedAt});
            else turn.discard();
        }
        // The streaming bubble was created when the agent started working.
        // Once the reply is delivered, show the delivery time in chat history.
        settleMessageElement(assistantMsg, content, deliveredAt);
    }
    const used = options.used || state.turnModel;
    applyModelLabel(assistantMsg, used);
    
    // Add message to state
    state.messages.push({
        role: 'assistant',
        content: content,
        timestamp: deliveredAt,
        ...(used ? {model: used.model, effort: used.effort} : {}),
        ...(saved || {})
    });
    state.turnModel = null;
    state.turnStartedAt = null;
    state.lastStatus = '';
    state.resumeLiveTurn = false;
    
    // Save conversation to history after each assistant response
    saveCurrentConversation();
    // Offer the files this turn produced under the reply.
    attachTurnFiles(assistantMsg, state.messages[state.messages.length - 1]);
    
    state.isStreaming = false;
    messageInput.focus();
}

// The server echoes what a user sends (a task, guidance for the running
// task) to everyone watching the conversation. In the tab that sent it the
// message is already in the thread, marked as waiting for that echo: settle
// it and report that nothing needs drawing. Anywhere else (another tab,
// another device, this tab after it took over a copy without the message)
// there is no such message and the caller draws it.
function claimOwnMessage(text, kind, seq, turnId) {
    const settle = message => {
        delete message.awaitingEcho;
        if (typeof seq === 'number') message.echoed = seq;
        if (turnId) message.turnId = turnId;
        return true;
    };
    const users = state.messages.filter(m => m && m.role === 'user');
    const waiting = users.find(m => m.awaitingEcho === kind && m.content === text);
    if (waiting) return settle(waiting);
    // Conversations saved before messages were marked: the last thing the
    // user said, if it reads the same and nothing has settled it yet.
    const last = users[users.length - 1];
    if (last && last.content === text && !last.awaitingEcho
            && last.echoed === undefined && !last.answersQuestion) {
        return settle(last);
    }
    return false;
}

// A run started from another tab or device has reached this one.
function followRunStartedElsewhere() {
    clearStepsPanel();
    state.currentPlan = null;
    state.currentTurnStep = null;
    state.waitingForHumanInput = false;
    state.pendingQuestionId = '';
    state.stopRequested = false;
    state.isStreaming = true;
    setActionButtonStop();
    updateStepsStatus('running', 'Running');
    updateConversationStatus('Starting…');
}

// Guidance for the running task, as a message in the thread. The work logged
// so far stays above it; the turn carries on below.
function showSteerMessage(content, {timestamp = null, echoed, awaitingEcho} = {}) {
    const at = timestamp || new Date().toISOString();
    splitLiveTurnForInsert();
    messagesContainer.appendChild(createMessageElement('user', content, false, at));
    state.messages.push({
        role: 'user', content, timestamp: at, steer: true,
        ...(awaitingEcho ? {awaitingEcho} : {}),
        ...(typeof echoed === 'number' ? {echoed} : {}),
    });
    saveCurrentConversation();
    // Keep the in-progress turn below the steering message.
    keepStreamingTurnLast();
}

// Handle a result delivered from a background scheduled task
// Handle ask_human: show the agent's question in the main chat and activate
// the main input box so the user can respond naturally.
//
// The server keeps the question open until someone answers it and says so
// again to every client that subscribes meanwhile (`pending: true`): after a
// reload, after a look at another conversation, in a second tab. The question
// is then already in the saved transcript, and only the waiting state has to
// come back.
function handleAskHuman(data) {
    const questionId = String(data.question_id || '');
    const text = String(data.question || '');
    const shown = !!questionId && state.messages.some(m => m.askHuman && m.questionId === questionId);
    const answered = !!questionId && state.messages.some(m => m.role === 'user' && m.answersQuestion === questionId);
    // A replay of a question this transcript has already answered; the
    // events that follow it carry on from there.
    if (answered && !data.pending) return;

    if (!shown) {
        const deliveredAt = new Date().toISOString();
        // The question closes this stretch of work: fold the log above it. The
        // turn carries on in a new bubble once the user has answered.
        let assistantMsg = document.querySelector('.message.assistant.streaming');
        let saved = null;
        if (assistantMsg) {
            const turn = currentLiveTurn();
            if (turn && (turn.hasEntries() || turn.held)) saved = turn.finish({outcome: 'worked'});
            else if (turn) turn.discard();
            settleMessageElement(assistantMsg, text, deliveredAt);
        } else {
            // No streaming message — create a fresh assistant message
            assistantMsg = createMessageElement('assistant', text, false, deliveredAt);
            messagesContainer.appendChild(assistantMsg);
        }
        markMessage(assistantMsg, 'ask');
        state.messages.push({
            role: 'assistant', content: text, timestamp: deliveredAt, askHuman: true,
            ...(questionId ? {questionId} : {}),
            ...(saved || {})
        });
        saveCurrentConversation();
    } else {
        // The question is on screen. Re-subscribing put a "Working…" bubble
        // under it, which no longer applies: the run is waiting for the user.
        removeEmptyStreamingStatusBubble();
    }

    // Enable the main input box for the user's response
    state.pendingQuestionId = questionId;
    state.isStreaming = false;
    state.waitingForHumanInput = true;
    setActionButtonSend();
    updateStepsStatus('idle', 'Waiting for your input');
    messageInput.placeholder = PLACEHOLDER.reply;
    // A question that arrives is the next thing to act on; one that is only
    // being restored should not pull the focus away from what the user is doing.
    if (!data.pending) messageInput.focus();

    if (!shown) scrollToBottom();
}

// The server's word that a question has been answered. In the tab that sent
// the answer this changes nothing. Another client watching the conversation
// (a second tab, or this one catching up after a reload) shows the reply and
// goes back to following the run.
function handleQuestionAnswered(data) {
    const questionId = String(data.question_id || '');
    const known = !!questionId && state.messages.some(m => m.role === 'user' && m.answersQuestion === questionId);
    if (!known) {
        const reply = String(data.response || '');
        const timestamp = new Date().toISOString();
        splitLiveTurnForInsert();
        messagesContainer.appendChild(createMessageElement('user', reply, false, timestamp));
        state.messages.push({
            role: 'user', content: reply, timestamp,
            ...(questionId ? {answersQuestion: questionId} : {}),
        });
        saveCurrentConversation();
        keepStreamingTurnLast();
        scrollToBottom();
    }
    if (state.waitingForHumanInput && (!state.pendingQuestionId || state.pendingQuestionId === questionId)) {
        state.waitingForHumanInput = false;
        state.pendingQuestionId = '';
        state.isStreaming = true;
        if (!state.turnStartedAt) state.turnStartedAt = Date.now();
        setActionButtonStop();
        updateStepsStatus('running', 'Resuming...');
        updateConversationStatus('Working…');
    }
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

    let headerLine = `**Scheduled task: ${taskName}**`;
    if (executedAt) {
        headerLine += `\n_Ran at ${executedAt}_`;
    }
    if (isError) {
        headerLine += `\nStatus: ${status}`;
        if (data.error) {
            headerLine += ` (${data.error})`;
        }
    }

    const fullContent = headerLine + '\n\n' + (data.content || '(No result content)');

    // Create a new assistant message bubble (below the work logged so far,
    // if a task is running)
    splitLiveTurnForInsert();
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
        const contentDiv = messageBody(msgEl);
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
            `title="Download the full progress report">Download full report` +
            ` <span class="report-download-name">${escapeHtml(name)}</span></a>`;
        const panel = msgEl.querySelector('.progress-card-panel');
        const contentDiv = messageBody(msgEl);
        if (panel) panel.appendChild(linkWrap);
        else if (contentDiv) contentDiv.appendChild(linkWrap);
    }

    if (!isUpdate) {
        // A new report goes below the work logged so far.
        splitLiveTurnForInsert({ending: MESSAGE_CALLS});
        messagesContainer.appendChild(msgEl);
    }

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
    const hadLiveTurn = !!document.querySelector('.message.assistant.streaming');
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
        // The form goes below the work logged so far.
        splitLiveTurnForInsert({ending: MESSAGE_CALLS});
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
    if (hadLiveTurn) {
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
        // A pinch over this frame must not zoom the whole app (see zoom.js).
        window.addEventListener('wheel', event => { if (event.ctrlKey) event.preventDefault(); }, {passive: false});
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
        const contentDiv = messageBody(msgEl);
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
    badge.textContent = 'Frozen, read only';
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

// Show an error in the conversation. The work logged before it stays, folded.
function showError(errorMessage) {
    const text = String(errorMessage || 'The task failed.');
    const deliveredAt = new Date().toISOString();
    if (state.carriedCalls && state.carriedCalls.length) liveTurn();
    let assistantMsg = document.querySelector('.message.assistant.streaming');
    let saved = null;

    if (assistantMsg) {
        const turn = currentLiveTurn();
        if (turn && (turn.hasEntries() || turn.held)) saved = turn.finish({outcome: 'failed'});
        else if (turn) turn.discard();
        settleMessageElement(assistantMsg, text, deliveredAt, true);
    } else if (state.messages.length === 0) {
        // Nothing on screen to attach it to.
        showNotification(text, 'error');
        setActionButtonSend();
        return;
    } else {
        assistantMsg = createMessageElement('assistant', '', false, deliveredAt);
        settleMessageElement(assistantMsg, text, deliveredAt, true);
        messagesContainer.appendChild(assistantMsg);
    }
    markMessage(assistantMsg, 'error');
    state.messages.push({
        role: 'assistant', content: text, timestamp: deliveredAt, error: true,
        ...(saved || {})
    });
    state.turnModel = null;
    state.turnStartedAt = null;
    state.resumeLiveTurn = false;
    saveCurrentConversation();
    
    setActionButtonSend();
}

// Send message
async function sendMessage() {
    const typed = messageInput.value.trim();

    const content = quoteTray.compose(typed);
    if (!content) return;
    if (isSessionDeleted(state.sessionId)) leaveDeletedConversation();

    // ── ask_human response path ──
    // When the agent is waiting for user input via ask_human, the next
    // message from the user is sent as a response, not a new task.
    if (state.waitingForHumanInput) {
        if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
            // The answer cannot reach the run. It stays in the box, to be
            // sent after reconnecting; the question is still open then.
            showNotification('Reconnect before replying to Copanion', 'error');
            return;
        }
        // Add the user's answer to the chat
        const questionId = state.pendingQuestionId;
        const userMessage = createMessageElement('user', content);
        messagesContainer.appendChild(userMessage);
        state.messages.push({
            role: 'user', content: content, timestamp: new Date().toISOString(),
            ...(questionId ? {answersQuestion: questionId} : {}),
        });

        // Persist immediately — if the WS dies before the agent emits
        // its next event, the user's reply is still in the localStorage
        // history list when the page is refreshed.
        saveCurrentConversation();

        // Clear input and restore placeholder
        messageInput.value = '';
        quoteTray.clear();
        messageInput.placeholder = PLACEHOLDER.idle;
        autoResizeTextarea();

        // Send response via WebSocket
        state.ws.send(JSON.stringify({
            type: 'ask_human_response',
            response: content,
            session_id: state.sessionId,
            ...(questionId ? {question_id: questionId} : {}),
        }));

        // Resume streaming state — the agent will continue execution
        state.waitingForHumanInput = false;
        state.pendingQuestionId = '';
        state.isStreaming = true;
        state.turnStartedAt = Date.now();
        setActionButtonStop();
        updateStepsStatus('running', 'Resuming...');
        updateConversationStatus('Working…');

        scrollToBottom(true);
        return;
    }

    if (state.isStreaming) {
        // A run that is being stopped takes no steering; the text stays in
        // the box and can be sent once the run has ended.
        if (state.stopRequested) return;
        sendSteerMessage(content);
        return;
    }
    
    // Clear welcome message if present
    const welcomeMessage = messagesContainer.querySelector('.welcome-message');
    if (welcomeMessage) {
        welcomeMessage.remove();
    }
    
    // Reset per-turn live indicators so a new task never shows a stale
    // plan / step from the previous one.
    clearStepsPanel();
    state.currentPlan = null;
    state.currentTurnStep = null;
    state.subagentProgress.clear();
    beginTurnFiles();
    
    // Add user message
    const userMessage = createMessageElement('user', content);
    window.MessageEdit?.offer(userMessage);
    messagesContainer.appendChild(userMessage);
    
    state.messages.push({
        role: 'user',
        content: content,
        timestamp: new Date().toISOString(),
        // Until the server echoes the task back (see claimOwnMessage).
        awaitingEcho: 'task'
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
    quoteTray.clear();
    autoResizeTextarea();
    
    scrollToBottom(true);
    
    // Mark as streaming and switch to stop button
    state.isStreaming = true;
    state.turnStartedAt = Date.now();
    setActionButtonStop();
    updateStepsStatus('running', 'Running');
    // Show the turn right away; the first server event may take a moment.
    updateConversationStatus('Starting…');
    
    // Send via WebSocket if connected
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        console.log('Sending message with session ID:', state.sessionId);
        state.ws.send(JSON.stringify({ 
            task: content,
            session_id: state.sessionId,  // Include session ID for file access
            ...modelSelection()
        }));
    } else {
        // WebSocket not open. The HTTP /run endpoint blocks without
        // streaming, which is exactly what produces the "Sending request
        // via HTTP..." stuck-panel symptom users complain about. Push
        // hard on reconnecting before we resort to it.
        updateConversationStatus('Reconnecting…');
        const sessionId = state.sessionId;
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
        if (state.sessionId !== sessionId) {
            // The user moved on to another conversation, which must not get
            // this message.
            showNotification('Your last message was not sent. Open its conversation to send it again.', 'warning');
            return;
        }
        if (reconnected) {
            console.log('WebSocket reconnected, sending via WS');
            // The subscribe sent on reconnect reported "nothing running".
            state.isStreaming = true;
            setActionButtonStop();
            updateConversationStatus('Starting…');
            state.ws.send(JSON.stringify({
                task: content,
                session_id: state.sessionId,
                ...modelSelection()
            }));
        } else {
            // True fallback to non-streaming HTTP. Warn the user explicitly
            // — agent.run() blocks until the entire task is done so the
            // steps panel will not update in the meantime.
            console.warn('WebSocket still not connected, falling back to HTTP');
            showNotification('Live updates are unavailable. The answer will appear when the task finishes.', 'info');
            // Nothing is echoed back on this path.
            state.messages.forEach(m => {
                if (m.awaitingEcho === 'task' && m.content === content) delete m.awaitingEcho;
            });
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
    messageBody(messageEl).before(tag);
}

function receiveReportSteering(data) {
    if (!data.steering_id || typeof data.message !== 'string' || !data.report_reference?.id) return;
    if (state.messages.some(message => message.steeringId === data.steering_id)) return;
    const message = {
        role: 'user', content: data.message,
        timestamp: new Date((data.received_at || Date.now() / 1000) * 1000).toISOString(),
        steeringId: data.steering_id, reportReference: data.report_reference,
    };
    splitLiveTurnForInsert();
    const element = createMessageElement('user', message.content, false, message.timestamp);
    appendReportReference(element, message.reportReference);
    messagesContainer.appendChild(element);
    state.messages.push(message);
    saveCurrentConversation();
    keepStreamingTurnLast();
    if (!data.replayed) {
        updateStepsStatus('running', 'Steer queued');
        scrollToBottom(true);
    }
}

function sendSteerMessage(content) {
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
        // The guidance cannot reach the run. It stays in the box, to be sent
        // after reconnecting, and the thread shows nothing that was not said.
        showNotification('Reconnect before steering this task', 'error');
        return;
    }
    // Steering is a live amendment to the current task, not a new task.
    // Keep it in the transcript so refresh/reconnect preserves what the user
    // asked Copanion to change while work was in progress.
    showSteerMessage(content, {awaitingEcho: 'steer'});

    messageInput.value = '';
    quoteTray.clear();
    autoResizeTextarea();
    scrollToBottom(true);

    state.ws.send(JSON.stringify({
        type: 'steer',
        message: content,
        session_id: state.sessionId
    }));
    updateStepsStatus('running', 'Steering...');
}

// Send message via HTTP (fallback)
async function sendMessageHTTP(content) {
    updateConversationStatus('Working without live updates…');
    updateStepsStatus('running', 'Processing...');
    
    try {
        const response = await fetch('/run', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ task: content, ...modelSelection() })
        });
        
        const data = await response.json();
        
        if (data.success) {
            finishAssistantMessage(data.result, 0, 0);
            updateStepsStatus('idle', 'Completed');
        } else {
            showError(data.error || 'Task failed');
            updateStepsStatus('idle', 'Error');
        }
    } catch (error) {
        showError(error.message);
        updateStepsStatus('idle', 'Error');
    }
}

// Reset the per-task indicators before a new task starts.
function clearStepsPanel() {
    state.subagentProgress.clear();
    updateStepsStatus('idle', 'Ready');
}

// Clear conversation
function clearConversation() {
    if (!leaveConversationFiles()) return;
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
    state.turnStartedAt = null;
    state.lastStatus = '';
    state.resumeLiveTurn = false;
    state.carriedCalls = null;
    messageInput.placeholder = PLACEHOLDER.idle;
    
    // A fresh conversation must not re-attach to the previous task.
    state.sessionId = generateSessionId();
    rememberSessionId(state.sessionId);
    console.log('New conversation session ID:', state.sessionId);
    window.ContextMeter?.show(null);
    window.SideChat?.refresh();
    quoteTray.clear();
    // Detach from any previous session subscription on the server so its
    // in-flight events stop streaming into this fresh conversation.
    sendSubscribe();
    
    // Clear files in memory (new session has no files yet)
    state.uploadedFiles = [];
    renderUploadedFiles();

    // Close the previous conversation's files: a new one has none yet.
    closeCanvas();
    setRightPanelVisible(false);

    messagesContainer.innerHTML = `
        <div class="welcome-message">
            <div class="welcome-icon" aria-hidden="true">
                ${COPANION_LOGO_PAIR}
            </div>
            <p id="welcomeGreeting" class="welcome-greeting">${state.displayName ? `Hi, ${escapeHtml(state.displayName)}` : ''}</p>
            <h2 id="welcomeTitle">What are we working on?</h2>
        </div>
    `;
    // A new conversation is followed from its first item, wherever the
    // previous one was being read.
    state.stickToBottom = true;
    _threadTop = 0;
    updateStepsStatus('idle', 'Idle');
    
    // Update history list to show no active conversation
    renderHistoryList();
    
    // Nothing is cleared on the server. The next message goes out under a new
    // session id and the server keeps one context per session, so a new chat
    // starts empty by itself. Posting to /context/clear here emptied the
    // context of the conversation being left: coming back to it, the agent had
    // forgotten it, and a task still running in it lost what it had done.
}

// ==================== Thread following ====================
//
// One rule for everything that can change the thread under the reader. A
// reader who is at the bottom stays at the bottom: when a message, a work-log
// row or a late picture adds height, and when the thread's own box changes
// size (the panel opens or closes, the window is resized, the composer
// grows). A reader who has moved up, by any amount, is left where they are
// until they come back to the bottom or send a message.
//
// state.stickToBottom holds which of the two the reader is. It changes in
// three places only: a scroll event (below), a click inside the thread that
// changed its height (the reader opened something to read it), and a forced
// scrollToBottom (the reader sent a message or opened a conversation).
const THREAD_BOTTOM_SLACK = 2;   // px; scroll positions are fractional when zoomed
let _threadTop = 0;              // scrollTop when the thread was last pinned or looked at
let _threadFollowReady = false;

function threadGap() {
    const el = messagesContainer;
    return el.scrollHeight - el.scrollTop - el.clientHeight;
}

function noteThreadScroll() {
    const top = messagesContainer.scrollTop;
    if (threadGap() <= THREAD_BOTTOM_SLACK) {
        state.stickToBottom = true;
    } else if (top < _threadTop) {
        // Only a move upwards means the reader left the bottom. A gap that
        // opens while the position stands still, or grows, is new content
        // that has not been followed yet.
        state.stickToBottom = false;
    }
    _threadTop = top;
}

function ensureThreadFollowing() {
    if (_threadFollowReady || !messagesContainer) return;
    _threadFollowReady = true;
    messagesContainer.addEventListener('scroll', noteThreadScroll, {passive: true});

    // Opening a work-log part, or anything else in the thread that takes
    // room, is the reader choosing what to look at: the thing they clicked
    // must not move, so from then on they count as being where they are.
    // Registered on window so that it runs after the handler that did the
    // opening.
    window.addEventListener('click', event => {
        if (!(event.target instanceof Node) || !messagesContainer.contains(event.target)) return;
        state.stickToBottom = threadGap() <= THREAD_BOTTOM_SLACK;
        _threadTop = messagesContainer.scrollTop;
    });

    if (!window.ResizeObserver) return;
    // The thread's box (panel, window, composer) and each item in it (text
    // that streams in, pictures that load late, rows that are folded away).
    // The callback runs after layout and before the frame is painted, so a
    // reader at the bottom never sees the thread away from it.
    const sizes = new ResizeObserver(() => scrollToBottom());
    sizes.observe(messagesContainer);
    for (const item of messagesContainer.children) sizes.observe(item);
    new MutationObserver(records => {
        for (const record of records) {
            for (const node of record.removedNodes) if (node.nodeType === 1) sizes.unobserve(node);
            for (const node of record.addedNodes) if (node.nodeType === 1) sizes.observe(node);
        }
    }).observe(messagesContainer, {childList: true});
}

// Bring the thread to its end, if the reader is following it. Pass force=true
// for the reader's own actions (sending, steering, opening a conversation),
// where jumping to the latest message is expected; they follow from then on.
function scrollToBottom(force = false) {
    ensureThreadFollowing();
    if (force) state.stickToBottom = true;
    if (state.stickToBottom === false) return;
    messagesContainer.scrollTop = messagesContainer.scrollHeight;
    _threadTop = messagesContainer.scrollTop;
}

// ==================== File Upload Functions ====================

// File icons are defined once, further down (getFileIcon).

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
            `Upload cancelled: ${successCount} uploaded, ${ctrl.total - ctrl.completed} skipped`,
            'info'
        );
    } else if (ctrl.failed.length > 0) {
        showUploadErrorsBar(ctrl.failed.length);
        showNotification(
            `${successCount} uploaded, ${ctrl.failed.length} failed`,
            ctrl.failed.length > successCount ? 'error' : 'info'
        );
    } else if (successCount > 0) {
        showNotification(successCount === 1 ? 'File uploaded' : `${successCount} files uploaded`, 'success');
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
    text.textContent = `Uploading ${ctrl.completed} of ${ctrl.total} (${pct}%)`;
    // Mirror in the always-visible summary strip so the user sees activity
    // even when the drawer is collapsed.
    if (inline) {
        if (ctrl.active) {
            inline.hidden = false;
            inline.textContent = `uploading ${ctrl.completed}/${ctrl.total} (${pct}%)`;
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
    const lines = failed.slice(0, 25).map(f => `${f.file.name}: ${f.error}`);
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

const NOTIFICATION_ICONS = {
    success: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>',
    error: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 7v6"/><path d="M12 17h.01"/><circle cx="12" cy="12" r="9"/></svg>',
    info: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 11v6"/><path d="M12 7h.01"/><circle cx="12" cy="12" r="9"/></svg>',
};

// Show notification toast
function showNotification(message, type = 'info') {
    // Remove existing notification
    const existing = document.querySelector('.upload-notification');
    if (existing) existing.remove();
    
    const notification = document.createElement('div');
    notification.className = `upload-notification ${type}`;
    notification.setAttribute('role', type === 'error' ? 'alert' : 'status');
    notification.innerHTML = `
        <span class="notification-icon" aria-hidden="true">${NOTIFICATION_ICONS[type] || NOTIFICATION_ICONS.info}</span>
        <span class="notification-text"></span>
    `;
    notification.querySelector('.notification-text').textContent = String(message == null ? '' : message);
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
            ? 'No files'
            : `${count} file${count === 1 ? '' : 's'}`;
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

    // The attachments chip only shows when there is something to show.
    area.classList.toggle('has-files', count > 0 || fc > 0);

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
                <div class="file-chip-dense${selected ? ' selected' : ''}" title="${_escHtml(f.name)} (${formatFileSize(f.size)})">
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
    placeFilesDrawer();
}

// Where the attached-files popover opens, and how tall it may be. Above the
// composer when it fits there, as it does in a conversation. On the start
// screen the composer sits mid-page with less room over it: the popover then
// opens on the side with more room. Either way it is no taller than that
// room, so its header and toolbar stay inside the window and the list of
// files scrolls.
const FILES_DRAWER_GAP = 8;        // between the composer and the popover
const FILES_DRAWER_EDGE = 8;       // between the popover and the edge of the column
const FILES_DRAWER_SHARE = 0.55;   // of the window's height: the 55vh cap in styles.css
let _filesDrawerRoom = '';         // the room the popover was last placed for
let _filesDrawerWatch = 0;

// Free height over and under the composer, inside the chat column.
function filesDrawerRoom() {
    const area = document.getElementById('fileUploadArea');
    const column = area.closest('.chat-main');
    const bounds = column ? column.getBoundingClientRect() : {top: 0, bottom: window.innerHeight};
    const box = area.getBoundingClientRect();
    const spare = FILES_DRAWER_GAP + FILES_DRAWER_EDGE;
    return [box.top - Math.max(0, bounds.top) - spare, Math.min(window.innerHeight, bounds.bottom) - box.bottom - spare]
        .map(px => Math.max(0, Math.floor(px)));
}

function placeFilesDrawer() {
    const drawer = document.getElementById('filesDrawer');
    const list = document.getElementById('filesDrawerList');
    if (!drawer || drawer.hidden || !list || !document.getElementById('fileUploadArea')) return;
    const [above, below] = filesDrawerRoom();
    // The height with every row showing, added up from the parts. Lifting the
    // limit and reading the box back would not do: with reduced motion on,
    // styles.css gives every style change a (very short) transition, so in the
    // same task the box still has its old height.
    const full = drawer.scrollHeight + (drawer.offsetHeight - drawer.clientHeight)
        + list.scrollHeight - list.clientHeight;
    const wanted = Math.min(full, window.innerHeight * FILES_DRAWER_SHARE);
    const side = wanted <= above || above >= below ? 'above' : 'below';
    const room = `${side === 'below' ? below : above}px`;
    if (drawer.dataset.side !== side) drawer.dataset.side = side;
    if (drawer.style.getPropertyValue('--drawer-room') !== room) drawer.style.setProperty('--drawer-room', room);
    _filesDrawerRoom = `${above},${below}`;
    if (!_filesDrawerWatch) _filesDrawerWatch = requestAnimationFrame(watchFilesDrawer);
}

// While the popover is open it follows the composer, which moves when the
// window is resized, when the text box grows, when the start screen gives way
// to a conversation, and (with reduced motion on) a frame after any of these.
function watchFilesDrawer() {
    const drawer = document.getElementById('filesDrawer');
    _filesDrawerWatch = 0;
    if (!drawer || drawer.hidden) return;
    if (filesDrawerRoom().join() !== _filesDrawerRoom) placeFilesDrawer();
    if (!_filesDrawerWatch) _filesDrawerWatch = requestAnimationFrame(watchFilesDrawer);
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

// One quiet line icon per broad kind of file.
const FILE_ICON_PATHS = {
    image: '<rect x="3.5" y="4.5" width="17" height="15" rx="2.5"/><circle cx="9" cy="10" r="1.6"/><path d="M4 17l5-4.5 3.5 3 3-2.5 4.5 4"/>',
    code: '<path d="M9 8l-4 4 4 4"/><path d="M15 8l4 4-4 4"/>',
    data: '<rect x="3.5" y="4.5" width="17" height="15" rx="2.5"/><path d="M3.5 10h17"/><path d="M3.5 14.5h17"/><path d="M10 4.5v15"/>',
    archive: '<path d="M4 8.5h16v9a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2z"/><path d="M3.5 4.5h17v4h-17z"/><path d="M10 12.5h4"/>',
    file: '<path d="M13.5 3.5H7.5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h9a2 2 0 0 0 2-2V8.5z"/><path d="M13.5 3.5v5h5"/>',
};
const FILE_ICON_KINDS = {
    jpg: 'image', jpeg: 'image', png: 'image', gif: 'image', svg: 'image', webp: 'image', bmp: 'image',
    py: 'code', js: 'code', ts: 'code', tsx: 'code', jsx: 'code', html: 'code', css: 'code', sh: 'code',
    json: 'code', xml: 'code', yaml: 'code', yml: 'code', toml: 'code', ipynb: 'code',
    xls: 'data', xlsx: 'data', csv: 'data', tsv: 'data', parquet: 'data',
    zip: 'archive', tar: 'archive', gz: 'archive', rar: 'archive', '7z': 'archive',
};

function getFileIcon(filename) {
    const ext = String(filename || '').split('.').pop().toLowerCase();
    const kind = FILE_ICON_KINDS[ext] || 'file';
    return `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${FILE_ICON_PATHS[kind]}</svg>`;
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
        showNotification(`That folder is very large. Only the first ${MAX_DROP_FILES} files will be uploaded.`, 'info');
    }
    return out;
}

// Close the floating files-drawer popover on outside-click. (Escape closes
// it too: setupPopupKeys.)
function setupFilesDrawerDismiss() {
    document.addEventListener('mousedown', (e) => {
        if (!state._filesUi || !state._filesUi.drawerOpen) return;
        // The whole composer is the upload area now, so "outside" means
        // outside the popover and the chip that opens it.
        const target = e.target instanceof Element ? e.target : null;
        if (target && target.closest('#filesDrawer, #toggleFilesDrawerBtn')) return;
        closeFilesDrawer();
    });
}

// ==================== Token Usage Panel ====================

function openTokenUsage() {
    const overlay = document.getElementById('tokenModalOverlay');
    if (!tokenUsageShown()) popupOpeners.set(overlay, document.activeElement);
    overlay.classList.add('active');
    const dialog = overlay.querySelector('.token-modal');
    if (dialog && !dialog.contains(document.activeElement)) dialog.focus();
    loadTokenUsage();
}

function closeTokenUsage(event) {
    const overlay = document.getElementById('tokenModalOverlay');
    if (event && event.target !== overlay) return;
    overlay.classList.remove('active');
    returnPopupFocus(overlay);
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
