import React, {createContext, useCallback, useContext, useState} from 'react';
import {viewTransition} from '../utils/motion';
import {urlSessionId} from '../utils/idFromLink';
import {dropSession, latestSession, saveSession, storedSession} from '../utils/sessionStore';

const SessionContext = createContext(null);

export function SessionProvider({children}) {
    // The session the path names, or else the latest one, to offer as Resume.
    const [sessionData, setSessionData] = useState(() => storedSession(urlSessionId()) ?? latestSession());

    const clearSession = () => {
        if (sessionData) dropSession(sessionData.connection_id);
        setSessionData(null);
    };

    // For a stored session that turns out to be over: on to the one before it.
    const forgetSession = useCallback((connectionId) => {
        dropSession(connectionId);
        setSessionData(latestSession());
    }, []);

    // Landing in a session replaces the whole page, so it crossfades rather than
    // cutting. Every way in — create, join, a shared link — sets the session
    // here, which is why one wrapper covers all of them.
    //
    // Identity has to stay stable: SessionEntry lists this in an effect's deps,
    // and a fresh function each render would re-run the auto-join from the URL.
    const enterSession = useCallback((data) => {
        saveSession(data);
        viewTransition(() => setSessionData(data));
    }, []);

    return (
        <SessionContext.Provider value={{sessionData, setSessionData: enterSession, clearSession, forgetSession}}>
            {children}
        </SessionContext.Provider>
    );
}

export function useSession() {
    const context = useContext(SessionContext);
    if (!context) {
        throw new Error('useSession must be used within SessionProvider');
    }
    return context;
}
