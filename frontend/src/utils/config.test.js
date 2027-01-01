// node --test src/utils/config.test.js
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {cleanUrl} from './config.js';

// Left on, the slash made every request //api/…, which the server has no route for.
test('a base URL typed with a trailing slash loses it', () => {
    assert.equal(cleanUrl('https://clippy.example.com/'), 'https://clippy.example.com');
    assert.equal(cleanUrl('  http://localhost:8080//  '), 'http://localhost:8080');
    assert.equal(cleanUrl('https://example.com/clippy/'), 'https://example.com/clippy');
});

test('one typed without comes back as it was', () => {
    assert.equal(cleanUrl('http://localhost:8080'), 'http://localhost:8080');
});

test('nothing usable is an empty string', () => {
    for (const value of ['', '   ', undefined, null, 8080]) assert.equal(cleanUrl(value), '');
});
