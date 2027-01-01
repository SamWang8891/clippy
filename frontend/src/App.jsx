import React, {useEffect, useState} from 'react';
import {MotionConfig} from 'motion/react';
import {SessionProvider, useSession} from './context/SessionContext';
import {ToastProvider} from './context/ToastContext';
import {ConfirmProvider} from './context/ConfirmContext';
import {SessionEntry} from './components/SessionEntry';
import {ClipboardInterface} from './components/ClipboardInterface';
import {getSession} from './utils/api';
import {urlSessionId} from './utils/idFromLink';

function AppContent() {
    const {sessionData, forgetSession} = useSession();
    const [resumableId, setResumableId] = useState(null);

    // Back and forward move between connections now that the path decides what
    // is open. Everything in the app writes history with replaceState, so this
    // only ever fires for a navigation the user made.
    useEffect(() => {
        const reload = () => window.location.reload();
        window.addEventListener('popstate', reload);
        return () => window.removeEventListener('popstate', reload);
    }, []);

    // The address bar is the source of truth. A stored session opens only when
    // the path already names it; at `/` it is offered as a Resume button rather
    // than quietly taking over the route.
    const pathId = urlSessionId();
    const inSession = Boolean(sessionData && pathId === sessionData.connection_id);
    // Offered whenever the stored session is not the one on screen, not only at
    // `/`. Following a friend's link to a session that has since expired left
    // the entry page with an error and no way back to the session still held.
    const resumeId = !inSession && sessionData ? sessionData.connection_id : null;
    const resumeToken = sessionData?.user_id;

    // Several sessions are remembered and rooms end unheard of, so one is
    // offered only once the server has not said it is gone. A 403 is a room
    // that has let this member go: resuming joins it again.
    useEffect(() => {
        if (!resumeId) return undefined;
        let cancelled = false;
        getSession(resumeId, resumeToken).then(() => false, (err) => err.status === 404).then((gone) => {
            if (cancelled) return;
            if (gone) forgetSession(resumeId);
            else setResumableId(resumeId);
        });
        return () => { cancelled = true; };
    }, [resumeId, resumeToken, forgetSession]);

    // No full-screen loading state: the page draws at once and only what needs
    // the network waits for it, each in its own place (see configReady).
    return (
        <div className="app-layout">
            {resumeId && resumeId === resumableId && (
                <button
                    type="button"
                    className="app-resume"
                    onClick={() => { window.location.href = `/${resumeId}`; }}
                >
                    Resume <code>{resumeId}</code>
                </button>
            )}
            <main className="app-main">
                {inSession ? <ClipboardInterface/> : <SessionEntry/>}
            </main>
            {!inSession && (
                <footer className="app-footer">
                    <span className="app-footer-version">Clippy v{__APP_VERSION__}</span>
                    <a
                        className="app-footer-repo"
                        href="https://github.com/SamWang8891/clippy"
                        target="_blank"
                        rel="noopener noreferrer"
                    >
                        <svg
                            className="app-footer-icon"
                            viewBox="0 0 16 16"
                            aria-hidden="true"
                            focusable="false"
                        >
                            <path
                                fillRule="evenodd"
                                d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.012 8.012 0 0016 8c0-4.42-3.58-8-8-8z"
                            />
                        </svg>
                        <span>SamWang8891/clippy</span>
                    </a>
                </footer>
            )}
        </div>
    );
}

// Browsers hand out encryption, the clipboard and randomUUID only over HTTPS or
// on localhost. Without them a room could be entered and nothing in it read or
// saved, with no word as to why.
function InsecureNotice() {
    return (
        <div className="app-layout">
            <main className="app-main">
                <div className="entry">
                    <header className="entry-head">
                        <h1 className="entry-word">Clippy</h1>
                    </header>
                    <div className="entry-error" role="alert">
                        <span className="entry-error-label">HTTPS needed —</span> Clippy encrypts in the browser, which
                        only allows that on a secure page. Open this site over https://, or at http://localhost on the
                        computer it runs on.
                    </div>
                </div>
            </main>
        </div>
    );
}

// reducedMotion="user": Motion's icon and press animations stand down for
// anyone who asked their OS for less motion, as the CSS ones already do.
function App() {
    if (!window.isSecureContext) return <InsecureNotice/>;
    return (
        <MotionConfig reducedMotion="user">
            <SessionProvider>
                <ToastProvider>
                    <ConfirmProvider>
                        <AppContent/>
                    </ConfirmProvider>
                </ToastProvider>
            </SessionProvider>
        </MotionConfig>
    );
}

export default App;
