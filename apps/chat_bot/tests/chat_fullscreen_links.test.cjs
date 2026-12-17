// Run with node --test apps/chat_bot/tests/chat_fullscreen_links.test.cjs
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const widget = readFileSync(join(__dirname, '../../../static/js/chat-fullscreen.js'), 'utf8');

// Open a saved conversation with the real card renderer. A user can change
// the interface language while the previous recommendations are still saved.
function restoredLinks(lang, urls) {
    const history = [{ role: 'assistant', text: 'Example', strains: urls.map(url => ({ url })) }];
    const storage = {
        'ai-budtender-chat-ts': String(Date.now()),
        'ai-budtender-chat-history': JSON.stringify(history),
    };
    let cards;
    const element = () => ({
        querySelector() { return null; },
        appendChild(el) { if (el.className === 'chat-strain-cards') cards = el.innerHTML; },
        set textContent(value) { this.innerHTML = value; },
    });
    const panel = { classList: { add() {} }, setAttribute() {} };
    const nodes = { 'chat-fullscreen': panel, 'chat-fullscreen-messages': element() };
    const document = {
        documentElement: { lang }, body: { style: {} },
        getElementById: id => nodes[id], createElement: element,
        addEventListener() {}, dispatchEvent() {},
    };
    const window = { location: { origin: 'https://cannamente.com' } };
    vm.runInNewContext(widget, { window, document, URL, Event, localStorage: { getItem: k => storage[k] } });
    window.openFullscreenChat();
    return Array.from(cards.matchAll(/href="([^"]+)"/g), match => match[1]);
}

test('English cards have one locale prefix for absolute, relative and localized paths', () => {
    assert.deepEqual(restoredLinks('en-US', [
        'https://cannamente.com/strain/uplift/', '/strain/blue-dream/', '/en/strain/mac-1/',
    ]), ['/en/strain/uplift/', '/en/strain/blue-dream/', '/en/strain/mac-1/']);
});

test('Spanish cards use the default route after switching languages', () => {
    assert.deepEqual(restoredLinks('es', [
        'https://cannamente.com/en/strain/uplift/', '/strain/blue-dream/',
    ]), ['/strain/uplift/', '/strain/blue-dream/']);
});

test('Missing and unrelated destinations do not become navigable links', () => {
    assert.deepEqual(restoredLinks('en', [null, '/store/', 'mailto:hello@example.com']), ['#', '#', '#']);
});
