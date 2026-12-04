'use strict';

// ####################################################################
// NEW CALL
// ####################################################################

const adjectives = [
    'small',
    'big',
    'large',
    'smelly',
    'new',
    'happy',
    'shiny',
    'old',
    'clean',
    'nice',
    'bad',
    'cool',
    'hot',
    'cold',
    'warm',
    'hungry',
    'slow',
    'fast',
    'red',
    'white',
    'black',
    'blue',
    'green',
    'basic',
    'strong',
    'cute',
    'poor',
    'nice',
    'huge',
    'rare',
    'lucky',
    'weak',
    'tall',
    'short',
    'tiny',
    'great',
    'long',
    'single',
    'rich',
    'young',
    'dirty',
    'fresh',
    'brown',
    'dark',
    'crazy',
    'sad',
    'loud',
    'brave',
    'calm',
    'silly',
    'smart',
];

const nouns = [
    'dog',
    'bat',
    'wrench',
    'apple',
    'pear',
    'ghost',
    'cat',
    'wolf',
    'squid',
    'goat',
    'snail',
    'hat',
    'sock',
    'plum',
    'bear',
    'snake',
    'turtle',
    'horse',
    'spoon',
    'fork',
    'spider',
    'tree',
    'chair',
    'table',
    'couch',
    'towel',
    'panda',
    'bread',
    'grape',
    'cake',
    'brick',
    'rat',
    'mouse',
    'bird',
    'oven',
    'phone',
    'photo',
    'frog',
    'bear',
    'camel',
    'sheep',
    'shark',
    'tiger',
    'zebra',
    'duck',
    'eagle',
    'fish',
    'kitten',
    'lobster',
    'monkey',
    'owl',
    'puppy',
    'pig',
    'rabbit',
    'fox',
    'whale',
    'beaver',
    'gorilla',
    'lizard',
    'parrot',
    'sloth',
    'swan',
];

let adjective = adjectives[Math.floor(Math.random() * adjectives.length)];
let noun = nouns[Math.floor(Math.random() * nouns.length)];
let num = getRandomNumber(5);
noun = noun.charAt(0).toUpperCase() + noun.substring(1);
adjective = adjective.charAt(0).toUpperCase() + adjective.substring(1);

/**
 * Get random number
 * @param {integer} length of string
 * @returns {string} random number
 */
function getRandomNumber(length) {
    let result = '';
    const characters = '0123456789';
    const charactersLength = characters.length;
    for (let i = 0; i < length; i++) {
        result += characters.charAt(Math.floor(Math.random() * charactersLength));
    }
    return result;
}

// Shuffle Text Effect

let txt = num + adjective + noun;

/**
 * Shuffle text effect for input fields
 * @param {HTMLInputElement} input
 * @param {string} finalValue
 * @param {number} duration
 */
function shuffleText(input, finalValue, duration = 600) {
    const chars = 'abcdefghijklmnopqrstuvwxyz0123456789';
    const steps = 10;
    const interval = duration / steps;
    let step = 0;

    input.classList.add('shuffle-active');

    const timer = setInterval(() => {
        step++;
        const progress = step / steps;
        let display = '';
        for (let i = 0; i < finalValue.length; i++) {
            if (i < finalValue.length * progress) {
                display += finalValue[i];
            } else {
                display += chars[Math.floor(Math.random() * chars.length)];
            }
        }
        input.value = display;

        if (step >= steps) {
            clearInterval(timer);
            input.value = finalValue;
            setTimeout(() => input.classList.remove('shuffle-active'), 300);
        }
    }, interval);
}

const roomName = document.getElementById('roomName');
const coachingJoinForm = document.getElementById('coachingJoinForm');
const roomError = document.getElementById('roomError');
if (coachingJoinForm) {
    const joinButton = document.getElementById('joinBtn');
    const createButton = document.getElementById('coachingCreateRoom');
    const createStatus = document.getElementById('coachingCreateStatus');
    const createdRoom = document.getElementById('coachingCreatedRoom');
    const invite = document.getElementById('coachingInvite');
    const enter = document.getElementById('coachingEnterRoom');
    const clientNotFound = document.getElementById('coachingClientNotFound');
    async function requestCoachingRoom(body) {
        const response = await fetch('/coaching/room', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.code || 'Room unavailable');
        return result;
    }
    const email = new URLSearchParams(location.hash.slice(1)).get('email');
    if (email) {
        roomName.value = email;
        history.replaceState(null, '', location.pathname + location.search);
    }
    coachingJoinForm.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (joinButton.disabled) return;
        try {
            joinButton.disabled = true;
            roomError.textContent = '';
            const { url } = await requestCoachingRoom({ action: 'email', email: roomName.value.trim() });
            location.assign(url);
        } catch (error) {
            joinButton.disabled = false;
            if (error.message === 'CLIENT_NOT_FOUND') {
                clientNotFound.returnValue = '';
                clientNotFound.showModal();
            } else {
                roomError.textContent = error.message === 'CLIENT_LOOKUP_UNAVAILABLE'
                    ? 'Could not check the client email right now. Try again or create a temporary room.'
                    : 'Could not open the call. Check the email and try again.';
            }
        }
    });
    clientNotFound.addEventListener('close', () => {
        if (clientNotFound.returnValue === 'create') createButton.click();
        else roomName.focus();
    });
    createButton?.addEventListener('click', async () => {
        createButton.disabled = true;
        createStatus.hidden = false;
        createStatus.textContent = 'Creating room…';
        try {
            const { url, handle } = await requestCoachingRoom({ action: 'create' });
            invite.value = new URL(url, location.origin).href;
            enter.href = url;
            createStatus.textContent = 'Room ' + handle + ' is ready.';
            createdRoom.hidden = false;
            invite.focus();
        } catch {
            createStatus.textContent = 'Could not create a room. Try again.';
        } finally {
            createButton.disabled = false;
        }
    });
    document.getElementById('coachingCopyInvite')?.addEventListener('click', async () => {
        try {
            await navigator.clipboard.writeText(invite.value);
            createStatus.textContent = 'Room link copied.';
        } catch {
            invite.focus();
            invite.select();
            createStatus.textContent = 'Copy the selected link to share it.';
        }
    });
    roomName.addEventListener('input', () => {
        roomError.textContent = '';
        roomName.removeAttribute('aria-invalid');
    });
} else if (roomName) {
    roomName.value = '';
    shuffleText(roomName, txt);

    roomName.onkeyup = (e) => {
        if (e.keyCode === 13) {
            e.preventDefault();
            joinRoom();
        }
    };
}

// ####################################################################
// LANDING | NEW CALL
// ####################################################################

const genRoomButton = document.getElementById('genRoomButton');
const joinRoomButton = document.getElementById('joinRoomButton');
const customizeRoomButton = document.getElementById('customizeRoomButton');
const adultCnt = document.getElementById('adultCnt');

if (genRoomButton) {
    genRoomButton.onclick = (e) => {
        genRoomButton.classList.remove('spin');
        void genRoomButton.offsetWidth;
        genRoomButton.classList.add('spin');
        genRoom();
    };
    genRoomButton.addEventListener('animationend', () => {
        genRoomButton.classList.remove('spin');
    });
}

if (joinRoomButton) {
    joinRoomButton.onclick = (e) => {
        joinRoom();
    };
}

if (customizeRoomButton) {
    customizeRoomButton.onclick = (e) => {
        window.location.href = '/customizeRoom';
    };
}

if (adultCnt) {
    adultCnt.onclick = (e) => {
        adultContent();
    };
}

function genRoom() {
    const input = document.getElementById('roomName');
    shuffleText(input, getUUID4());
}

function getUUID4() {
    return ([1e7] + -1e3 + -4e3 + -8e3 + -1e11).replace(/[018]/g, (c) =>
        (c ^ (crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (c / 4)))).toString(16)
    );
}

function joinRoom() {
    const input = document.getElementById('roomName');
    const room = filterXSS(input.value).trim().replace(/\s+/g, '-');
    let error = '';
    if (!room) error = 'Enter the room name your coach shared with you.';
    else if (!isValidRoomName(room)) error = 'Check the room name and try again.';

    if (error) {
        if (roomError) {
            roomError.textContent = error;
            input.setAttribute('aria-invalid', 'true');
            input.focus();
        } else {
            popup('warning', error);
        }
        return;
    }

    window.location.href = getJoinRoomPath(room);
}

function getJoinRoomPath(roomId) {
    // Encode so chars like % # ? / don't produce a malformed URL (nginx 400), client.js decodes it back
    return '/join/' + encodeURIComponent(roomId);
}

function isValidRoomName(input) {
    if (typeof input !== 'string') {
        return false;
    }
    const pathTraversalPattern = /(\.\.(\/|\\))+/;
    return !pathTraversalPattern.test(input);
}

function adultContent() {
    if (
        confirm(
            '18+ WARNING! ADULTS ONLY!\n\nExplicit material for viewing by adults 18 years of age or older. You must be at least 18 years old to access to this site!\n\nProceeding you are agree and confirm to have 18+ year.'
        )
    ) {
        window.open('https://luvlounge.ca', '_blank');
    }
}

// #########################################################
// PERMISSIONS
// #########################################################

const qs = new URLSearchParams(window.location.search);
const room_id = filterXSS(qs.get('room_id'));
const message = filterXSS(qs.get('message'));
const showMessage = document.getElementById('message');
console.log('Allow Camera or Audio', {
    room_id: room_id,
    message: message,
});
if (showMessage) showMessage.innerHTML = message;
