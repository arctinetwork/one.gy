// A self-hosted website can differ from this computer's sync server. In
// that case the site keeps its own login, independent of the device grant.
'use strict';

const { appLocked } = require('./sync-status');
const { normalizeServerUrl } = require('./settings-store');

function siteModeFor({ account, engineState }, origin) {
  if (appLocked(account)) return 'locked';
  if (account && account.signed_in && normalizeServerUrl(account.server) !== origin) return 'other';
  if (account && account.signed_in && !account.app_locked) return 'device';
  if (account || engineState === 'missing') return 'plain';
  return null;
}

module.exports = { siteModeFor };
