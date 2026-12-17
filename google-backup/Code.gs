/**
 * Babble Steam Frame watcher: BACKUP on Google's servers (Google Apps Script).
 *
 * Completely separate from the GitHub checker: different servers, different
 * internet address, own schedule. Every 5 +/- 2 minutes it checks the Babble Mouth
 * Tracker Pro page and the shop. When the Pro looks orderable it sends the same
 * loud alarm (ntfy -> phone, iPad page, PC) and an email from your Gmail.
 *
 * Only alarms (and a warning if it can't read the shop for ~1 hour). Small page
 * changes are left to the GitHub checker, so you don't get everything twice.
 *
 * Functions you can run from the editor:
 *   setup()     start the timer (run once)
 *   sendTest()  send a test alarm to phone/iPad/PC + test email
 *   check()     run one check now
 *   stop()      stop the timer
 *
 * Optional: Project Settings -> Script Properties -> NTFY_TOKEN = your ntfy.sh
 * access token (avoids the shared daily quota of Google's servers).
 */

var NTFY_TOPIC = 'PUT_TOPIC_HERE';
var NTFY_SERVER = 'https://ntfy.sh';
var PRO_URL = 'https://babble.diy/store/babble-tracker-pro/';
var SHOP_URL = 'https://babble.diy/store/';
var BUY_WORDS = /\b(order now|add to cart|buy now|pre-?order now|checkout|in stock now)\b/i;
var REMINDERS = 2;          // ring again on the next 2 checks after the first alarm
var FAIL_ALERT_AFTER = 12;  // warn after ~1 hour of failed checks

function setup() {
  stop();
  ScriptApp.newTrigger('tick').timeBased().everyMinutes(1).create();
  check();
  Logger.log('Backup watcher started: checks every 5 +/- 2 minutes (random).');
}

function stop() {
  ScriptApp.getProjectTriggers().forEach(function (t) { ScriptApp.deleteTrigger(t); });
}

function sendTest() {
  alarm_('BABBLE ALERT TEST: Google backup watcher (not real)',
         'TEST from the Google backup checker',
         'This is a test from the backup checker on Google\'s servers. ' +
         'If your phone, iPad and PC rang and you got this email, the backup works.', 5);
}

// Runs every minute, but only really checks at a random time 3-7 minutes after the last check.
function tick() {
  var props = PropertiesService.getScriptProperties();
  var next = Number(props.getProperty('nextAt') || 0);
  if (Date.now() < next) return;
  check();
}

function check() {
  var props = PropertiesService.getScriptProperties();
  props.setProperty('nextAt', String(Date.now() + Math.round((3 + Math.random() * 4) * 60 * 1000)));
  var state = JSON.parse(props.getProperty('state') || '{}');
  var reasons = [], problems = [];

  var pro = read_(PRO_URL, problems);
  if (pro) {
    if (pro.text.indexOf('mouth tracker pro') < 0) problems.push('Pro page looks wrong (site changed or URL moved)');
    else {
      var m = pro.textRaw.match(BUY_WORDS); if (m) reasons.push('Pro page now says "' + m[0] + '"');
      var price = pro.textRaw.match(/\$\s?\d+(?:[.,]\d\d)?/); if (price) reasons.push('Pro page shows a price: ' + price[0]);
      ['orders opening soon', 'price tba', 'coming soon'].forEach(function (p) {
        if (pro.text.indexOf(p) < 0) reasons.push('"' + p + '" is gone from the Pro page');
      });
      if (/availableForSale\\?"\s*:\s*true/i.test(pro.html)) reasons.push('Pro page has a store product that is for sale');
      if (/checkout is handled|fulfil?ment partner|select (?:your )?headset/i.test(pro.textRaw)) reasons.push('Pro page shows the checkout / headset picker');
      clickableBuyButtons_(pro.main).forEach(function (b) { reasons.push('the "' + b + '" button is clickable'); });
    }
  }
  var shop = read_(SHOP_URL, problems);
  if (shop) {
    if (shop.text.indexOf('mouth tracker pro') < 0) problems.push('Shop page looks wrong');
    else if (shop.text.indexOf('orders opening soon') < 0) reasons.push('"Orders opening soon" is gone from the shop page');
  }

  var released = reasons.length > 0;
  if (released && !state.released) {
    alarm_('BABBLE ALERT: Steam Frame tracker (Pro) looks available! [Google backup]',
           'Babble Steam Frame tracker looks AVAILABLE - go order!',
           'The Google backup checker thinks the Babble Mouth Tracker Pro can be ordered now.\n\nWhy:\n- ' +
           reasons.join('\n- '), 5);
    state.reminders = REMINDERS;
    state.releasedAt = new Date().toISOString();
    state.reasons = reasons;
  } else if (released && state.reminders > 0) {
    alarm_('[REMINDER] BABBLE ALERT: Steam Frame tracker (Pro) still looks available [Google backup]',
           'Reminder: Babble Steam Frame tracker looks AVAILABLE',
           'Still looks orderable:\n- ' + reasons.join('\n- '), 5);
    state.reminders--;
  }
  if (!released) state.reminders = 0;
  if (pro && shop) state.released = released;   // only trust a full, good read

  if (problems.length) {
    state.fails = (state.fails || 0) + 1;
    if (state.fails >= FAIL_ALERT_AFTER && !state.failWarned) {
      push_('Babble backup watcher can\'t read the shop',
            'The Google backup checker failed ' + state.fails + ' times in a row:\n- ' + problems.join('\n- '), 3);
      state.failWarned = true;
    }
  } else { state.fails = 0; state.failWarned = false; }

  state.checkedAt = new Date().toISOString();
  props.setProperty('state', JSON.stringify(state));
  Logger.log((released ? 'LOOKS AVAILABLE: ' + reasons.join('; ') : 'still coming soon') +
             (problems.length ? ' | problems: ' + problems.join('; ') : ''));
}

// ---------- helpers ----------
function read_(url, problems) {
  try {
    var r = UrlFetchApp.fetch(url, { muteHttpExceptions: true, followRedirects: true,
      headers: { 'Cache-Control': 'no-cache', 'User-Agent': 'Mozilla/5.0 (compatible; babble-release-watcher-backup/1.0)' } });
    if (r.getResponseCode() !== 200) { problems.push(url + ' answered ' + r.getResponseCode()); return null; }
    var html = r.getContentText();
    var mm = html.match(/<main[\s\S]*?<\/main>/i);
    var main = mm ? mm[0] : html;
    var raw = main.replace(/<(script|style|svg|noscript)[\s\S]*?<\/\1>/gi, ' ')
                  .replace(/<[^>]+>/g, ' ').replace(/&amp;/g, '&').replace(/&#x27;|&#39;/g, "'")
                  .replace(/&quot;/g, '"').replace(/&nbsp;/g, ' ').replace(/\s+/g, ' ');
    return { html: html, main: main, textRaw: raw, text: raw.toLowerCase() };
  } catch (e) { problems.push(url + ': ' + e); return null; }
}

function clickableBuyButtons_(main) {
  var out = [], re = /<button([^>]*)>([\s\S]*?)<\/button>/gi, m;
  while ((m = re.exec(main))) {
    var text = m[2].replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
    var disabled = /\bdisabled\b|aria-disabled="true"/i.test(m[1]);
    if (!disabled && (BUY_WORDS.test(text) || /\b(order|buy)\b/i.test(text))) out.push(text);
  }
  return out;
}

function alarm_(subject, title, body, priority) {
  push_(title, body, priority);
  try {
    MailApp.sendEmail(Session.getEffectiveUser().getEmail(), subject, body + '\n\nStore page: ' + PRO_URL +
                      '\n\n-- sent by your Babble backup watcher (Google Apps Script)');
  } catch (e) { Logger.log('Email failed: ' + e); }
}

function push_(title, body, priority) {
  var token = PropertiesService.getScriptProperties().getProperty('NTFY_TOKEN');
  var res = UrlFetchApp.fetch(NTFY_SERVER + '/', {
    method: 'post', contentType: 'application/json', muteHttpExceptions: true,
    headers: token ? { Authorization: 'Bearer ' + token.trim() } : {},
    payload: JSON.stringify({ topic: NTFY_TOPIC, title: title, message: body, priority: priority,
      tags: ['rotating_light'], click: PRO_URL,
      actions: [{ action: 'view', label: 'Open store page', url: PRO_URL }] })
  });
  Logger.log('ntfy answered ' + res.getResponseCode() + ': ' + res.getContentText().slice(0, 200));
}


// ---------- status address (read by the iPad page, PC alarm and GitHub) ----------
// Google can't get through ntfy's shared-address limit, so the GitHub checker, the PC
// alarm and the iPad page read this address every minute and relay the alarm to ntfy.
// Deploy -> New deployment -> Web app -> Execute as: Me, Who has access: Anyone.
function doGet() {
  var state = JSON.parse(PropertiesService.getScriptProperties().getProperty('state') || '{}');
  var test = JSON.parse(PropertiesService.getScriptProperties().getProperty('test') || '{}');
  var out = { released: !!state.released, releasedAt: state.releasedAt || null,
              reasons: state.reasons || [], checkedAt: state.checkedAt || null,
              test: test.at && (Date.now() - Date.parse(test.at) < 10 * 60 * 1000) ? test.at : null };
  return ContentService.createTextOutput(JSON.stringify(out)).setMimeType(ContentService.MimeType.JSON);
}

// Makes the status address say "TEST" for 10 minutes, so you can test the relays.
function relayTest() {
  PropertiesService.getScriptProperties().setProperty('test', JSON.stringify({ at: new Date().toISOString() }));
  Logger.log('Status address now shows a TEST alarm for 10 minutes.');
}
