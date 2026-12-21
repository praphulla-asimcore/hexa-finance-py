/**
 * APEX AP Inbox — Gmail intake for the procurement mailbox.
 *
 * Runs inside the procurement mailbox (Google Apps Script, every minute).
 * Each new email's attachments are sent to APEX one by one; APEX reads the
 * invoice and prepares the AP – Overheads bill. Setup: docs/ap-email-intake.md.
 *
 * Script properties (Project Settings → Script properties):
 *   APEX_URL        https://apex.hexamatics.finance
 *   APEX_INBOX_KEY  the same value as AP_INBOX_API_KEY on Vercel
 *   GMAIL_QUERY     optional extra filter, e.g. "to:procurement@hexamatics.com"
 *
 * Safe to run again at any time: APEX stores each attachment once, and an
 * email is only marked done here after APEX has confirmed every attachment.
 * An email that failed is tried again on the next run.
 */

var LOOKBACK_DAYS = 3;                      // emails older than this are not picked up (first run included)
var FORWARD_MAX_BYTES = 3 * 1024 * 1024;    // Vercel refuses bigger bodies: larger files arrive as "too large"
var MIN_IMAGE_BYTES = 15 * 1024;            // smaller images are logos / signatures, not invoices
var RUN_BUDGET_MS = 4.5 * 60 * 1000;        // Apps Script stops a run at 6 minutes
var DONE_LABEL = 'APEX/Sent';
var FAILED_LABEL = 'APEX/Failed';
var SEEN_KEEP_DAYS = LOOKBACK_DAYS + 2;

function apexIntake() {
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(1000)) return;          // the previous run is still going
  var started = Date.now(), props = PropertiesService.getScriptProperties();
  var url = (props.getProperty('APEX_URL') || '').replace(/\/+$/, '');
  var key = props.getProperty('APEX_INBOX_KEY') || '';
  var mailbox = Session.getEffectiveUser().getEmail();
  var seen = loadSeen_(), emails = 0, error = '';
  try {
    if (!url || !key) throw new Error('Set APEX_URL and APEX_INBOX_KEY in the script properties');
    var extra = props.getProperty('GMAIL_QUERY') || '';
    var query = ('has:attachment newer_than:' + LOOKBACK_DAYS + 'd -in:sent -in:drafts -in:trash -in:spam ' + extra).trim();
    var threads = GmailApp.search(query, 0, 100);
    for (var t = 0; t < threads.length && Date.now() - started < RUN_BUDGET_MS; t++) {
      var messages = threads[t].getMessages(), threadDone = true;
      for (var m = 0; m < messages.length; m++) {
        var msg = messages[m], id = msg.getId();
        if (seen[id]) continue;
        if (msg.isInTrash() || msg.isDraft() || msg.getFrom().indexOf(mailbox) !== -1) { seen[id] = Date.now(); continue; }
        if (Date.now() - started >= RUN_BUDGET_MS) { threadDone = false; break; }
        emails++;
        var result = sendMessage_(url, key, mailbox, msg);
        if (result === 'ok') {
          seen[id] = Date.now();
        } else if (result === 'rejected') {   // APEX refused it for good: mark it so a person can look
          seen[id] = Date.now();
          threads[t].addLabel(label_(FAILED_LABEL));
        } else {
          threadDone = false;                 // network / server trouble: try again next run
          error = result;
        }
      }
      if (threadDone) threads[t].addLabel(label_(DONE_LABEL));
    }
    saveSeen_(seen);
    // Read what was stored, one invoice per call, while time allows.
    while (Date.now() - started < RUN_BUDGET_MS) {
      var res = post_(url + '/api/ap/inbox/process', key, {});
      if (res.code !== 200) { error = error || ('process: HTTP ' + res.code); break; }
      if (!res.body.processed || !res.body.remaining) break;
    }
  } catch (e) {
    error = String(e && e.message || e);
  } finally {
    saveSeen_(seen);
    try { post_(url + '/api/ap/inbox/heartbeat', key, {mailbox: mailbox, emailsSeen: emails, error: error}); } catch (e2) {}
    lock.releaseLock();
  }
}

/** → 'ok' | 'rejected' | an error message (retry next run). */
function sendMessage_(url, key, mailbox, msg) {
  var atts = msg.getAttachments({includeInlineImages: false, includeAttachments: true});
  var from = parseFrom_(msg.getFrom());
  var base = {
    messageId: msg.getId(), threadId: msg.getThread().getId(), mailbox: mailbox,
    fromAddress: from.address, fromName: from.name, to: msg.getTo() + (msg.getCc() ? ', ' + msg.getCc() : ''),
    subject: msg.getSubject(), receivedAt: msg.getDate().toISOString(),
    snippet: (msg.getPlainBody() || '').slice(0, 500)
  };
  var rejected = false;
  for (var i = 0; i < atts.length; i++) {
    var a = atts[i], type = (a.getContentType() || '').toLowerCase(), size = a.getSize();
    if (type.indexOf('image/') === 0 && size < MIN_IMAGE_BYTES) continue;
    var att = {name: a.getName() || ('attachment-' + (i + 1)), mime: type, size: size};
    if (size > FORWARD_MAX_BYTES) att.tooLarge = true;
    else att.data = Utilities.base64Encode(a.getBytes());
    var res = post_(url + '/api/ap/inbox/ingest', key, Object.assign({}, base, {attachment: att}));
    if (res.code === 200) continue;
    if (res.code >= 400 && res.code < 500 && res.code !== 401 && res.code !== 429) { rejected = true; continue; }
    return 'ingest ' + att.name + ': HTTP ' + res.code + ' ' + JSON.stringify(res.body).slice(0, 200);
  }
  return rejected ? 'rejected' : 'ok';
}

function post_(url, key, payload) {
  var resp = UrlFetchApp.fetch(url, {
    method: 'post', contentType: 'application/json', muteHttpExceptions: true,
    headers: {'X-Apex-Inbox-Key': key}, payload: JSON.stringify(payload)
  });
  var body = {};
  try { body = JSON.parse(resp.getContentText() || '{}'); } catch (e) {}
  return {code: resp.getResponseCode(), body: body};
}

function parseFrom_(raw) {
  var m = /^\s*"?([^"<]*?)"?\s*<([^>]+)>\s*$/.exec(raw || '');
  return m ? {name: m[1].trim(), address: m[2].trim().toLowerCase()} : {name: '', address: (raw || '').trim().toLowerCase()};
}

function label_(name) {
  return GmailApp.getUserLabelByName(name) || GmailApp.createLabel(name);
}

// Message ids already sent, kept LOOKBACK_DAYS + 2 days. Stored in chunks:
// one script property holds at most 9 KB.
function loadSeen_() {
  var props = PropertiesService.getScriptProperties().getProperties(), json = '';
  for (var i = 0; props['SEEN_' + i] !== undefined; i++) json += props['SEEN_' + i];
  try { return JSON.parse(json || '{}'); } catch (e) { return {}; }
}

function saveSeen_(seen) {
  var store = PropertiesService.getScriptProperties();
  var cutoff = Date.now() - SEEN_KEEP_DAYS * 86400000, kept = {};
  for (var id in seen) if (seen[id] >= cutoff) kept[id] = seen[id];
  var json = JSON.stringify(kept), chunks = {}, n = 0;
  for (var at = 0; at < json.length; at += 8000) chunks['SEEN_' + (n++)] = json.slice(at, at + 8000);
  store.setProperties(chunks);
  for (var j = n; store.getProperty('SEEN_' + j) !== null; j++) store.deleteProperty('SEEN_' + j);
}

/** Run once by hand: creates the every-minute trigger. */
function installTrigger() {
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === 'apexIntake') ScriptApp.deleteTrigger(t);
  });
  ScriptApp.newTrigger('apexIntake').timeBased().everyMinutes(1).create();
}
