'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const clientSource = fs.readFileSync(path.join(__dirname, '../public/js/client.js'), 'utf8').replace(/\r\n/g, '\n');
const gridCss = fs.readFileSync(path.join(__dirname, '../public/css/videoGrid.css'), 'utf8');

function clientFunction(name) {
    const match = clientSource.match(new RegExp('^function ' + name + '\\([^)]*\\) \\{[\\s\\S]*?^\\}', 'm'));
    assert.ok(match, name + ' is wired into the client');
    return match[0];
}

describe('remote camera fit', () => {
    it('can show the whole remote frame and fill the tile again from either control', () => {
        const { window } = new JSDOM(
            '<style>video { object-fit: cover; }</style><button></button><video></video>' +
                '<video style="object-fit: contain"></video>',
            { runScripts: 'outside-only' }
        );
        try {
            const button = window.document.querySelector('button');
            const [camera, screen] = window.document.querySelectorAll('video');
            const style = window.document.createElement('style');
            style.textContent = gridCss.match(/video\[data-video-fit=.*?\{[^}]+\}/gs).join('\n');
            window.document.head.appendChild(style);
            window.setTippy = (element, label) => element.setAttribute('aria-label', label);
            window.eval(
                ['createDropdownItem', 'createResponsiveDropdownItem', 'setupRemoteVideoFit']
                    .map(clientFunction)
                    .join('\n')
            );
            const item = window.setupRemoteVideoFit(camera, button);
            const menuButton = item.querySelector('button');

            item.querySelector('span').click();
            assert.equal(camera.dataset.videoFit, 'contain');
            assert.equal(window.getComputedStyle(camera).objectFit, 'contain');
            assert.equal(button.getAttribute('aria-label'), 'Fill video tile');
            assert.equal(menuButton.getAttribute('aria-label'), 'Fill video tile');
            assert.equal(window.getComputedStyle(screen).objectFit, 'contain');

            camera.classList.add('videoCircle');
            assert.equal(window.getComputedStyle(camera).objectFit, 'cover');
            camera.classList.remove('videoCircle');
            assert.equal(window.getComputedStyle(camera).objectFit, 'contain');

            button.click();
            assert.equal(window.getComputedStyle(camera).objectFit, 'cover');
            assert.equal(menuButton.getAttribute('aria-label'), 'Fit whole video');
        } finally {
            window.close();
        }
    });
});

describe('remote camera rotation', () => {
    it('cycles in quarter turns from both controls and changes only the selected camera', () => {
        const { window } = new JSDOM('<button></button><div id="picture"></div><div id="other"></div>', {
            runScripts: 'outside-only',
        });
        try {
            const { document } = window;
            const button = document.querySelector('button');
            const picture = document.getElementById('picture');
            const other = document.getElementById('other');
            window.setTippy = (element, label) => element.setAttribute('aria-label', label);
            window.eval(
                ['createDropdownItem', 'createResponsiveDropdownItem', 'setupRemoteVideoRotation']
                    .map(clientFunction)
                    .join('\n')
            );
            const menu = window.setupRemoteVideoRotation(picture, button);

            button.click();
            assert.equal(picture.dataset.videoRotation, '90');
            menu.querySelector('span').click();
            assert.equal(picture.dataset.videoRotation, '180');
            button.click();
            assert.equal(picture.dataset.videoRotation, '270');
            menu.querySelector('button').click();
            assert.equal(picture.dataset.videoRotation, undefined);
            assert.equal(other.dataset.videoRotation, undefined);
        } finally {
            window.close();
        }
    });
});
