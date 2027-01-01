/**
 * The connection ID in a link pasted whole, or null when the text is not an
 * http(s) link. A share link ends in the ID, so it is the last part of the
 * path — the query string, a fragment or a trailing slash do not get in the
 * way, as they would counting characters from the end of the text.
 *
 * @param {string} text
 * @returns {string | null}
 */
export function idFromLink(text) {
    const trimmed = text.trim();
    if (!/^https?:\/\//i.test(trimmed)) return null;
    try {
        return new URL(trimmed).pathname.split('/').filter(Boolean).pop() ?? '';
    } catch {
        return null;
    }
}

/**
 * The ID in the page's own address, if the path looks like one. `/r/<id>/<code>`
 * raw links and anything else with a slash are excluded by the character class.
 *
 * @returns {string | null}
 */
export function urlSessionId() {
    const id = window.location.pathname.replace(/^\//, '').trim().toLowerCase();
    return /^[a-z0-9]+$/.test(id) ? id : null;
}
