/**
 * BarkMeter mail sender. Lives in an Apps Script project owned by barkmeterapp@gmail.com,
 * so tester emails come from that address. The Cloudflare Worker posts here with MAIL_KEY.
 *
 * Setup: paste into a new project at script.google.com (signed in as barkmeterapp@gmail.com),
 * run testMail once to allow sending, then Deploy > New deployment > Web app,
 * Execute as: Me, Who has access: Anyone. Put the web app URL in the Worker secret MAIL_URL.
 */
const MAIL_KEY = 'PASTE_MAIL_KEY_HERE'; // never commit the real key

function doPost(e) {
  let d;
  try { d = JSON.parse(e.postData.contents); } catch (err) { return out({ ok: false, error: 'bad request' }); }
  if (!d.key || d.key !== MAIL_KEY) return out({ ok: false, error: 'bad key' });
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(String(d.to || ''))) return out({ ok: false, error: 'bad address' });
  MailApp.sendEmail({ to: d.to, subject: String(d.subject || 'BarkMeter').slice(0, 200), body: String(d.body || '').slice(0, 5000), name: 'BarkMeter' });
  return out({ ok: true });
}

function out(o) {
  return ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON);
}

// Run once from the editor to grant permission to send mail.
function testMail() {
  MailApp.sendEmail(Session.getActiveUser().getEmail(), 'BarkMeter mail test', 'Mail sending works.');
}
