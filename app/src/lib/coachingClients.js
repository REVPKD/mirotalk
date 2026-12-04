'use strict';

const axios = require('axios');
const { clientEmail } = require('./coachingCalls');

async function hasCoachingClient(email, env = process.env, http = axios) {
    const base = (env.COACHING_BASEROW_CLIENT_URL?.trim() || env.COACHING_BASEROW_URL?.trim())?.replace(/\/+$/, '');
    const table = env.COACHING_BASEROW_CLIENT_TABLE?.trim();
    const field = env.COACHING_BASEROW_CLIENT_EMAIL_FIELD_ID?.trim();
    const token = env.COACHING_BASEROW_CLIENT_TOKEN?.trim();
    if (!base || !token || !/^[1-9][0-9]*$/.test(table) || !/^[1-9][0-9]*$/.test(field)) {
        throw new Error('Baserow client lookup is not configured');
    }

    const key = 'field_' + field;
    const { data } = await http.get(base + '/api/database/rows/table/' + table + '/', {
        headers: { Authorization: 'Token ' + token },
        params: { size: 1, include: key, ['filter__' + key + '__equal']: email },
        timeout: 5000,
        maxRedirects: 0,
    });
    if (!Array.isArray(data?.results)) throw new Error('Invalid Baserow client lookup response');
    if (data.results.length === 0 && data.count === 0) return false;
    if (clientEmail(data.results[0]?.[key]) === email) return true;
    throw new Error('Unexpected Baserow client lookup result');
}

module.exports = { hasCoachingClient };
