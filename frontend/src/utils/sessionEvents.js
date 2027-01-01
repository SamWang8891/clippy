/**
 * What the events of a session's live feed do to the page's copy of it.
 *
 * Each step gives the same answer however often it is taken, and an event the
 * copy is already past changes nothing. That is what lets `replay` lay events
 * over a session read while they arrived, without knowing which of them it
 * already holds. Anything unchanged is returned as it was given.
 */

/**
 * The blocks in `order`. Any it does not mention go last in their current
 * order, so a block that arrived while a drag was under way is never dropped.
 */
export function applyOrder(blocks, order) {
    const rank = new Map(order.map((id, i) => [id, i]));
    const ranked = blocks.filter((b) => rank.has(b.id)).sort((a, b) => rank.get(a.id) - rank.get(b.id));
    return [...ranked, ...blocks.filter((b) => !rank.has(b.id))];
}

const withOne = (list, item) => (list.some((x) => x.id === item.id) ? list : [...list, item]);

// Servers before 2.2.2 send no revision.
const isCurrent = (heard, shown) => (heard.revision ?? 0) >= (shown.revision ?? 0);

export function usersAfter(users, event) {
    switch (event.type) {
        case 'user_joined':
            return withOne(users, event.user);
        case 'user_left':
            return users.filter((u) => u.id !== event.user_id);
        case 'user_renamed':
            return users.map((u) => (u.id === event.user_id ? {...u, name: event.name} : u));
        case 'host_transferred':
            return users.map((u) => ({...u, is_host: u.id === event.new_host_id}));
        default:
            return users;
    }
}

/** All but the order, which has a version of its own to go by. */
export function blocksAfter(blocks, event) {
    switch (event.type) {
        case 'block_created':
        case 'block_restored':
            return withOne(blocks, event.block);
        case 'block_deleted':
            return blocks.filter((b) => b.id !== event.block_id);
        case 'block_updated':
            return blocks.map((b) => (b.id === event.block.id && isCurrent(event.block, b) ? event.block : b));
        default:
            return blocks;
    }
}

export function sessionAfter(session, event) {
    switch (event.type) {
        case 'host_transferred':
            return {...session, host_id: event.new_host_id};
        case 'join_permission_changed':
            return {...session, allow_join: event.allow_join};
        case 'curl_permission_changed':
            return {...session, allow_curl_upload: event.allow_curl_upload};
        case 'public_changed':
            return {...session, is_public: event.is_public};
        case 'edit_permission_changed':
            return {...session, allow_edit: event.allow_edit};
        default:
            return session;
    }
}

/** A session as the server sent it, brought up to date with `events`, which
 * arrived while it was being read. */
export function replay(data, events) {
    let session = data;
    let {users, blocks, order_version: version} = data;
    for (const event of events) {
        session = sessionAfter(session, event);
        users = usersAfter(users, event);
        blocks = blocksAfter(blocks, event);
        if (event.order && event.version > version) {
            version = event.version;
            blocks = applyOrder(blocks, event.order);
        }
    }
    return {...session, users, blocks, order_version: version};
}
