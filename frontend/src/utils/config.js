/**
 * Runtime configuration fetcher.
 *
 * The frontend is built once and deployed anywhere, so the backend URL is
 * resolved at runtime from a sibling `config.json`. The build-time
 * `VITE_API_URL` env var is used as a fallback so `vite dev` and tests work.
 * With neither, a built app takes the origin it was served from, since the
 * bundled nginx serves both.
 */

let backendUrl = null;
let pending = null;

/** A base URL as requests need it, with no trailing slash, or '' for none. */
export function cleanUrl(value) {
    return typeof value === 'string' ? value.trim().replace(/\/+$/, '') : '';
}

/**
 * What a `config.json` settles on: the URL it names, or `origin` when it gives
 * an empty one, which is a choice too. Null when it makes none.
 */
export function configuredUrl(config, origin) {
    return typeof config?.url === 'string' ? cleanUrl(config.url) || origin : null;
}

/**
 * Resolve the backend URL once; every later call gets the same promise.
 */
export function initConfig() {
    pending ??= resolveBackendUrl();
    return pending;
}

/**
 * Settles once the backend URL is known. Anything that talks to the backend
 * awaits this rather than the page waiting for it, so the UI can draw at once
 * and only the parts that need the network hold back.
 */
export function configReady() {
    return initConfig();
}

async function resolveBackendUrl() {
    const candidates = [
        '/config.json',
        import.meta.env.VITE_API_URL ? `${import.meta.env.VITE_API_URL}/config.json` : null,
    ].filter(Boolean);

    for (const source of candidates) {
        try {
            const response = await fetch(source);
            if (!response.ok) continue;
            const url = configuredUrl(await response.json(), window.location.origin);
            if (url) {
                backendUrl = url;
                console.log('Backend URL loaded from config.json:', backendUrl);
                return backendUrl;
            }
        } catch (err) {
            console.warn(`Failed to fetch config from ${source}:`, err.message);
        }
    }

    backendUrl = cleanUrl(import.meta.env.VITE_API_URL)
        || (import.meta.env.DEV ? 'http://localhost:8123' : window.location.origin);
    console.log('Backend URL fallback:', backendUrl);
    return backendUrl;
}

export function getBackendUrl() {
    if (!backendUrl) {
        throw new Error('Config not initialized. Call initConfig() first.');
    }
    return backendUrl;
}

/**
 * Backend URL with the scheme swapped for WebSockets. Anchored to the scheme so
 * a host containing "http" later in the URL is left alone.
 */
export function getWebSocketUrl() {
    return getBackendUrl().replace(/^https/, 'wss').replace(/^http/, 'ws');
}
