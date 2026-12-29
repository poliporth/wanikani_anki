// ==UserScript==
// @name         WaniKani Levels — Toggle Meanings & Readings
// @namespace    local.wanikani
// @version      3.1
// @description  Toggle meanings and readings on all level pages; the hover popup shows both
// @match        https://www.wanikani.com/*
// @grant        none
// @run-at       document-idle
// ==/UserScript==

(function () {
    'use strict';

    const KEY = 'wk-toggle-meanings-readings';

    const LEVEL_PAGE = /^\/level\/\d+/;

    const SELECTOR =
        'a[href*="/radicals/"],' +
        'a[href*="/kanji/"],' +
        'a[href*="/vocabulary/"]';

    const JAPANESE =
        /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}]/u;

    const LATIN = /\p{Script=Latin}/u;

    let hidden = localStorage.getItem(KEY) !== 'false';

    // CSS
    const style = document.createElement('style');

    style.textContent = `
        body.wkhm-hidden .wkhm-answer {
            display: none !important;
        }

        #wkhm-toggle {
            position: fixed;
            right: 24px;
            bottom: 24px;
            z-index: 2147483647;

            padding: 11px 18px;
            border: 1px solid #888;
            border-radius: 7px;

            background: #333;
            color: white;

            font: 14px sans-serif;
            cursor: pointer;
        }

        #wkhm-toggle:hover {
            background: #555;
        }
    `;

    // WaniKani's own hover popup (the title attribute) holds only the reading
    // (for radicals, only the name). Add the hidden meaning to it, so the
    // answer can be checked on hover without toggling the button.
    function extendPopup(link, answers) {

        const original = (link.getAttribute('title') || '').trim();

        const extra = answers.filter(text => !original.includes(text));

        if (!extra.length) return;

        link.title = original
            ? `${original} — ${extra.join(' ')}`
            : extra.join(' ');
    }

    // Process a single card
    function processLink(link) {

        if (link.dataset.wkhmProcessed) return;

        link.dataset.wkhmProcessed = '1';

        const walker = document.createTreeWalker(
            link,
            NodeFilter.SHOW_TEXT,
            {
                acceptNode(node) {
                    if (!node.nodeValue.trim()) {
                        return NodeFilter.FILTER_REJECT;
                    }

                    if (node.parentElement.closest(
                        'script, style, button, svg, .wkhm-answer'
                    )) {
                        return NodeFilter.FILTER_REJECT;
                    }

                    return NodeFilter.FILTER_ACCEPT;
                }
            }
        );

        const nodes = [];

        while (walker.nextNode()) {
            nodes.push(walker.currentNode);
        }

        let mainCharacterFound = false;

        const answers = [];

        for (const node of nodes) {

            const parts = node.nodeValue.match(/\s+|[^\s]+/gu);

            if (!parts) continue;

            const fragment = document.createDocumentFragment();

            for (const part of parts) {

                let conceal = false;

                if (!/^\s+$/u.test(part)) {

                    if (!mainCharacterFound && JAPANESE.test(part)) {
                        // the character or word itself: keep it
                        mainCharacterFound = true;

                    } else {
                        // everything after it is readings and meanings;
                        // image radicals have no character, so hide Latin text
                        conceal = mainCharacterFound || LATIN.test(part);
                    }
                }

                if (conceal) {
                    answers.push(part);

                    const span = document.createElement('span');

                    span.className = 'wkhm-answer';
                    span.textContent = part;

                    fragment.appendChild(span);

                } else {
                    fragment.appendChild(
                        document.createTextNode(part)
                    );
                }
            }

            node.parentNode.replaceChild(fragment, node);
        }

        extendPopup(link, answers);
    }

    // Runs every time a page is opened
    function init() {

        // When going back, Turbo may restore the old button,
        // which no longer works
        document.getElementById('wkhm-toggle')?.remove();

        if (!LEVEL_PAGE.test(location.pathname)) return;

        if (!style.isConnected) document.head.appendChild(style);

        document.querySelectorAll(SELECTOR).forEach(processLink);

        // Button
        const button = document.createElement('button');

        button.id = 'wkhm-toggle';

        function updateVisibility() {
            document.body.classList.toggle('wkhm-hidden', hidden);

            button.textContent = hidden
                ? 'Show meanings / readings'
                : 'Hide meanings / readings';
        }

        button.addEventListener('click', () => {
            hidden = !hidden;

            localStorage.setItem(KEY, String(hidden));

            updateVisibility();
        });

        document.body.appendChild(button);

        // Apply the saved state
        updateVisibility();
    }

    // In-site navigation without a page reload
    document.addEventListener('turbo:load', init);

    init();

})();
