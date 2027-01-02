// node --test src/utils/sessionEvents.test.js
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {applyOrder, blocksAfter, replay} from './sessionEvents.js';

const block = (id, revision = 0) => ({id, revision, content: `${id}${revision}`});
const snapshot = (extra = {}) => ({
    allow_edit: false, is_public: false, host_id: 'u1', order_version: 3,
    users: [{id: 'u1', name: 'Ann', is_host: true}, {id: 'u2', name: 'Bob', is_host: false}],
    blocks: [block('a'), block('b')],
    ...extra,
});
const ids = (data) => data.blocks.map((b) => b.id);

test('what happened after the session was read is not lost to it', () => {
    const {session: data} = replay(snapshot(), [
        {type: 'block_created', block: block('c')},
        {type: 'block_deleted', block_id: 'a'},
        {type: 'block_updated', block: block('b', 1)},
        {type: 'user_joined', user: {id: 'u3', name: 'Cat', is_host: false}},
        {type: 'user_renamed', user_id: 'u2', name: 'Rob'},
        {type: 'user_left', user_id: 'u1'},
        {type: 'host_transferred', new_host_id: 'u2'},
        {type: 'edit_permission_changed', allow_edit: true},
        {type: 'public_changed', is_public: true},
    ]);
    assert.deepEqual(data.blocks, [block('b', 1), block('c')]);
    assert.deepEqual(data.users, [{id: 'u2', name: 'Rob', is_host: true}, {id: 'u3', name: 'Cat', is_host: false}]);
    assert.deepEqual([data.allow_edit, data.is_public, data.host_id], [true, true, 'u2']);
});

test('what the session already held when it was read changes nothing', () => {
    const now = snapshot({blocks: [block('b', 2), block('c')], order_version: 5});
    assert.deepEqual(replay(now, [
        {type: 'block_deleted', block_id: 'a'},
        {type: 'block_updated', block: block('b', 1)},
        {type: 'block_created', block: block('c')},
        {type: 'blocks_reordered', order: ['c', 'b'], version: 4},
        {type: 'user_joined', user: now.users[1]},
    ]).session, now);
});

test('the newest order wins, whether it was read or heard', () => {
    const {session: moved, newestOrder} = replay(snapshot(), [
        {type: 'blocks_reordered', order: ['b', 'a'], version: 4},
        {type: 'block_created', block: block('c')},
        {type: 'block_restored', block: block('d'), order: ['d', 'b', 'a', 'c'], version: 5},
        {type: 'blocks_reordered', order: ['a', 'b'], version: 2},
    ]);
    assert.deepEqual(ids(moved), ['d', 'b', 'a', 'c']);
    assert.equal(moved.order_version, 5);
    assert.deepEqual(newestOrder, {version: 5, order: ['d', 'b', 'a', 'c']});
});

// The reply holds the block back in its place already. Taken out again for the
// delete, it came back at the end, and no later order was there to move it.
test('a delete and its undo that were both read already leave the block in its place', () => {
    const now = snapshot({blocks: [block('x'), block('a'), block('b')], order_version: 4});
    const deleted = {type: 'block_deleted', block_id: 'x'};
    const restored = {type: 'block_restored', block: block('x'), order: ['x', 'a', 'b'], version: 4};
    assert.deepEqual(replay(now, [deleted, restored]).session, now);

    // The same with a later move read but not heard yet.
    const later = {...now, order_version: 5};
    assert.deepEqual(replay(later, [deleted, restored]).session, later);

    // And with the undo itself still on its way: it has the order to go by.
    const {session, newestOrder} = replay(now, [deleted]);
    assert.deepEqual(ids(session), ['a', 'b']);
    assert.deepEqual(ids({blocks: applyOrder(blocksAfter(session.blocks, restored), newestOrder.order)}), ['x', 'a', 'b']);
});

test('the data that was read is left as it was', () => {
    const data = snapshot();
    replay(data, [{type: 'block_created', block: block('c')}, {type: 'user_left', user_id: 'u1'}]);
    assert.deepEqual(data, snapshot());
});
