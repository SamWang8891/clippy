import {useCallback, useEffect, useState} from 'react';

const STORAGE_KEY = 'theme';

function readStored() {
    try {
        const value = localStorage.getItem(STORAGE_KEY);
        if (value === 'light' || value === 'dark') return value;
    } catch {
        /* localStorage unavailable */
    }
    return 'system';
}

function systemPrefersDark() {
    if (typeof window === 'undefined' || !window.matchMedia) return false;
    return window.matchMedia('(prefers-color-scheme: dark)').matches;
}

export function useTheme() {
    const [theme, setThemeState] = useState(readStored);
    const [systemDark, setSystemDark] = useState(systemPrefersDark);
    const resolved = theme === 'system' ? (systemDark ? 'dark' : 'light') : theme;

    useEffect(() => {
        document.documentElement.dataset.theme = resolved;
    }, [resolved]);

    useEffect(() => {
        const media = window.matchMedia('(prefers-color-scheme: dark)');
        const handler = () => setSystemDark(media.matches);
        media.addEventListener('change', handler);
        return () => media.removeEventListener('change', handler);
    }, []);

    const setTheme = useCallback((next) => {
        setThemeState(next);
        try {
            if (next === 'system') {
                localStorage.removeItem(STORAGE_KEY);
            } else {
                localStorage.setItem(STORAGE_KEY, next);
            }
        } catch {
            /* localStorage unavailable */
        }
    }, []);

    return {theme, resolved, setTheme};
}
