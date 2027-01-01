// node --test src/utils/sessionStore.test.js
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {dropSession, latestSession, saveSession, storedSession} from './sessionStore.js';

const fakeStorage = (initial = {}) => {
    const items = new Map(Object.entries(initial));
    return {
        getItem: (key) => items.get(key) ?? null,
        setItem: (key, value) => items.set(key, String(value)),
        removeItem: (key) => items.delete(key),
    };
};
const room = (id, token = `token-${id}`) => ({connection_id: id, user_id: token, public_id: `p-${id}`});

test('a session opened in another tab does not take the first one\'s place', () => {
    globalThis.localStorage = fakeStorage();
    saveSession(room('aaaaaa'));
    saveSession(room('bbbbbb'));
    assert.deepEqual(storedSession('aaaaaa'), room('aaaaaa'));
    assert.deepEqual(storedSession('bbbbbb'), room('bbbbbb'));
    assert.deepEqual(latestSession(), room('bbbbbb'));
});

test('leaving one session forgets only that one', () => {
    globalThis.localStorage = fakeStorage();
    saveSession(room('aaaaaa'));
    saveSession(room('bbbbbb'));
    dropSession('bbbbbb');
    assert.equal(storedSession('bbbbbb'), null);
    assert.deepEqual(latestSession(), room('aaaaaa'));
});

test('joining a session again replaces its old token', () => {
    globalThis.localStorage = fakeStorage();
    saveSession(room('aaaaaa', 'old'));
    saveSession(room('bbbbbb'));
    saveSession(room('aaaaaa', 'new'));
    assert.equal(storedSession('aaaaaa').user_id, 'new');
    assert.equal(latestSession().connection_id, 'aaaaaa');
    dropSession('aaaaaa');
    assert.equal(storedSession('aaaaaa'), null);
});

test('only the newest few are kept', () => {
    globalThis.localStorage = fakeStorage();
    for (let i = 0; i < 30; i += 1) saveSession(room(`room${i}`));
    assert.equal(storedSession('room0'), null);
    assert.deepEqual(storedSession('room29'), room('room29'));
    assert.deepEqual(storedSession('room25'), room('room25'));
});

test('a session stored by an earlier version is still there', () => {
    globalThis.localStorage = fakeStorage({clippy_session: JSON.stringify(room('legacy'))});
    assert.deepEqual(storedSession('legacy'), room('legacy'));
    saveSession(room('aaaaaa'));
    assert.deepEqual(storedSession('legacy'), room('legacy'));
    dropSession('legacy');
    assert.equal(storedSession('legacy'), null);
});

test('storage that throws or holds nonsense reads as empty', () => {
    const refuse = () => { throw new Error('SecurityError'); };
    globalThis.localStorage = {getItem: refuse, setItem: refuse, removeItem: refuse};
    assert.equal(latestSession(), null);
    assert.doesNotThrow(() => saveSession(room('aaaaaa')));
    assert.doesNotThrow(() => dropSession('aaaaaa'));
    for (const junk of ['{', 'null', '"text"', '[1, null, {}]']) {
        globalThis.localStorage = fakeStorage({clippy_sessions: junk, clippy_session: junk});
        assert.equal(latestSession(), null, junk);
    }
});
