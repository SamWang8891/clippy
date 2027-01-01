/**
 * The sessions this browser holds a member token for, newest first.
 *
 * All of them, not just the last: with room for one, opening a second room in
 * another tab threw the first one's token away, and a refresh there came back
 * as a stranger — to a room that may be holding the host's seat for that token.
 *
 * localStorage throws when site data is blocked. Every access is guarded, since
 * a throw while the first render reads it leaves a blank page; what cannot be
 * stored is only forgotten.
 */
const KEY = 'clippy_sessions';
const LEGACY_KEY = 'clippy_session';  // up to 2.2.1: one session, by itself
// Rooms end without this browser hearing of it, so the oldest make way.
const MAX_STORED = 10;

function parse(key) {
    try {
        return JSON.parse(localStorage.getItem(key));
    } catch {
        return null;
    }
}

function read() {
    const list = parse(KEY);
    return [...(Array.isArray(list) ? list : []), parse(LEGACY_KEY)]
        .filter((session) => typeof session?.connection_id === 'string');
}

function write(sessions) {
    try {
        localStorage.setItem(KEY, JSON.stringify(sessions.slice(0, MAX_STORED)));
        localStorage.removeItem(LEGACY_KEY);
    } catch {
        /* storage disabled or full: this visit still works, a refresh rejoins */
    }
}

const others = (connectionId) => read().filter((session) => session.connection_id !== connectionId);

export function storedSession(connectionId) {
    return read().find((session) => session.connection_id === connectionId) ?? null;
}

export function latestSession() {
    return read()[0] ?? null;
}

export function saveSession(session) {
    write([session, ...others(session.connection_id)]);
}

export function dropSession(connectionId) {
    write(others(connectionId));
}
