import {useEffect, useRef, useState} from 'react';
import {configReady, getWebSocketUrl} from '../utils/config';

const RECONNECT_BASE_MS = 1000;
const RECONNECT_MAX_MS = 30000;
// Closes that happen before the socket ever opens look the same whether the
// server turned us away (e.g. 403 from a stale session), a proxy refused the
// upgrade or the network is down. After this many in a row, ask over HTTP.
const UNOPENED_CLOSE_LIMIT = 5;
// What the server closes with when the session or this member is gone.
const POLICY_VIOLATION = 1008;

/**
 * The session's live feed, kept open for as long as the page is.
 *
 * `onSync` is called whenever the page's copy of the session may be behind:
 * each time the socket opens, since whatever was published before that is gone
 * for good, and when the socket cannot be had. It re-reads the session over
 * HTTP, which is also what finds out that the session is no longer ours — the
 * socket alone cannot tell, so it never gives up by itself.
 */
export function useWebSocket(sessionId, userId, onMessage, onSync) {
    const [isConnected, setIsConnected] = useState(false);
    // Nothing is known until the first attempt opens or fails; until then the
    // page should not claim to be offline.
    const [hasSettled, setHasSettled] = useState(false);
    const wsRef = useRef(null);
    const reconnectTimeoutRef = useRef(null);
    const pingIntervalRef = useRef(null);
    // Latest handlers in refs so changing them does not tear down the socket.
    const onMessageRef = useRef(onMessage);
    const onSyncRef = useRef(onSync);

    useEffect(() => {
        onMessageRef.current = onMessage;
    }, [onMessage]);

    useEffect(() => {
        onSyncRef.current = onSync;
    }, [onSync]);

    useEffect(() => {
        if (!sessionId || !userId) return;

        let cancelled = false;
        let attempt = 0;
        let unopenedCloses = 0;
        let openedThisAttempt = false;

        const scheduleReconnect = () => {
            if (cancelled) return;
            // Exponential backoff with full jitter, capped at RECONNECT_MAX_MS.
            const cap = Math.min(RECONNECT_MAX_MS, RECONNECT_BASE_MS * 2 ** attempt);
            attempt += 1;
            const delay = Math.floor(Math.random() * cap);
            reconnectTimeoutRef.current = setTimeout(connect, delay);
        };

        const connect = () => {
            reconnectTimeoutRef.current = null;
            if (cancelled) return;

            openedThisAttempt = false;

            const fullWsUrl = `${getWebSocketUrl()}/ws/${sessionId}`;

            // The member token goes in the subprotocol, not the path: browsers
            // can't set headers on a WS handshake, and a token in the URL lands
            // in every proxy access log. The server echoes it back on accept.
            wsRef.current = new WebSocket(fullWsUrl, [userId]);

            wsRef.current.onopen = () => {
                attempt = 0;
                openedThisAttempt = true;
                unopenedCloses = 0;
                setIsConnected(true);
                setHasSettled(true);
                onSyncRef.current?.();

                pingIntervalRef.current = setInterval(() => {
                    if (wsRef.current?.readyState === WebSocket.OPEN) {
                        wsRef.current.send(JSON.stringify({type: 'ping'}));
                    }
                }, 30000);
            };

            wsRef.current.onmessage = (event) => {
                let message;
                try {
                    message = JSON.parse(event.data);
                } catch (err) {
                    console.warn('Invalid WebSocket payload:', err);
                    return;
                }
                if (message.type !== 'pong') {
                    onMessageRef.current?.(message);
                }
            };

            wsRef.current.onclose = (event) => {
                setIsConnected(false);
                setHasSettled(true);
                if (pingIntervalRef.current) {
                    clearInterval(pingIntervalRef.current);
                    pingIntervalRef.current = null;
                }
                if (!openedThisAttempt) unopenedCloses += 1;
                if (event.code === POLICY_VIOLATION || unopenedCloses >= UNOPENED_CLOSE_LIMIT) {
                    unopenedCloses = 0;
                    onSyncRef.current?.();
                }
                scheduleReconnect();
            };

            wsRef.current.onerror = () => {
                setIsConnected(false);
            };
        };

        // The network is back: no sense in waiting out the rest of a backoff.
        const handleOnline = () => {
            if (!reconnectTimeoutRef.current) return;
            clearTimeout(reconnectTimeoutRef.current);
            attempt = 0;
            connect();
        };
        window.addEventListener('online', handleOnline);

        // The page draws before config.json answers; only the socket waits.
        configReady().then(connect);

        return () => {
            cancelled = true;
            window.removeEventListener('online', handleOnline);
            if (pingIntervalRef.current) {
                clearInterval(pingIntervalRef.current);
                pingIntervalRef.current = null;
            }
            if (reconnectTimeoutRef.current) {
                clearTimeout(reconnectTimeoutRef.current);
                reconnectTimeoutRef.current = null;
            }
            if (wsRef.current) {
                wsRef.current.onclose = null;
                wsRef.current.close();
                wsRef.current = null;
            }
        };
    }, [sessionId, userId]);

    return {isConnected, hasSettled};
}
