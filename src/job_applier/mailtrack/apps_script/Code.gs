/**
 * job-applier mail tracker. READ-ONLY: only reads threads under the Gmail label LABEL.
 * Never sends, labels, trashes or modifies mail. Returns metadata only (never full bodies):
 * message id, received date, sender domain, subject (<=200), short snippet (<=200) around key phrases.
 * Secret: Script Property TOKEN. Optional Script Properties: WINDOW_DAYS (default 30).
 */
var LABEL = 'jobtrack';
var VERSION = 1;
var MAX_ITEMS = 500;
var KEY_PHRASES = [
  'thank you for applying', 'application received', 'received your application', 'hackerrank', 'codility',
  'codesignal', 'karat', 'hirevue', 'criteria', 'harver', 'take-home', 'coding challenge', 'assessment',
  'interview', 'schedule', 'calendly', 'unfortunately', 'not moving forward', 'other candidates', 'regret',
  'position has been filled', 'offer letter', 'pleased to offer', 'within', 'expires', 'due', 'deadline'
];

function safeEqual_(a, b) {            // constant-time comparison
  a = String(a || ''); b = String(b || '');
  var diff = a.length ^ b.length;
  var n = Math.max(a.length, b.length);
  for (var i = 0; i < n; i++) {
    diff |= (a.charCodeAt(i) || 0) ^ (b.charCodeAt(i) || 0);
  }
  return diff === 0;
}

function domainOf_(from) {
  var m = String(from).match(/@([A-Za-z0-9.\-]+)/);
  return m ? m[1].toLowerCase().slice(0, 100) : 'unknown';
}

function snippetOf_(body) {
  var text = String(body || '').replace(/\s+/g, ' ');
  var low = text.toLowerCase();
  var best = -1;
  for (var i = 0; i < KEY_PHRASES.length; i++) {
    var p = low.indexOf(KEY_PHRASES[i]);
    if (p >= 0 && (best < 0 || p < best)) best = p;
  }
  if (best < 0) return '';
  var start = Math.max(0, best - 60);
  return text.substring(start, start + 200);
}

function collect_(windowDays) {
  var q = 'label:' + LABEL + ' newer_than:' + windowDays + 'd';
  var threads = GmailApp.search(q, 0, 100);
  var items = [];
  for (var t = 0; t < threads.length && items.length < MAX_ITEMS; t++) {
    var msgs = threads[t].getMessages();
    for (var m = 0; m < msgs.length && items.length < MAX_ITEMS; m++) {
      var msg = msgs[m];
      items.push({
        id: String(msg.getId()),
        received: msg.getDate().toISOString(),
        domain: domainOf_(msg.getFrom()),
        subject: String(msg.getSubject() || '').substring(0, 200),
        snippet: snippetOf_(msg.getPlainBody()).substring(0, 200)   // body is read but never returned
      });
    }
  }
  return items;
}

function doGet(e) {
  var props = PropertiesService.getScriptProperties();
  var token = props.getProperty('TOKEN');
  var given = e && e.parameter ? e.parameter.t : '';
  if (!token || !safeEqual_(given, token)) {
    return ContentService.createTextOutput(JSON.stringify({error: 'forbidden'}))
      .setMimeType(ContentService.MimeType.JSON);
  }
  var days = parseInt((e.parameter && e.parameter.days) || props.getProperty('WINDOW_DAYS') || '30', 10);
  if (!(days >= 1 && days <= 90)) days = 30;
  var now = new Date().toISOString();
  var out = {version: VERSION, generated_at: now, heartbeat: props.getProperty('LAST_RUN') || '1970-01-01T00:00:00.000Z', items: collect_(days)};
  return ContentService.createTextOutput(JSON.stringify(out)).setMimeType(ContentService.MimeType.JSON);
}

/** Run once manually (approves the consent screen) and on the daily trigger (keeps heartbeat fresh). */
function dailyHeartbeat() {
  PropertiesService.getScriptProperties().setProperty('LAST_RUN', new Date().toISOString());
  collect_(7);
}
