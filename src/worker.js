/**
 * Bark Meter demo on Cloudflare
 *
 *   /            app page: sign in, My log, Feedback, Admin (owner)
 *   /listener    the Listener page (index.html), wired to /api/rpc
 *   /api/...     JSON API (cookie sign-in)
 *   cron         every 5 min: merges StickC clip parts, then prunes audio that no ordinance rule needs
 *                (pruneEvidence; Google Sheet + Drive sync is turned off: GOOGLE_SYNC)
 *
 *   /auth/google      "Sign in with Google" (approved emails only; set on the Admin tab)
 *   /api/stick/hello, /api/stick/clip   Bark Stick (M5StickC) check-in and 10 s WAV uploads
 *
 *   /api/tester-request   public "Request to be an alpha tester" form (owner approves on the Admin tab)
 *
 * Secrets (Worker → Settings → Variables and Secrets):
 *   APPS_SCRIPT_URL       the Apps Script web app address (ends in /exec)
 *   APPS_SCRIPT_KEY       the Apps Script secret key (also the code that creates the owner account)
 *   GOOGLE_CLIENT_ID      Google Cloud → Google Auth Platform → Clients (Web application)
 *   GOOGLE_CLIENT_SECRET  same client; redirect URI is <site>/auth/google/callback
 *   MAIL_URL, MAIL_KEY    optional: the barkmeterapp@gmail.com mail script (see mail/Mail.gs) for tester emails
 *   TURNSTILE_SITE_KEY, TURNSTILE_SECRET   optional: Cloudflare Turnstile bot check on the request form
 */
import { Buffer } from 'node:buffer';

const TZ = 'America/Los_Angeles';
const SESSION_DAYS = 365;
const MAX_TESTERS = 60;
const CLIP_SYNC_START = Date.parse('2026-11-01T00:00:00Z');
// Built by .github/workflows/android.yml and attached to the "android" release.
const ANDROID_APK_URL = 'https://github.com/jrehagen1-sudo/bark-listener/releases/download/android/BarkMeter.apk';
// Off (Dec 2026): everything stays on Cloudflare only. The sync code is kept in case it is wanted again.
const GOOGLE_SYNC = false;
const CLIPS_PER_RUN = 2;         // each direction, keeps each sync run small
const ROWS_PER_PUSH = 200;

const DEFAULT_SETTINGS = {
  threshold: 0.25, gapSeconds: 60, minBarks: 3, sustainedMinutes: 5, clipMinutes: 5,
  audioMinMinutes: 1, shortBurstWindowMinutes: 30, sessionGapMinutes: 30,
  incessantMinutes: 30, intermittentMinutes: 60, windowHours: 24, quietStart: 22, quietEnd: 7,
  preparedBy: '', monitoringLocation: '', subjectProperty: '', caseReference: '',
  ordinanceName: 'OC Animal Care barking ordinance', listenerUrl: ''
};

const SCHEMA = [
  `CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, name TEXT, role TEXT, active INTEGER DEFAULT 1,
     created TEXT, last_login TEXT, pass TEXT, updated INTEGER DEFAULT 0, dirty INTEGER DEFAULT 1)`,
  `CREATE TABLE IF NOT EXISTS auth_sessions (token_hash TEXT PRIMARY KEY, email TEXT, expires INTEGER)`,
  `CREATE TABLE IF NOT EXISTS episodes (id TEXT PRIMARY KEY, user TEXT, start TEXT, end TEXT, duration_min REAL,
     bark_seconds REAL, density REAL, peak_conf REAL, avg_conf REAL, peak_db REAL, sustained INTEGER,
     clips_url TEXT, clip_count INTEGER DEFAULT 0, device TEXT, session_id TEXT, notes TEXT, bark_session TEXT,
     updated INTEGER DEFAULT 0, dirty INTEGER DEFAULT 1)`,
  `CREATE INDEX IF NOT EXISTS episodes_user_start ON episodes (user, start)`,
  `CREATE TABLE IF NOT EXISTS listen_sessions (id TEXT PRIMARY KEY, user TEXT, device TEXT, started TEXT,
     last_beat TEXT, stopped TEXT, status TEXT, updated INTEGER DEFAULT 0, dirty INTEGER DEFAULT 1)`,
  `CREATE TABLE IF NOT EXISTS feedback (id TEXT PRIMARY KEY, user TEXT, created TEXT, kind TEXT, message TEXT,
     page TEXT, status TEXT, reply TEXT, updated INTEGER DEFAULT 0, dirty INTEGER DEFAULT 1)`,
  `CREATE TABLE IF NOT EXISTS clips (key TEXT PRIMARY KEY, user TEXT, episode_id TEXT, name TEXT, size INTEGER,
     mime TEXT, created TEXT, drive_id TEXT, in_r2 INTEGER DEFAULT 0, tries INTEGER DEFAULT 0)`,
  `CREATE INDEX IF NOT EXISTS clips_drive ON clips (drive_id)`,
  `CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)`,
  `CREATE TABLE IF NOT EXISTS sticks (code TEXT PRIMARY KEY, secret_hash TEXT, user TEXT, name TEXT,
     created TEXT, last_seen TEXT, session_id TEXT)`,
  `CREATE TABLE IF NOT EXISTS tester_requests (id TEXT PRIMARY KEY, email TEXT, created TEXT, ip TEXT,
     country TEXT, region TEXT, city TEXT, status TEXT, decided TEXT)`,
  `CREATE INDEX IF NOT EXISTS tester_requests_email ON tester_requests (email)`
];

let schemaReady = null;
function ensureSchema(env) {
  if (!schemaReady) {
    schemaReady = env.DB.batch(SCHEMA.map((s) => env.DB.prepare(s)))
      .then(() => env.DB.prepare('ALTER TABLE episodes ADD COLUMN evidence TEXT').run().catch(() => {}))  // already added
      .catch((e) => { schemaReady = null; throw e; });
  }
  return schemaReady;
}

/* ================================================================ entry */

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);
    const p = url.pathname;
    try {
      if (p === '/api/stick/hello' || p === '/api/stick/clip' || p === '/api/stick/firmware') {
        await ensureSchema(env);
        return await handleStickDevice(req, env, url, ctx);
      }
      if (p.startsWith('/api/')) {
        await ensureSchema(env);
        return await handleApi(req, env, ctx, url);
      }
      if (p === '/auth/google') return googleStart(req, env, url);
      if (p === '/auth/google/callback') {
        await ensureSchema(env);
        return await googleCallback(req, env, url);
      }
      if (p === '/' || p === '/app') return asset(env, url, '/cf/app');
      if (p === '/dashboard') {
        await ensureSchema(env);
        if (!(await currentUser(req, env))) return Response.redirect(url.origin + '/', 302);
        return asset(env, url, '/cf/dashboard');
      }
      if (p === '/report.js') return reportScript(env, url);
      // Program files for the Pi listener's updater and installer (nothing private: the repo is public).
      if (/^\/pi\/(barkpi\.py|yamnet_np\.py|yamnet_pi\.npz|barkpi\.service|install\.sh)$/.test(p)) return asset(env, url, p);
      if (p === '/android.apk') return Response.redirect(ANDROID_APK_URL, 302);
      if (p === '/listener') {
        await ensureSchema(env);
        const me = await currentUser(req, env);
        if (!me) return Response.redirect(url.origin + '/', 302);
        return asset(env, url, '/');
      }
      return new Response('Not found', { status: 404 });
    } catch (e) {
      return json({ ok: false, error: 'Server error: ' + (e && e.message || e) }, 500);
    }
  },

  async scheduled(event, env, ctx) {
    ctx.waitUntil(mergeStaleStickParts(env).catch(() => {})
      .then(() => ensureSchema(env)).then(() => pruneEvidence(env)).catch(() => {})
      .then(() => (GOOGLE_SYNC ? runSync(env) : null)));
  }
};

async function asset(env, url, path) {
  const res = await env.ASSETS.fetch(new Request(new URL(path, url.origin)));
  const h = new Headers(res.headers);
  h.set('cache-control', 'no-cache');
  return new Response(res.body, { status: res.status, headers: h });
}

// The analytics + PDF code is shared with the Apps Script dashboard; strip its <script> wrapper.
async function reportScript(env, url) {
  const res = await env.ASSETS.fetch(new Request(new URL('/apps-script/Report.html', url.origin)));
  if (!res.ok) return new Response('Not found', { status: 404 });
  const js = (await res.text()).replace(/^\s*<script>/, '').replace(/<\/script>\s*$/, '');
  return new Response(js, { headers: { 'content-type': 'text/javascript; charset=utf-8', 'cache-control': 'no-cache' } });
}

/* ================================================================ helpers */

function json(obj, status = 200, headers = {}) {
  return new Response(JSON.stringify(obj), {
    status, headers: Object.assign({ 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' }, headers)
  });
}
const okRes = (result, headers) => json({ ok: true, result }, 200, headers);
const errRes = (msg, status = 200) => json({ ok: false, error: msg }, status);

async function sha256hex(s) {
  const d = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(s));
  return [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, '0')).join('');
}
function randomHex(bytes) {
  const a = new Uint8Array(bytes);
  crypto.getRandomValues(a);
  return [...a].map((b) => b.toString(16).padStart(2, '0')).join('');
}
function safeEqual(a, b) {
  a = String(a || ''); b = String(b || '');
  if (!a || a.length !== b.length) return false;
  let r = 0;
  for (let i = 0; i < a.length; i++) r |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return r === 0;
}
function getCookie(req, name) {
  const m = (req.headers.get('cookie') || '').match(new RegExp('(?:^|;\\s*)' + name + '=([^;]+)'));
  return m ? decodeURIComponent(m[1]) : '';
}
const nowIso = () => new Date().toISOString();
const round = (n, d) => { const p = Math.pow(10, d); return Math.round((Number(n) || 0) * p) / p; };
const normEmail = (e) => String(e || '').trim().toLowerCase();
const safeName = (s) => String(s || 'clip.mp3').replace(/[^\w.-]/g, '_').slice(0, 80);
const safeUser = (s) => String(s || '').replace(/[^\w@.+-]/g, '_').slice(0, 120);

function tzParts(d) {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: TZ, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'
  }).formatToParts(d);
  const o = {};
  parts.forEach((p) => { o[p.type] = p.value; });
  return o;
}

async function getMeta(env, k, d = '') {
  const r = await env.DB.prepare('SELECT v FROM meta WHERE k = ?').bind(k).first();
  return r ? r.v : d;
}
function setMetaStmt(env, k, v) {
  return env.DB.prepare('INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v').bind(k, String(v));
}
const setMeta = (env, k, v) => setMetaStmt(env, k, v).run();

/* ================================================================ accounts */

async function currentUser(req, env) {
  const tok = getCookie(req, 'bm_s');
  if (!tok) return null;
  const th = await sha256hex(tok);
  return await env.DB.prepare(
    `SELECT u.email, u.name, u.role FROM auth_sessions s JOIN users u ON u.email = s.email
     WHERE s.token_hash = ? AND s.expires > ? AND u.active = 1`
  ).bind(th, Date.now()).first();
}

async function newSessionCookie(env, email) {
  const tok = randomHex(32);
  const exp = Date.now() + SESSION_DAYS * 86400000;
  await env.DB.batch([
    env.DB.prepare('INSERT INTO auth_sessions (token_hash, email, expires) VALUES (?, ?, ?)').bind(await sha256hex(tok), email, exp),
    env.DB.prepare('DELETE FROM auth_sessions WHERE expires < ?').bind(Date.now())
  ]);
  return { 'set-cookie': `bm_s=${tok}; Path=/; Max-Age=${SESSION_DAYS * 86400}; HttpOnly; Secure; SameSite=Lax` };
}

// The browser stretches the password (PBKDF2, salted with the email); the server stores a hash of that.
const passHash = (email, derived) => sha256hex(String(derived) + ':' + email);

async function signup(env, b) {
  const email = normEmail(b.email);
  const name = String(b.name || '').trim().slice(0, 60);
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email) || email.length > 120) return errRes('Enter a valid email address.');
  if (!/^[0-9a-f]{64}$/.test(String(b.pass || ''))) return errRes('Password problem. Reload the page and try again.');
  if (!name) return errRes('Enter your name.');

  // Only the first (owner) account is made here; testers sign in with Google.
  const count = (await env.DB.prepare('SELECT COUNT(*) AS n FROM users').first()).n;
  if (count > 0) return errRes('New accounts use "Sign in with Google". Ask the owner to approve your Gmail address.');
  if (!env.APPS_SCRIPT_KEY) return errRes('Setup is not finished: add the APPS_SCRIPT_KEY secret in Cloudflare first.');
  if (!safeEqual(String(b.invite || '').trim(), env.APPS_SCRIPT_KEY)) return errRes('For the first (owner) account, the invite code is your Apps Script secret key.');
  const role = 'owner';
  if (await env.DB.prepare('SELECT 1 FROM users WHERE email = ?').bind(email).first()) {
    return errRes('An account with this email already exists. Sign in instead.');
  }
  const now = nowIso();
  await env.DB.prepare(
    `INSERT INTO users (email, name, role, active, created, last_login, pass, updated, dirty) VALUES (?, ?, ?, 1, ?, ?, ?, ?, 1)`
  ).bind(email, name, role, now, now, await passHash(email, b.pass), Date.now()).run();
  return okRes({ email, name, role }, await newSessionCookie(env, email));
}

async function login(env, b) {
  const email = normEmail(b.email);
  const u = await env.DB.prepare('SELECT email, name, role, active, pass FROM users WHERE email = ?').bind(email).first();
  if (!u || !safeEqual(await passHash(email, b.pass), u.pass)) return errRes('Email or password is not right.');
  if (!u.active) return errRes('This account is turned off. Contact the Bark Meter owner.');
  await env.DB.prepare('UPDATE users SET last_login = ?, updated = ?, dirty = 1 WHERE email = ?').bind(nowIso(), Date.now(), email).run();
  return okRes({ email: u.email, name: u.name, role: u.role }, await newSessionCookie(env, email));
}

/* ================================================================ Android app linking
 * A signed-in user gets a one-time code (valid 15 min) and types it into the Android app,
 * which trades it for its own long-lived sign-in token (sent as the bm_s cookie). */

const CODE_CHARS = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'; // no 0/O, 1/I
const DEVICE_DAYS = 3650;

async function newDeviceCode(env, me) {
  const a = new Uint8Array(8);
  crypto.getRandomValues(a);
  const raw = [...a].map((b) => CODE_CHARS[b % CODE_CHARS.length]).join('');
  const exp = Date.now() + 15 * 60000;
  await env.DB.batch([
    setMetaStmt(env, 'devcode:' + raw, JSON.stringify({ email: me.email, exp })),
    env.DB.prepare(`DELETE FROM meta WHERE k LIKE 'devcode:%' AND CAST(json_extract(v, '$.exp') AS INTEGER) < ?`).bind(Date.now())
  ]);
  return { code: raw.slice(0, 4) + '-' + raw.slice(4), expires: exp };
}

async function claimDevice(env, b) {
  const raw = String(b.code || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
  if (raw.length !== 8) return errRes('Enter the 8-character code from the Bark Meter website.');
  const k = 'devcode:' + raw;
  let rec = null;
  try { rec = JSON.parse(await getMeta(env, k, 'null')); } catch (e) {}
  if (!rec || !(rec.exp > Date.now())) return errRes('That code is wrong or has expired. Get a new one on the website.');
  await env.DB.prepare('DELETE FROM meta WHERE k = ?').bind(k).run();
  const u = await env.DB.prepare('SELECT email, name, role, active FROM users WHERE email = ?').bind(rec.email).first();
  if (!u || !u.active) return errRes('This account is turned off. Contact the Bark Meter owner.');
  const tok = randomHex(32);
  await env.DB.prepare('INSERT INTO auth_sessions (token_hash, email, expires) VALUES (?, ?, ?)')
    .bind(await sha256hex(tok), u.email, Date.now() + DEVICE_DAYS * 86400000).run();
  return okRes({ token: tok, email: u.email, name: u.name, role: u.role });
}

/* ================================================================ Bark Stick (M5StickC Plus)
 * The Stick shows a 6-character code (end of its Wi-Fi MAC) and makes its own random key on first start.
 * Its first check-in registers code + key (unlinked). The user types the code on the website to link it.
 * Uploads: POST /api/stick/clip?code=&clip=&part=N, body = one 10 s WAV; then ...&end=1&parts=&bark=&peak=
 * Device requests send  Authorization: Bearer <key>. */

const STICK_SEG_SEC = 10;      // seconds per uploaded WAV part
const STICK_TRIGGER_SEC = 10;  // barking before a recording starts
const STICK_KEEP_PARTS = 30;   // 30 x 10 s = 5 minutes of barking in first.wav and in last.wav
// Whisper's usual output for noise with no speech in it; these alone don't count as a voice.
const WHISPER_NOISE = new Set(['', 'you', 'thank you', 'thanks', 'thanks for watching', 'thank you for watching', 'bye', 'okay', 'oh', 'uh', 'um', 'hmm']);

async function stickAuth(req, env, url) {
  const code = String(url.searchParams.get('code') || '').toUpperCase();
  if (!/^[0-9A-F]{6}$/.test(code)) return { err: errRes('Bad device code', 400) };
  const m = /^Bearer\s+([0-9a-fA-F]{32,128})$/.exec(req.headers.get('authorization') || '');
  if (!m) return { err: errRes('Missing device key', 401) };
  const h = await sha256hex(m[1].toLowerCase());
  let row = await env.DB.prepare('SELECT * FROM sticks WHERE code = ?').bind(code).first();
  const now = nowIso();
  if (!row) {
    row = { code, secret_hash: h, user: null, name: 'Bark Stick ' + code, created: now, last_seen: now, session_id: null };
    await env.DB.prepare('INSERT INTO sticks (code, secret_hash, user, name, created, last_seen, session_id) VALUES (?, ?, NULL, ?, ?, ?, NULL)')
      .bind(code, h, row.name, now, now).run();
  } else if (!safeEqual(h, row.secret_hash)) {
    return { err: errRes('Wrong device key. Unlink this Stick on the website, then restart it.', 403) };
  }
  // The Raspberry Pi listener shares the Stick's API; name it for what it is, here and in its open session.
  if (/^BarkPi\//.test(req.headers.get('user-agent') || '') && row.name === 'Bark Stick ' + code) {
    row.name = 'Bark Pi ' + code;
    await env.DB.batch([
      env.DB.prepare('UPDATE sticks SET name = ? WHERE code = ?').bind(row.name, code),
      env.DB.prepare('UPDATE listen_sessions SET device = ?, updated = ?, dirty = 1 WHERE id = ?').bind(row.name, Date.now(), row.session_id || '')
    ]);
  }
  return { row };
}

async function stickOwner(env, row) {
  if (!row.user) return null;
  return await env.DB.prepare('SELECT email, name, role FROM users WHERE email = ? AND active = 1').bind(row.user).first();
}

async function handleStickDevice(req, env, url, ctx) {
  if (url.pathname === '/api/stick/firmware') {
    const a = await stickAuth(req, env, url);
    if (a.err) return a.err;
    return stickFirmwareFile(env);
  }
  if (req.method !== 'POST') return errRes('POST only', 405);
  const a = await stickAuth(req, env, url);
  if (a.err) return a.err;
  const row = a.row;
  const owner = await stickOwner(env, row);
  const now = nowIso();

  if (url.pathname === '/api/stick/hello') {
    let sessionId = row.session_id || null;
    if (owner) {
      // Heartbeat: keep one Running listen session per Stick so the dashboard shows it online.
      const ses = sessionId ? await env.DB.prepare('SELECT user, last_beat, status FROM listen_sessions WHERE id = ?').bind(sessionId).first() : null;
      const fresh = ses && ses.user === owner.email && ses.status === 'Running' && Date.now() - Date.parse(ses.last_beat) < 20 * 60000;
      if (fresh) {
        await touchSession(env, owner, sessionId, false);
      } else {
        if (ses && ses.status === 'Running') await touchSession(env, { email: ses.user }, sessionId, true);
        sessionId = (await startSession(env, owner, row.name)).sessionId;
      }
    }
    await env.DB.prepare('UPDATE sticks SET last_seen = ?, session_id = ? WHERE code = ?').bind(now, sessionId, row.code).run();
    const fw = await stickFirmwareInfo(env);
    return okRes({ code: row.code, linked: !!owner, name: row.name, fw: fw.v || 0, fwSize: fw.size || 0, fwSha: fw.sha || '' });
  }

  // ---- clip upload / end of recording
  await env.DB.prepare('UPDATE sticks SET last_seen = ? WHERE code = ?').bind(now, row.code).run();
  if (!owner) return errRes('Not linked yet. Type code ' + row.code + ' on the Bark Meter website.', 403);
  const clip = String(url.searchParams.get('clip') || '');
  if (!/^[\w-]{1,40}$/.test(clip)) return errRes('Bad clip id', 400);
  const mapKey = `stickclip:${row.code}:${clip}`;
  let map = null;
  try { map = JSON.parse(await getMeta(env, mapKey, 'null')); } catch (e) {}

  if (url.searchParams.get('end') === '1') {
    if (!map) return okRes('no episode');
    const parts = Math.max(1, Math.min(100, parseInt(url.searchParams.get('parts'), 10) || 1));
    const loudRaw = String(url.searchParams.get('loud') || '');
    const loud = /^\d+(,\d+)*$/.test(loudRaw) ? loudRaw.split(',').map(Number) : null;   // older Stick code sends none
    const bark = Math.max(0, Number(url.searchParams.get('bark')) || 0);
    const peak = Number(url.searchParams.get('peak'));
    ctx.waitUntil(finishStickRecording(env, owner, row.code, map, clip, parts, loud, bark, peak).catch(() => {}));
    return okRes('ended');
  }

  const part = parseInt(url.searchParams.get('part'), 10);
  if (!(part >= 0 && part < 100)) return errRes('Bad part number', 400);
  const bytes = new Uint8Array(await req.arrayBuffer());
  if (bytes.length < 44 || bytes.length > 2 * 1024 * 1024) return errRes('Bad clip size', 400);
  if (String.fromCharCode(bytes[0], bytes[1], bytes[2], bytes[3]) !== 'RIFF') return errRes('Not a WAV file', 400);

  const nowMs = Date.now();
  if (!map) {
    // First part of a new recording. The request finishes as the 10 s part ends.
    const recStart = nowMs - (part + 1) * STICK_SEG_SEC * 1000;
    // The Pi (v17+) sends pre=1: its recording already includes the barks that started it.
    // The Stick (4-spikes rule) sends lead= the seconds between its first spike and the recording's start.
    const leadRaw = url.searchParams.get('lead');
    const lead = url.searchParams.get('pre') === '1' ? 0
      : /^\d+$/.test(leadRaw || '') ? Math.min(STICK_TRIGGER_SEC, Number(leadRaw)) : STICK_TRIGGER_SEC;
    const leadBark = leadRaw ? Math.min(4, lead) : lead;     // 4 spikes = at most 4 seconds with barking
    const barkStart = recStart - lead * 1000;
    // Same episode as the Stick's last recording if barking resumed within the gap (default 60 s),
    // including the back-to-back recordings the Stick makes every 5 minutes while barking goes on.
    const gapMs = (Number((await settingsFor(env, owner)).gapSeconds) || 60) * 1000;
    let last = {};
    try { last = JSON.parse(await getMeta(env, 'stickep:' + row.code, '{}')); } catch (e) {}
    const lastEp = last.id ? await env.DB.prepare('SELECT user FROM episodes WHERE id = ?').bind(last.id).first() : null;
    let epId;
    if (lastEp && lastEp.user === owner.email && barkStart - (Number(last.lastBark) || 0) < gapMs) {
      epId = last.id;
    } else {
      epId = 'E' + 'stick-' + row.code + '-' + clip;
      await logEpisode(env, owner, {
        id: epId, start: new Date(barkStart).toISOString(), end: new Date(nowMs).toISOString(),
        barkSeconds: leadBark, peakConf: 0, avgConf: 0, peakDb: 0, sustained: false,
        device: row.name, sessionId: row.session_id || ''
      });
    }
    map = { ep: epId, rec: recStart };
    await env.DB.batch([
      setMetaStmt(env, mapKey, JSON.stringify(map)),
      setMetaStmt(env, 'stickep:' + row.code, JSON.stringify({ id: epId, lastBark: nowMs }))
    ]);
  } else {
    const ep = await env.DB.prepare('SELECT start, end FROM episodes WHERE id = ?').bind(map.ep).first();
    if (ep) {
      const start = Date.parse(ep.start);
      const end = Math.max(Date.parse(ep.end), nowMs);
      await env.DB.prepare('UPDATE episodes SET end = ?, duration_min = ?, updated = ?, dirty = 1 WHERE id = ?')
        .bind(new Date(end).toISOString(), round((end - start) / 60000, 2), nowMs, map.ep).run();
    }
  }
  const epId = map.ep;
  const name = `part-${clip}-${String(part).padStart(2, '0')}.wav`;
  const key = `clips/${safeUser(owner.email)}/${epId}/${name}`;
  await env.CLIPS.put(key, bytes, { httpMetadata: { contentType: 'audio/wav' } });
  // Parts stay hidden ('part-' names) and "unchecked" until the voice check has run on them.
  await env.DB.prepare(
    `INSERT INTO clips (key, user, episode_id, name, size, mime, created, in_r2) VALUES (?, ?, ?, ?, ?, 'audio/x-unchecked', ?, 1)
     ON CONFLICT(key) DO UPDATE SET size = excluded.size, mime = 'audio/x-unchecked', in_r2 = 1`
  ).bind(key, owner.email, epId, name, bytes.length, nowIso()).run();
  ctx.waitUntil(voiceCheck(env, key, bytes).catch(() => {}));
  return okRes('saved');
}

/**
 * Speech check for one 10 s Stick part (Workers AI Whisper). Where words are heard, that stretch
 * (plus half a second each side) is replaced with silence; if the check can't run, the whole part
 * is silenced, so a conversation is never kept by mistake.
 */
async function voiceCheck(env, key, bytes) {
  const dataLen = bytes.length - 44;
  const rate = new DataView(bytes.buffer, bytes.byteOffset).getUint32(24, true) || 8000;
  let ranges = [[0, dataLen]];
  try {
    if (!env.AI) throw new Error('no AI binding');
    const r = await env.AI.run('@cf/openai/whisper-large-v3-turbo', {
      audio: Buffer.from(bytes).toString('base64'), vad_filter: true
    });
    const words = (t) => String(t || '').toLowerCase().replace(/[^a-z' ]+/g, ' ').replace(/\s+/g, ' ').trim();
    if (WHISPER_NOISE.has(words(r && r.text))) ranges = [];
    else if (Array.isArray(r.segments) && r.segments.length) {
      ranges = r.segments.filter((g) => !WHISPER_NOISE.has(words(g.text))).map((g) => [
        Math.max(0, Math.floor((Number(g.start) - 0.5) * rate) * 2),
        Math.min(dataLen, Math.ceil((Number(g.end) + 0.5) * rate) * 2)
      ]).filter(([a, b]) => b > a && !isNaN(a) && !isNaN(b));
      if (!ranges.length && words(r.text)) ranges = [[0, dataLen]];
    }
  } catch (e) {
    ranges = [[0, dataLen]];
  }
  if (ranges.length) {
    const out = bytes.slice();
    for (const [a, b] of ranges) out.fill(0, 44 + a, 44 + b);
    await env.CLIPS.put(key, out, { httpMetadata: { contentType: 'audio/wav' } });
  }
  await env.DB.prepare("UPDATE clips SET mime = 'audio/wav' WHERE key = ?").bind(key).run();
  return ranges.length > 0;
}

/* ---- Stick self-update: newest build from the GitHub "stick" release.
   Reads BarkStick.json (written by .github/workflows/stick.yml) from the release download link,
   which is not rate-limited like api.github.com is from Cloudflare's shared addresses.
   Falls back to the release notes ("Version N sha256 HEX size S"), and keeps the last good answer. */
const STICK_FW_BASE = 'https://github.com/jrehagen1-sudo/bark-listener/releases/download/stick/';
const STICK_RELEASE_API = 'https://api.github.com/repos/jrehagen1-sudo/bark-listener/releases/tags/stick';

// The build also puts its firmware in fw/, which is deployed with the website, so an update doesn't
// depend on GitHub's file server (it refused downloads for hours in Dec 2026). GitHub is the fallback.
async function siteFirmware(env, name) {
  try {
    const r = await env.ASSETS.fetch(new Request('https://assets.local/fw/' + name));
    return r.ok ? r : null;
  } catch (e) { return null; }
}

async function stickFirmwareInfo(env) {
  const own = await siteFirmware(env, 'BarkStick.json');
  if (own) {
    const j = await own.json().catch(() => null);
    if (j && j.v > 0 && /^[0-9a-f]{64}$/.test(j.sha || '') && j.size > 0) return { v: +j.v, sha: j.sha, size: +j.size, own: true };
  }
  let fw = {};
  try { fw = JSON.parse(await getMeta(env, 'stick_fw', '{}')); } catch (e) {}
  if (fw.at && fw.v && Date.now() - fw.at < 5 * 60000) return fw;
  let found = null;
  try {
    const r = await fetch(STICK_FW_BASE + 'BarkStick.json', { headers: { 'user-agent': 'barkmeter-worker' } });
    if (r.ok) {
      const j = await r.json();
      if (j && j.v > 0 && /^[0-9a-f]{64}$/.test(j.sha || '') && j.size > 0) found = { v: +j.v, sha: j.sha, size: +j.size, url: STICK_FW_BASE + 'BarkStick.bin' };
    }
  } catch (e) {}
  if (!found) {
    try {
      const r = await fetch(STICK_RELEASE_API, { headers: { 'user-agent': 'barkmeter-worker', accept: 'application/vnd.github+json' } });
      if (r.ok) {
        const j = await r.json();
        const m = /Version (\d+) sha256 ([0-9a-f]{64}) size (\d+)/.exec(j.body || '');
        if (m) found = { v: +m[1], sha: m[2], size: +m[3], url: STICK_FW_BASE + 'BarkStick.bin' };
      }
    } catch (e) {}
  }
  if (found && (!fw.v || found.v >= fw.v)) fw = found;   // a failed lookup keeps the last good answer
  fw.at = Date.now();
  await setMeta(env, 'stick_fw', JSON.stringify(fw));
  return fw;
}

async function stickFirmwareFile(env) {
  const fw = await stickFirmwareInfo(env);
  if (!fw.url && !fw.own) return new Response('No firmware', { status: 404 });
  const r = fw.own ? await siteFirmware(env, 'BarkStick.bin') : await fetch(fw.url, { headers: { 'user-agent': 'barkmeter-worker' } });
  if (!r || !r.ok) return new Response('Firmware download failed', { status: 502 });
  const bytes = new Uint8Array(await r.arrayBuffer());
  if (bytes.length !== fw.size) return new Response('Firmware size mismatch', { status: 502 });
  return new Response(bytes, { headers: { 'content-type': 'application/octet-stream', 'content-length': String(bytes.length) } });
}

/** "part-<clip>-NN.wav" -> { clip, n } */
function stickPart(name) {
  const m = /^part-(.+)-(\d{2})\.wav$/.exec(name);
  return m ? { clip: m[1], n: parseInt(m[2], 10) } : null;
}

/**
 * One Stick recording ended. Drops its quiet tail (parts after the last one with barking), then keeps
 * per episode only first.wav (the first 5 minutes of barking) and last.wav (the latest 5 minutes of
 * barking not already in first.wav), like the phone app.
 */
async function finishStickRecording(env, owner, code, map, clip, parts, loud, bark, peak) {
  const epId = map.ep;
  const sel = () => env.DB.prepare(
    `SELECT key, user, name, mime FROM clips WHERE episode_id = ? AND in_r2 = 1 AND name LIKE 'part-%' ORDER BY name`
  ).bind(epId).all().then((r) => r.results);
  const mine = (rows) => rows.filter((r) => { const p = stickPart(r.name); return p && p.clip === clip; });

  // Wait (up to ~20 s) for the voice check on this recording's parts; silence any still unchecked.
  let rows = mine(await sel());
  for (let i = 0; i < 10 && rows.some((r) => r.mime === 'audio/x-unchecked'); i++) {
    await new Promise((res) => setTimeout(res, 2000));
    rows = mine(await sel());
  }
  for (const r of rows.filter((x) => x.mime === 'audio/x-unchecked')) {
    const obj = await env.CLIPS.get(r.key);
    if (obj) { const b = new Uint8Array(await obj.arrayBuffer()); b.fill(0, 44); await env.CLIPS.put(r.key, b); }
    await env.DB.prepare("UPDATE clips SET mime = 'audio/wav' WHERE key = ?").bind(r.key).run();
  }

  // Quiet tail: parts after the last part with barking (needs the Stick's per-part loudness list).
  let lastLoud = parts - 1;
  if (loud && loud.length) {
    lastLoud = 0;
    loud.forEach((v, i) => { if (v > 0) lastLoud = i; });
  }
  const drop = rows.filter((r) => stickPart(r.name).n > lastLoud);
  rows = rows.filter((r) => stickPart(r.name).n <= lastLoud);
  await deleteClipRows(env, drop);

  // Episode times and totals.
  const lastBark = (Number(map.rec) || Date.now()) + (lastLoud + 1) * STICK_SEG_SEC * 1000;
  const ep = await env.DB.prepare('SELECT start, end, bark_seconds, peak_db FROM episodes WHERE id = ?').bind(epId).first();
  if (ep) {
    const start = Date.parse(ep.start);
    const end = Math.max(start + 1000, lastBark);
    const durMin = (end - start) / 60000;
    const barkSec = (Number(ep.bark_seconds) || 0) + bark;
    const pk = Math.max(Number(ep.peak_db) || -100, isNaN(peak) ? -100 : peak);
    const sustainedMin = Number((await settingsFor(env, owner)).sustainedMinutes) || 5;
    await env.DB.prepare(
      `UPDATE episodes SET end = ?, duration_min = ?, bark_seconds = ?, density = ?, peak_db = ?, sustained = ?, updated = ?, dirty = 1 WHERE id = ?`
    ).bind(new Date(end).toISOString(), round(durMin, 2), round(barkSec, 1), round(Math.min(100, barkSec / (durMin * 60) * 100), 1),
      round(pk, 1), durMin >= sustainedMin ? 1 : 0, Date.now(), epId).run();
  }
  const stKey = 'stickkeep:' + epId;
  let st = { first: 0, done: [], lastBark: 0 };
  try { st = Object.assign(st, JSON.parse(await getMeta(env, stKey, '{}'))); } catch (e) {}
  if (!st.done.includes(clip)) st.done.push(clip);
  st.lastBark = Math.max(st.lastBark, lastBark);
  let last = {};
  try { last = JSON.parse(await getMeta(env, 'stickep:' + code, '{}')); } catch (e) {}
  if (last.id === epId) await setMeta(env, 'stickep:' + code, JSON.stringify({ id: epId, lastBark: st.lastBark }));

  // first.wav: fill up to 5 minutes; those parts are then deleted.
  const user = owner.email;
  const take = rows.slice(0, Math.max(0, STICK_KEEP_PARTS - st.first));
  if (take.length) {
    await writeWav(env, user, epId, 'first.wav', take, true);
    await deleteClipRows(env, take);
    st.first += take.length;
  }
  // last.wav: the latest 5 minutes of barking parts from finished recordings (kept as parts until the episode closes).
  const pool = (await sel()).filter((r) => { const p = stickPart(r.name); return p && st.done.includes(p.clip); });
  const order = (r) => { const p = stickPart(r.name); return st.done.indexOf(p.clip) * 100 + p.n; };
  pool.sort((a, b) => order(a) - order(b));
  const extra = pool.length - STICK_KEEP_PARTS;
  if (extra > 0) await deleteClipRows(env, pool.splice(0, extra));
  if (pool.length) await writeWav(env, user, epId, 'last.wav', pool, false);
  await setMeta(env, stKey, JSON.stringify(st));
  await env.DB.prepare(
    `UPDATE episodes SET clip_count = (SELECT COUNT(*) FROM clips WHERE episode_id = ? AND in_r2 = 1 AND name NOT LIKE 'part-%') WHERE id = ?`
  ).bind(epId, epId).run();
}

/** Writes parts (in order) as one WAV: appended to an existing file when [append], else replacing it. */
async function writeWav(env, user, epId, name, rows, append) {
  const outKey = `clips/${safeUser(user)}/${epId}/${name}`;
  const chunks = [];
  let fmt = null;
  if (append) {
    const prev = await env.CLIPS.get(outKey);
    if (prev) { const b = new Uint8Array(await prev.arrayBuffer()); fmt = b.slice(0, 44); chunks.push(b.subarray(44)); }
  }
  for (const r of rows) {
    const obj = await env.CLIPS.get(r.key);
    if (!obj) continue;
    const b = new Uint8Array(await obj.arrayBuffer());
    if (b.length <= 44) continue;
    if (!fmt) fmt = b.slice(0, 44);
    chunks.push(b.subarray(44));
  }
  if (!fmt) return;
  const dataLen = chunks.reduce((a, c) => a + c.length, 0);
  const out = new Uint8Array(44 + dataLen);
  out.set(fmt, 0);
  const dv = new DataView(out.buffer);
  dv.setUint32(4, 36 + dataLen, true);
  dv.setUint32(40, dataLen, true);
  let off = 44;
  chunks.forEach((c) => { out.set(c, off); off += c.length; });
  await env.CLIPS.put(outKey, out, { httpMetadata: { contentType: 'audio/wav' } });
  await env.DB.prepare(
    `INSERT INTO clips (key, user, episode_id, name, size, mime, created, in_r2) VALUES (?, ?, ?, ?, ?, 'audio/wav', ?, 1)
     ON CONFLICT(key) DO UPDATE SET size = excluded.size, in_r2 = 1, drive_id = NULL, tries = 0`
  ).bind(outKey, user, epId, name, out.length, nowIso()).run();
}

async function deleteClipRows(env, rows) {
  if (!rows.length) return;
  await env.CLIPS.delete(rows.map((r) => r.key));
  await env.DB.batch(rows.map((r) => env.DB.prepare('DELETE FROM clips WHERE key = ?').bind(r.key)));
}

// Cron backup: recordings whose "end" never arrived (Stick lost power or Wi-Fi) are finished once their
// newest part is 10 min old, and finished episodes drop their leftover last.wav source parts.
async function mergeStaleStickParts(env) {
  const old = new Date(Date.now() - 10 * 60000).toISOString();
  const rows = (await env.DB.prepare(
    `SELECT episode_id, user, name, MAX(created) AS newest FROM clips WHERE in_r2 = 1 AND name LIKE 'part-%'
     GROUP BY episode_id, substr(name, 1, length(name) - 7) HAVING newest < ? LIMIT 5`
  ).bind(old).all()).results;
  for (const r of rows) {
    const p = stickPart(r.name);
    if (!p) continue;
    let st = { done: [] };
    try { st = Object.assign(st, JSON.parse(await getMeta(env, 'stickkeep:' + r.episode_id, '{}'))); } catch (e) {}
    if (st.done.includes(p.clip)) {
      // Episode over (no barking for 10 min): last.wav is final, drop its source parts.
      if (Date.now() - (Number(st.lastBark) || 0) > 10 * 60000) {
        const parts = (await env.DB.prepare(`SELECT key, name FROM clips WHERE episode_id = ? AND name LIKE 'part-%'`).bind(r.episode_id).all()).results
          .filter((x) => { const q = stickPart(x.name); return q && st.done.includes(q.clip); });
        await deleteClipRows(env, parts);
      }
      continue;
    }
    const code = (/^Estick-([0-9A-F]{6})-/.exec(r.episode_id) || [])[1] || '';
    let map = null;
    try { map = JSON.parse(await getMeta(env, `stickclip:${code}:${p.clip}`, 'null')); } catch (e) {}
    if (!map) map = { ep: r.episode_id, rec: Date.parse(r.newest) - 300000 };
    const n = (await env.DB.prepare(`SELECT COUNT(*) AS n FROM clips WHERE episode_id = ? AND name LIKE ?`)
      .bind(r.episode_id, `part-${p.clip}-%`).first()).n;
    try { await finishStickRecording(env, { email: r.user, role: 'tester' }, code, map, p.clip, n, null, 0, NaN); } catch (e) {}
  }
}

async function listSticks(env, me) {
  const q = me.role === 'owner'
    ? env.DB.prepare('SELECT code, user, name, created, last_seen FROM sticks WHERE user IS NOT NULL ORDER BY created')
    : env.DB.prepare('SELECT code, user, name, created, last_seen FROM sticks WHERE user = ? ORDER BY created').bind(me.email);
  return (await q.all()).results;
}

async function claimStick(env, me, b) {
  const code = String(b.code || '').toUpperCase().replace(/[^0-9A-F]/g, '');
  if (code.length !== 6) return errRes('Enter the 6-character code shown on the Stick (letters A-F and numbers).');
  const row = await env.DB.prepare('SELECT code, user FROM sticks WHERE code = ?').bind(code).first();
  if (!row) return errRes('No Stick with that code has checked in yet. Make sure it is on Wi-Fi, then try again in a minute.');
  if (row.user && row.user !== me.email) return errRes('That Stick is linked to another account.');
  await env.DB.prepare('UPDATE sticks SET user = ? WHERE code = ?').bind(me.email, code).run();
  return okRes({ code });
}

async function unlinkStick(env, me, b) {
  const code = String(b.code || '').toUpperCase();
  const row = await env.DB.prepare('SELECT user, session_id FROM sticks WHERE code = ?').bind(code).first();
  if (!row || (row.user !== me.email && me.role !== 'owner')) return errRes('Not found.', 404);
  if (row.session_id && row.user) await touchSession(env, { email: row.user }, row.session_id, true);
  // Deleting the row lets the Stick register again (with its key) on its next check-in.
  await env.DB.prepare('DELETE FROM sticks WHERE code = ?').bind(code).run();
  return okRes(true);
}

/* ================================================================ Google sign-in */

const GOOGLE_AUTH = 'https://accounts.google.com/o/oauth2/v2/auth';
const GOOGLE_TOKEN = 'https://oauth2.googleapis.com/token';
const G_COOKIE = 'bm_g';

const googleRedirectUri = (url) => url.origin + '/auth/google/callback';
const backWithError = (url, msg) => new Response(null, {
  status: 302,
  headers: { location: url.origin + '/#gerr=' + encodeURIComponent(msg), 'set-cookie': `${G_COOKIE}=; Path=/auth; Max-Age=0; HttpOnly; Secure; SameSite=Lax` }
});

async function getGoogleAllow(env) {
  try { const a = JSON.parse(await getMeta(env, 'google_allow', '[]')); return Array.isArray(a) ? a : []; } catch (e) { return []; }
}

function googleStart(req, env, url) {
  if (!env.GOOGLE_CLIENT_ID || !env.GOOGLE_CLIENT_SECRET) {
    return backWithError(url, 'Google sign-in is not set up yet (add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in Cloudflare).');
  }
  const state = randomHex(16), nonce = randomHex(16);
  const q = new URLSearchParams({
    client_id: env.GOOGLE_CLIENT_ID, redirect_uri: googleRedirectUri(url), response_type: 'code',
    scope: 'openid email profile', state, nonce, prompt: 'select_account'
  });
  return new Response(null, {
    status: 302,
    headers: {
      location: GOOGLE_AUTH + '?' + q.toString(),
      'set-cookie': `${G_COOKIE}=${state}.${nonce}; Path=/auth; Max-Age=600; HttpOnly; Secure; SameSite=Lax`
    }
  });
}

function decodeJwtPayload(jwt) {
  const seg = String(jwt || '').split('.')[1] || '';
  const b64 = seg.replace(/-/g, '+').replace(/_/g, '/') + '==='.slice((seg.length + 3) % 4);
  const bin = atob(b64);
  return JSON.parse(new TextDecoder().decode(Uint8Array.from(bin, (c) => c.charCodeAt(0))));
}

async function googleCallback(req, env, url) {
  if (url.searchParams.get('error')) return backWithError(url, 'Google sign-in was cancelled.');
  const [state, nonce] = getCookie(req, G_COOKIE).split('.');
  if (!state || !safeEqual(state, url.searchParams.get('state'))) {
    return backWithError(url, 'Sign-in expired. Please try again.');
  }
  const code = url.searchParams.get('code');
  if (!code) return backWithError(url, 'Google did not send a sign-in code. Please try again.');

  // The ID token comes straight from Google over HTTPS, so its claims can be read without checking the signature.
  const res = await fetch(GOOGLE_TOKEN, {
    method: 'POST',
    headers: { 'content-type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({
      code, client_id: env.GOOGLE_CLIENT_ID, client_secret: env.GOOGLE_CLIENT_SECRET,
      redirect_uri: googleRedirectUri(url), grant_type: 'authorization_code'
    })
  });
  const tok = await res.json().catch(() => ({}));
  if (!res.ok || !tok.id_token) return backWithError(url, 'Google sign-in failed (' + (tok.error || 'HTTP ' + res.status) + ').');
  let c;
  try { c = decodeJwtPayload(tok.id_token); } catch (e) { return backWithError(url, 'Google sign-in failed (bad token).'); }
  if (c.aud !== env.GOOGLE_CLIENT_ID || !['https://accounts.google.com', 'accounts.google.com'].includes(c.iss)
      || !(c.exp * 1000 > Date.now()) || !safeEqual(c.nonce, nonce)) {
    return backWithError(url, 'Google sign-in failed (token check).');
  }
  if (!c.email || c.email_verified !== true) return backWithError(url, 'Your Google email address is not verified.');

  const email = normEmail(c.email);
  let u = await env.DB.prepare('SELECT email, active FROM users WHERE email = ?').bind(email).first();
  if (!u) {
    const allow = await getGoogleAllow(env);
    if (!allow.includes(email)) return backWithError(url, email + ' is not on the tester list yet. Tap "Request to be an alpha tester" below.');
    const count = (await env.DB.prepare('SELECT COUNT(*) AS n FROM users').first()).n;
    if (count === 0) return backWithError(url, 'Create the owner account first.');
    if (count >= MAX_TESTERS) return backWithError(url, 'The tester list is full.');
    const now = nowIso();
    const name = String(c.name || c.given_name || email.split('@')[0]).trim().slice(0, 60);
    await env.DB.prepare(
      `INSERT INTO users (email, name, role, active, created, last_login, pass, updated, dirty) VALUES (?, ?, 'tester', 1, ?, ?, NULL, ?, 1)`
    ).bind(email, name, now, now, Date.now()).run();
  } else {
    if (!u.active) return backWithError(url, 'This account is turned off. Contact the Bark Meter owner.');
    await env.DB.prepare('UPDATE users SET last_login = ?, updated = ?, dirty = 1 WHERE email = ?').bind(nowIso(), Date.now(), email).run();
  }
  const h = new Headers(await newSessionCookie(env, email));
  h.append('set-cookie', `${G_COOKIE}=; Path=/auth; Max-Age=0; HttpOnly; Secure; SameSite=Lax`);
  h.set('location', url.origin + '/');
  return new Response(null, { status: 302, headers: h });
}

/* ================================================================ API */

async function handleApi(req, env, ctx, url) {
  const p = url.pathname;
  const method = req.method;
  let body = {};
  if (method === 'POST') {
    try { body = JSON.parse((await req.text()) || '{}'); } catch (e) { return errRes('Bad request', 400); }
  }

  if (p === '/api/signup' && method === 'POST') return signup(env, body);
  if (p === '/api/login' && method === 'POST') return login(env, body);
  if (p === '/api/logout' && method === 'POST') {
    const tok = getCookie(req, 'bm_s');
    if (tok) await env.DB.prepare('DELETE FROM auth_sessions WHERE token_hash = ?').bind(await sha256hex(tok)).run();
    return okRes(true, { 'set-cookie': 'bm_s=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax' });
  }
  if (p === '/api/rpc' && method === 'GET') return Response.redirect(url.origin + '/', 302); // listener's dashboard link
  if (p === '/api/device/claim' && method === 'POST') return claimDevice(env, body);
  if (p === '/api/public-config' && method === 'GET') return okRes({ turnstileSiteKey: env.TURNSTILE_SITE_KEY || '' });
  if (p === '/api/tester-request' && method === 'POST') return testerRequest(req, env, ctx, body);

  const me = await currentUser(req, env);
  if (p === '/api/rpc' && method === 'POST') {
    if (!me) return errRes('Signed out. Open ' + url.origin + ' and sign in again.');
    return rpc(env, me, body);
  }
  if (!me) return errRes('Please sign in.', 401);
  const isOwner = me.role === 'owner';

  if (p === '/api/me') return okRes(me);
  if (p === '/api/device/code' && method === 'POST') return okRes(await newDeviceCode(env, me));
  if (p === '/api/sticks' && method === 'GET') return okRes(await listSticks(env, me));
  if (p === '/api/stick/claim' && method === 'POST') return claimStick(env, me, body);
  if (p === '/api/stick/unlink' && method === 'POST') return unlinkStick(env, me, body);
  if (p === '/api/password' && method === 'POST') {
    // Signed-in users can set the password for email sign-in (the backup to Google).
    if (!/^[0-9a-f]{64}$/.test(String(body.pass || ''))) return errRes('Password problem. Reload the page and try again.');
    await env.DB.prepare('UPDATE users SET pass = ? WHERE email = ?').bind(await passHash(me.email, body.pass), me.email).run();
    return okRes(true);
  }
  if (p === '/api/episodes' && method === 'GET') {
    const who = isOwner && url.searchParams.get('user') ? normEmail(url.searchParams.get('user')) : me.email;
    const eps = (await env.DB.prepare('SELECT * FROM episodes WHERE user = ? ORDER BY start DESC LIMIT 400').bind(who).all()).results;
    const clips = (await env.DB.prepare("SELECT key, episode_id, name, size FROM clips WHERE user = ? AND in_r2 = 1 AND name NOT LIKE 'part-%' ORDER BY name").bind(who).all()).results;
    return okRes({ user: who, episodes: eps.map(epToObj), clips });
  }
  if (p === '/api/clip' && method === 'GET') return serveClip(req, env, me, url.searchParams.get('key'));
  if (p === '/api/dashboard' && method === 'GET') {
    // Testers only ever get their own data; the owner can pick any account.
    const target = await dashboardTarget(env, me, url.searchParams.get('user'));
    if (!target) return errRes('No such account.', 404);
    return okRes(await dashboardData(env, me, target));
  }
  if (p === '/api/settings' && method === 'POST') {
    const target = await dashboardTarget(env, me, body.user);
    if (!target) return errRes('No such account.', 404);
    return okRes(await saveSettingsFor(env, target, body.settings));
  }
  if (p === '/api/feedback' && method === 'GET') {
    const q = isOwner
      ? env.DB.prepare('SELECT * FROM feedback ORDER BY created DESC LIMIT 300')
      : env.DB.prepare('SELECT * FROM feedback WHERE user = ? ORDER BY created DESC LIMIT 100').bind(me.email);
    return okRes((await q.all()).results.map(fbToObj));
  }
  if (p === '/api/feedback' && method === 'POST') {
    const msg = String(body.message || '').trim().slice(0, 4000);
    if (!msg) return errRes('Write a message first.');
    const kind = ['Bug', 'Feature idea', 'Question', 'Other'].includes(body.kind) ? body.kind : 'Other';
    const id = 'F' + Date.now().toString(36) + '-' + randomHex(2);
    await env.DB.prepare(
      `INSERT INTO feedback (id, user, created, kind, message, page, status, reply, updated, dirty) VALUES (?, ?, ?, ?, ?, ?, 'New', '', ?, 1)`
    ).bind(id, me.email, nowIso(), kind, msg, String(body.page || '').slice(0, 60), Date.now()).run();
    return okRes({ id });
  }

  if (!isOwner) return errRes('Owner only.', 403);
  if (p === '/api/admin' && method === 'GET') {
    const users = (await env.DB.prepare('SELECT email, name, role, active, created, last_login FROM users ORDER BY created').all()).results;
    const c = await env.DB.prepare(
      `SELECT (SELECT COUNT(*) FROM episodes) AS episodes, (SELECT COUNT(*) FROM clips WHERE in_r2 = 1) AS clips,
              (SELECT COUNT(*) FROM clips WHERE drive_id IS NULL AND in_r2 = 1) AS clips_waiting,
              (SELECT COUNT(*) FROM episodes WHERE dirty = 1) + (SELECT COUNT(*) FROM listen_sessions WHERE dirty = 1)
              + (SELECT COUNT(*) FROM feedback WHERE dirty = 1) + (SELECT COUNT(*) FROM users WHERE dirty = 1) AS rows_waiting`
    ).first();
    let sync = {};
    try { sync = JSON.parse(await getMeta(env, 'sync_status', '{}')); } catch (e) {}
    return okRes({
      users, counts: c, sync, googleAllow: await getGoogleAllow(env),
      secrets: { url: !!env.APPS_SCRIPT_URL, key: !!env.APPS_SCRIPT_KEY, google: !!(env.GOOGLE_CLIENT_ID && env.GOOGLE_CLIENT_SECRET) }
    });
  }
  if (p === '/api/admin/google-allow' && method === 'POST') {
    const list = [...new Set(String(body.emails || '').split(/[\s,;]+/).map(normEmail).filter(Boolean))];
    const bad = list.filter((e) => !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(e) || e.length > 120);
    if (bad.length) return errRes('Not a valid email: ' + bad.join(', '));
    if (list.length > 200) return errRes('Too many emails (200 max).');
    await setMeta(env, 'google_allow', JSON.stringify(list));
    return okRes(list);
  }
  if (p === '/api/admin/user' && method === 'POST') {
    const email = normEmail(body.email);
    await env.DB.prepare(`UPDATE users SET active = ?, updated = ?, dirty = 1 WHERE email = ? AND role != 'owner'`)
      .bind(body.active ? 1 : 0, Date.now(), email).run();
    if (!body.active) await env.DB.prepare('DELETE FROM auth_sessions WHERE email = ?').bind(email).run();
    return okRes(true);
  }
  if (p === '/api/admin/feedback' && method === 'POST') {
    await env.DB.prepare('UPDATE feedback SET status = ?, reply = ?, updated = ?, dirty = 1 WHERE id = ?')
      .bind(String(body.status || 'New').slice(0, 30), String(body.reply || '').slice(0, 4000), Date.now(), String(body.id)).run();
    return okRes(true);
  }
  if (p === '/api/admin/sync' && method === 'POST') {
    if (!GOOGLE_SYNC) return errRes('Google Sheets sync is turned off.');
    return okRes(await runSync(env));
  }
  if (p === '/api/admin/reset' && method === 'POST') {
    if (body.confirm !== 'ERASE') return errRes('Type ERASE to confirm.');
    return okRes(await eraseAllData(env));
  }
  if (p === '/api/admin/mail-test' && method === 'POST') {
    const err = await sendMail(env, me.email, 'BarkMeter mail test from Cloudflare', 'If you can read this, tester emails work.');
    return err ? errRes('Mail test failed: ' + err) : okRes(true);
  }
  if (p === '/api/admin/requests' && method === 'GET') {
    const rows = (await env.DB.prepare('SELECT * FROM tester_requests ORDER BY created DESC LIMIT 300').all()).results;
    return okRes({ requests: rows, mail: !!(env.MAIL_URL && env.MAIL_KEY), turnstile: !!(env.TURNSTILE_SITE_KEY && env.TURNSTILE_SECRET) });
  }
  if (p === '/api/admin/request' && method === 'POST') return decideRequest(req, env, ctx, body);
  return errRes('Not found', 404);
}

async function dashboardTarget(env, me, user) {
  const email = normEmail(user);
  if (me.role !== 'owner' || !email || email === me.email) return me;
  return await env.DB.prepare('SELECT email, name, role FROM users WHERE email = ?').bind(email).first();
}

// Same shape as the Apps Script getDashboardData, so the shared report code works unchanged.
async function dashboardData(env, me, target) {
  const [eps, ses, clips] = await env.DB.batch([
    env.DB.prepare('SELECT * FROM episodes WHERE user = ? ORDER BY start').bind(target.email),
    env.DB.prepare('SELECT * FROM listen_sessions WHERE user = ? ORDER BY started').bind(target.email),
    env.DB.prepare("SELECT key, episode_id, name FROM clips WHERE user = ? AND in_r2 = 1 AND name NOT LIKE 'part-%' ORDER BY name").bind(target.email)
  ]);
  const byEp = {};
  clips.results.forEach((c) => { (byEp[c.episode_id] = byEp[c.episode_id] || []).push(c.key); });
  const out = {
    user: { email: target.email, name: target.name || '', role: target.role },
    episodes: eps.results.map((r) => Object.assign(epToObj(r), { clipsUrl: '', clipKeys: byEp[r.id] || [], clipCount: (byEp[r.id] || []).length })),
    sessions: ses.results.map((r) => ({ id: r.id, device: r.device || '', start: r.started || '', lastBeat: r.last_beat || '', stopped: r.stopped || '', status: r.status || '' })),
    settings: await settingsFor(env, target),
    generated: nowIso()
  };
  if (me.role === 'owner') {
    out.accounts = (await env.DB.prepare(`SELECT email, name, role FROM users ORDER BY (role = 'owner') DESC, name`).all()).results;
  }
  return out;
}

async function serveClip(req, env, me, key) {
  const row = await env.DB.prepare('SELECT user, mime FROM clips WHERE key = ?').bind(String(key || '')).first();
  if (!row || (row.user !== me.email && me.role !== 'owner')) return new Response('Not found', { status: 404 });
  const obj = await env.CLIPS.get(key, { range: req.headers });
  if (!obj) return new Response('Not found', { status: 404 });
  const h = new Headers();
  obj.writeHttpMetadata(h);
  h.set('etag', obj.httpEtag);
  h.set('accept-ranges', 'bytes');
  h.set('content-type', row.mime || 'audio/mpeg');
  h.set('cache-control', 'private, max-age=3600');
  if (obj.range && req.headers.has('range')) {
    const r = obj.range;
    const off = r.suffix !== undefined ? obj.size - r.suffix : (r.offset || 0);
    const len = r.suffix !== undefined ? r.suffix : (r.length !== undefined ? r.length : obj.size - off);
    h.set('content-range', `bytes ${off}-${off + len - 1}/${obj.size}`);
    h.set('content-length', String(len));
    return new Response(obj.body, { status: 206, headers: h });
  }
  h.set('content-length', String(obj.size));
  return new Response(obj.body, { headers: h });
}

/* ================================================================ listener RPC
 * Same request/reply format as the Apps Script doPost, so the Listener page works unchanged. */

async function rpc(env, me, req) {
  try {
    let out;
    switch (req.action) {
      case 'settings': out = await settingsFor(env, me); break;
      case 'saveSettings': out = await saveSettingsFor(env, me, req.settings); break;
      case 'start': out = await startSession(env, me, req.device); break;
      case 'heartbeat': out = await touchSession(env, me, req.sessionId, false); break;
      case 'stop': out = await touchSession(env, me, req.sessionId, true); break;
      case 'episode': out = await logEpisode(env, me, req.episode); break;
      case 'clip': out = await saveClip(env, me, req.episodeId, req.fileName, req.data, req.mimeType); break;
      case 'ping': out = 'pong'; break;
      default: throw new Error('Unknown action: ' + req.action);
    }
    return okRes(out);
  } catch (e) {
    return errRes(String(e && e.message || e));
  }
}

function mergeSettings(base, s) {
  const out = Object.assign({}, base);
  Object.keys(DEFAULT_SETTINGS).forEach((k) => {
    if (s && s[k] !== undefined && s[k] !== null && s[k] !== '') {
      out[k] = typeof DEFAULT_SETTINGS[k] === 'number' ? Number(s[k]) : String(s[k]);
    }
  });
  return out;
}
async function ownerSettings(env) {
  let saved = {};
  try { saved = JSON.parse(await getMeta(env, 'settings', '{}')); } catch (e) {}
  return mergeSettings(DEFAULT_SETTINGS, saved);
}
async function settingsFor(env, me) {
  const base = await ownerSettings(env);
  if (me.role === 'owner') return base;
  let mine = {};
  try { mine = JSON.parse(await getMeta(env, 'settings:' + me.email, '{}')); } catch (e) {}
  return mergeSettings(base, mine);
}
async function saveSettingsFor(env, me, s) {
  if (me.role === 'owner') {
    const merged = mergeSettings(await ownerSettings(env), s);
    await env.DB.batch([setMetaStmt(env, 'settings', JSON.stringify(merged)), setMetaStmt(env, 'settings_dirty', '1')]);
    return merged;
  }
  const merged = mergeSettings(await settingsFor(env, me), s);
  await setMeta(env, 'settings:' + me.email, JSON.stringify(merged));
  return merged;
}

async function startSession(env, me, device) {
  const t = tzParts(new Date());
  const id = 'S' + t.year + t.month + t.day + '-' + t.hour + t.minute + t.second + '-' + Math.random().toString(36).slice(2, 5);
  const now = nowIso();
  await env.DB.prepare(
    `INSERT INTO listen_sessions (id, user, device, started, last_beat, stopped, status, updated, dirty) VALUES (?, ?, ?, ?, ?, '', 'Running', ?, 1)`
  ).bind(id, me.email, String(device || 'Listener').slice(0, 60), now, now, Date.now()).run();
  return { sessionId: id, settings: await settingsFor(env, me) };
}

async function touchSession(env, me, id, stop) {
  const now = nowIso();
  const q = stop
    ? env.DB.prepare(`UPDATE listen_sessions SET last_beat = ?, stopped = ?, status = 'Stopped', updated = ?, dirty = 1 WHERE id = ? AND user = ?`).bind(now, now, Date.now(), String(id), me.email)
    : env.DB.prepare(`UPDATE listen_sessions SET last_beat = ?, updated = ?, dirty = 1 WHERE id = ? AND user = ?`).bind(now, Date.now(), String(id), me.email);
  await q.run();
  return true;
}

async function logEpisode(env, me, ep) {
  if (!ep || !/^E[\w-]+$/.test(String(ep.id))) throw new Error('Missing episode');
  if (await env.DB.prepare('SELECT 1 FROM episodes WHERE id = ?').bind(ep.id).first()) return { duplicate: true };
  const start = new Date(ep.start), end = new Date(ep.end);
  if (isNaN(start) || isNaN(end)) throw new Error('Bad episode times');
  const durMin = Math.max(0, (end - start) / 60000);
  const barkSec = Number(ep.barkSeconds) || 0;
  const density = durMin > 0 ? Math.min(100, (barkSec / (durMin * 60)) * 100) : 100;

  // Bark session: reuse the tag of the latest earlier burst if it ended within sessionGapMinutes.
  const gapMs = (Number((await settingsFor(env, me)).sessionGapMinutes) || 30) * 60000;
  const prev = await env.DB.prepare(
    'SELECT end, bark_session FROM episodes WHERE user = ? AND start <= ? ORDER BY end DESC LIMIT 1'
  ).bind(me.email, start.toISOString()).first();
  let tag;
  if (prev && prev.bark_session && start - new Date(prev.end) <= gapMs) tag = prev.bark_session;
  else { const t = tzParts(start); tag = `BS ${t.year}-${t.month}-${t.day} ${t.hour}:${t.minute}`; }

  await env.DB.prepare(
    `INSERT INTO episodes (id, user, start, end, duration_min, bark_seconds, density, peak_conf, avg_conf, peak_db,
       sustained, clips_url, clip_count, device, session_id, notes, bark_session, updated, dirty)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 0, ?, ?, '', ?, ?, 1)`
  ).bind(ep.id, me.email, start.toISOString(), end.toISOString(), round(durMin, 2), barkSec, round(density, 1),
    round(ep.peakConf, 3), round(ep.avgConf, 3), round(ep.peakDb, 1), ep.sustained ? 1 : 0,
    String(ep.device || '').slice(0, 60), String(ep.sessionId || ''), tag, Date.now()).run();
  return { logged: true, barkSession: tag };
}

async function saveClip(env, me, episodeId, fileName, data, mimeType) {
  if (!/^E[\w-]+$/.test(String(episodeId))) throw new Error('Bad episode id');
  const bytes = Buffer.from(String(data || ''), 'base64');
  if (!bytes.length) throw new Error('Empty clip');
  if (bytes.length > 25 * 1024 * 1024) throw new Error('Clip too large');
  const name = safeName(fileName);
  const type = /^audio\//.test(String(mimeType)) ? String(mimeType).split(';')[0] : 'audio/mpeg';
  const key = `clips/${safeUser(me.email)}/${episodeId}/${name}`;
  await env.CLIPS.put(key, bytes, { httpMetadata: { contentType: type } });
  await env.DB.prepare(
    `INSERT INTO clips (key, user, episode_id, name, size, mime, created, in_r2) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
     ON CONFLICT(key) DO UPDATE SET size = excluded.size, in_r2 = 1`
  ).bind(key, me.email, episodeId, name, bytes.length, type, nowIso()).run();
  return 'saved';
}

/* ================================================================ row <-> object
 * Objects use the same field names as the Apps Script sync code. */

const epToObj = (r) => ({
  id: r.id, user: r.user, start: r.start, end: r.end, durationMin: r.duration_min, barkSeconds: r.bark_seconds,
  density: r.density, peakConf: r.peak_conf, avgConf: r.avg_conf, peakDb: r.peak_db, sustained: !!r.sustained,
  clipsUrl: r.clips_url || '', clipCount: r.clip_count || 0, device: r.device || '', sessionId: r.session_id || '',
  notes: r.notes || '', barkSession: r.bark_session || '', updated: r.updated, evidence: r.evidence || ''
});
const sesToObj = (r) => ({
  id: r.id, user: r.user, device: r.device || '', started: r.started || '', lastBeat: r.last_beat || '',
  stopped: r.stopped || '', status: r.status || '', updated: r.updated
});
const fbToObj = (r) => ({
  id: r.id, user: r.user, created: r.created, kind: r.kind, message: r.message, page: r.page || '',
  status: r.status || '', reply: r.reply || '', updated: r.updated
});
const userToObj = (r) => ({
  email: r.email, name: r.name, role: r.role, active: !!r.active, created: r.created || '',
  lastLogin: r.last_login || '', updated: r.updated
});
const num = (v) => (v === '' || v === null || v === undefined || isNaN(Number(v))) ? 0 : Number(v);
const str = (v) => (v === null || v === undefined) ? '' : String(v);

function upsertEpisode(env, o) {
  return env.DB.prepare(
    `INSERT INTO episodes (id, user, start, end, duration_min, bark_seconds, density, peak_conf, avg_conf, peak_db,
       sustained, clips_url, clip_count, device, session_id, notes, bark_session, updated, dirty)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
     ON CONFLICT(id) DO UPDATE SET user = excluded.user, start = excluded.start, end = excluded.end,
       duration_min = excluded.duration_min, bark_seconds = excluded.bark_seconds, density = excluded.density,
       peak_conf = excluded.peak_conf, avg_conf = excluded.avg_conf, peak_db = excluded.peak_db,
       sustained = excluded.sustained, clips_url = excluded.clips_url, clip_count = excluded.clip_count,
       device = excluded.device, session_id = excluded.session_id, notes = excluded.notes,
       bark_session = excluded.bark_session, updated = excluded.updated, dirty = 0
     WHERE excluded.updated > episodes.updated`
  ).bind(str(o.id), str(o.user), str(o.start), str(o.end), num(o.durationMin), num(o.barkSeconds), num(o.density),
    num(o.peakConf), num(o.avgConf), num(o.peakDb), o.sustained ? 1 : 0, str(o.clipsUrl), num(o.clipCount),
    str(o.device), str(o.sessionId), str(o.notes), str(o.barkSession), num(o.updated));
}
function upsertSession(env, o) {
  return env.DB.prepare(
    `INSERT INTO listen_sessions (id, user, device, started, last_beat, stopped, status, updated, dirty)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
     ON CONFLICT(id) DO UPDATE SET user = excluded.user, device = excluded.device, started = excluded.started,
       last_beat = excluded.last_beat, stopped = excluded.stopped, status = excluded.status,
       updated = excluded.updated, dirty = 0
     WHERE excluded.updated > listen_sessions.updated`
  ).bind(str(o.id), str(o.user), str(o.device), str(o.started), str(o.lastBeat), str(o.stopped), str(o.status), num(o.updated));
}
function upsertFeedback(env, o) {
  return env.DB.prepare(
    `INSERT INTO feedback (id, user, created, kind, message, page, status, reply, updated, dirty)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
     ON CONFLICT(id) DO UPDATE SET status = excluded.status, reply = excluded.reply, kind = excluded.kind,
       message = excluded.message, updated = excluded.updated, dirty = 0
     WHERE excluded.updated > feedback.updated`
  ).bind(str(o.id), normEmail(o.user), str(o.created), str(o.kind), str(o.message), str(o.page), str(o.status), str(o.reply), num(o.updated));
}
function updateUserFromSheet(env, o) {
  // Accounts are only created on Cloudflare. From the Sheet: name, and turning testers on/off.
  return env.DB.prepare(
    `UPDATE users SET name = ?, active = CASE WHEN role = 'owner' THEN 1 ELSE ? END, updated = ?, dirty = 0
     WHERE email = ? AND updated < ?`
  ).bind(str(o.name).slice(0, 60) || 'Tester', o.active ? 1 : 0, num(o.updated), normEmail(o.email), num(o.updated));
}

/* ================================================================ alpha tester requests
 * Anyone can ask to be a tester. Cloudflare adds the visitor's approximate location (from the IP
 * address) to every request, so the owner can spot sign-ups from outside the US. Approving adds the
 * email to the Google sign-in list and emails the tester from barkmeterapp@gmail.com. */

const APPROVAL_DAYS = 7;
const SITE = 'https://app.barkmeter.com';

async function sendMail(env, to, subject, body) {
  if (!env.MAIL_URL || !env.MAIL_KEY) return 'MAIL_URL or MAIL_KEY is missing';
  try {
    const res = await fetch(env.MAIL_URL, {
      method: 'POST', redirect: 'follow',
      headers: { 'Content-Type': 'text/plain;charset=utf-8' },
      body: JSON.stringify({ key: env.MAIL_KEY, to, subject, body })
    });
    const text = await res.text();
    let j = null;
    try { j = JSON.parse(text); } catch (e) {}
    if (j && j.ok) return '';
    if (j) return 'mail script said: ' + j.error;
    const t = text.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 160);
    return 'mail script reply was not JSON (HTTP ' + res.status + '): ' + t;
  } catch (e) { return 'could not reach the mail script: ' + (e && e.message || e); }
}

async function testerRequest(req, env, ctx, b) {
  const email = normEmail(b.email);
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email) || email.length > 120) return errRes('Enter a valid email address.');
  const ip = req.headers.get('cf-connecting-ip') || '';
  if (env.TURNSTILE_SECRET) {
    const r = await fetch('https://challenges.cloudflare.com/turnstile/v0/siteverify', {
      method: 'POST', body: new URLSearchParams({ secret: env.TURNSTILE_SECRET, response: String(b.token || ''), remoteip: ip })
    });
    const j = await r.json().catch(() => ({}));
    if (!j.success) return errRes('Complete the "Verify you are human" check, then try again.');
  }
  const dayAgo = new Date(Date.now() - 86400000).toISOString();
  const recent = (await env.DB.prepare('SELECT COUNT(*) AS n FROM tester_requests WHERE ip = ? AND created > ?').bind(ip, dayAgo).first()).n;
  if (recent >= 5) return errRes('Too many requests from your connection today. Try again tomorrow.');

  if ((await getGoogleAllow(env)).includes(email) || await env.DB.prepare('SELECT 1 FROM users WHERE email = ?').bind(email).first()) {
    return okRes({ status: 'approved' });
  }
  if (await env.DB.prepare(`SELECT 1 FROM tester_requests WHERE email = ? AND status = 'pending'`).bind(email).first()) {
    return okRes({ status: 'pending' });
  }
  const pending = (await env.DB.prepare(`SELECT COUNT(*) AS n FROM tester_requests WHERE status = 'pending'`).first()).n;
  if (pending >= 500) return errRes('The waiting list is full right now. Try again later.');

  const cf = req.cf || {};
  const loc = { country: String(cf.country || ''), region: String(cf.region || cf.regionCode || ''), city: String(cf.city || '') };
  await env.DB.prepare(
    `INSERT INTO tester_requests (id, email, created, ip, country, region, city, status, decided) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', '')`
  ).bind('R' + Date.now().toString(36) + '-' + randomHex(2), email, nowIso(), ip, loc.country, loc.region, loc.city).run();

  ctx.waitUntil((async () => {
    await sendMail(env, email, 'BarkMeter alpha tester request received',
      `Thanks for asking to test BarkMeter.\n\nApprovals usually take up to ${APPROVAL_DAYS} days. We'll email you at this address when you're approved, ` +
      `and then you can sign in with Google at ${SITE}.\n\nIf you didn't ask for this, you can ignore this email.\n\nBarkMeter`);
    const owner = await env.DB.prepare(`SELECT email FROM users WHERE role = 'owner' LIMIT 1`).first();
    if (owner) {
      const where = [loc.city, loc.region, loc.country].filter(Boolean).join(', ') || 'unknown location';
      await sendMail(env, owner.email, 'New BarkMeter tester request' + (loc.country && loc.country !== 'US' ? ' (outside US)' : ''),
        `${email} asked to be an alpha tester.\nLocation: ${where}\n\nApprove or deny it on the Admin tab: ${SITE}`);
    }
  })());
  return okRes({ status: 'received', days: APPROVAL_DAYS });
}

async function decideRequest(req, env, ctx, b) {
  const r = await env.DB.prepare('SELECT * FROM tester_requests WHERE id = ?').bind(String(b.id || '')).first();
  if (!r) return errRes('Request not found.', 404);
  const action = b.action;
  if (!['approve', 'deny', 'pending'].includes(action)) return errRes('Bad action.');
  if (action === 'approve') {
    const allow = await getGoogleAllow(env);
    if (!allow.includes(r.email)) {
      if (allow.length >= 200) return errRes('The approved list is full (200 max).');
      allow.push(r.email);
      await setMeta(env, 'google_allow', JSON.stringify(allow));
    }
  }
  const status = action === 'approve' ? 'approved' : action === 'deny' ? 'denied' : 'pending';
  await env.DB.prepare('UPDATE tester_requests SET status = ?, decided = ? WHERE id = ?').bind(status, action === 'pending' ? '' : nowIso(), r.id).run();
  let mailed = false, mailError = '';
  if (action === 'approve' && r.status !== 'approved') {
    mailError = await sendMail(env, r.email, "You're approved to test BarkMeter",
      `Good news: you're approved as a BarkMeter alpha tester.\n\nSign in with Google at ${SITE} using this address (${r.email}).\n` +
      `Inside you'll find the Listener, the Android app and a Feedback tab for anything that needs fixing.\n\nThanks for helping test it.\n\nBarkMeter`);
    mailed = !mailError;
  }
  return okRes({ status, mailed, mailError });
}

/* ================================================================ sync */

async function gas(env, action, payload) {
  const res = await fetch(env.APPS_SCRIPT_URL, {
    method: 'POST', redirect: 'follow',
    headers: { 'Content-Type': 'text/plain;charset=utf-8' },
    body: JSON.stringify(Object.assign({ key: env.APPS_SCRIPT_KEY, action }, payload || {}))
  });
  const text = await res.text();
  let j;
  try { j = JSON.parse(text); } catch (e) { throw new Error(`Apps Script ${action}: unexpected reply (HTTP ${res.status})`); }
  if (!j.ok) throw new Error(`Apps Script ${action}: ${j.error}`);
  return j.result;
}

/**
 * Back to day one: deletes every episode, listening session, feedback item and audio clip for all users
 * (Cloudflare D1 + R2), and asks Apps Script to clear the same rows in the Google Sheet and trash the
 * Drive clips. Accounts, approved emails, settings, linked devices and tester requests are kept.
 */
/* ================================================================ evidence pruning
 * Every burst is recorded and logged. Once a burst can no longer become part of a rule (its 24-hour
 * windows are all closed), its audio is kept only if it is evidence:
 *   run     30+ min continuous (incessant rule): keeps its first and last 5 minutes (the phone already cut the middle)
 *   sample  part of 60+ min within 24 h (intermittent rule) and the longest such burst in its 4-hour slot
 *           of the day, so a day that hits 60 keeps about 6 bursts spread from morning to night
 *   counted part of a 60-minute day but not a sample: audio deleted, log line kept
 *   short   never part of any rule: audio deleted, log line kept (hidden from the lists)
 * Episodes with no evidence value are still being counted (the live meter). */

const HOUR_MS = 3600000;
const SLOT_HOURS = 4;
const SETTLE_MS = 2 * HOUR_MS;   // allowance for an episode that is still running when its window closes

/** Pure: decides evidence for pending episodes. eps sorted by start; each { id, s, e, min, evidence, hasClip, slot }.
 *  Returns { id: evidence } for episodes that are final now. */
export function classifyEvidence(eps, now, st) {
  const incLim = Number(st.incessantMinutes) || 30;
  const intLim = Number(st.intermittentMinutes) || 60;
  const winMs = (Number(st.windowHours) || 24) * HOUR_MS;
  const qual = new Array(eps.length).fill(false);
  for (let i = 0; i < eps.length; i++) {
    let sum = 0, j = i;
    for (; j < eps.length && eps[j].s < eps[i].s + winMs; j++) sum += eps[j].min;
    if (sum >= intLim) for (let k = i; k < j; k++) qual[k] = true;
  }
  const slots = new Map();
  eps.forEach((ep, i) => {
    if (!slots.has(ep.slot)) slots.set(ep.slot, []);
    slots.get(ep.slot).push(i);
  });
  const out = {};
  for (const idx of slots.values()) {
    const pend = idx.filter((i) => !eps[i].evidence);
    if (!pend.length) continue;
    const slotStart = Math.min(...idx.map((i) => eps[i].s));
    // Final only when no later burst could still change a window that touches this slot.
    if (now < slotStart + SLOT_HOURS * HOUR_MS + winMs + SETTLE_MS) continue;
    const hasRun = idx.some((i) => eps[i].min >= incLim || eps[i].evidence === 'run');
    let best = -1;
    if (!hasRun && !idx.some((i) => eps[i].evidence === 'sample')) {
      idx.forEach((i) => { if (qual[i] && eps[i].hasClip && (best < 0 || eps[i].min > eps[best].min)) best = i; });
    }
    pend.forEach((i) => {
      const ep = eps[i];
      out[ep.id] = ep.min >= incLim ? 'run' : !qual[i] ? 'short' : i === best ? 'sample' : 'counted';
    });
  }
  return out;
}

async function pruneEvidence(env) {
  const users = (await env.DB.prepare(
    "SELECT user, MIN(start) AS first FROM episodes WHERE evidence IS NULL OR evidence = '' GROUP BY user"
  ).all()).results;
  const now = Date.now();
  for (const u of users) {
    try { await pruneUser(env, u.user, u.first, now); } catch (e) { /* try again next run */ }
  }
}

async function pruneUser(env, user, first, now) {
  const role = (await env.DB.prepare('SELECT role FROM users WHERE email = ?').bind(user).first() || {}).role || '';
  const st = await settingsFor(env, { email: user, role });
  const winMs = (Number(st.windowHours) || 24) * HOUR_MS;
  const from = new Date(Date.parse(first) - winMs - SLOT_HOURS * HOUR_MS).toISOString();
  const rows = (await env.DB.prepare(
    `SELECT e.id, e.start, e.end, e.duration_min, e.evidence,
       (SELECT COUNT(*) FROM clips c WHERE c.episode_id = e.id) AS clips
     FROM episodes e WHERE e.user = ? AND e.start >= ? ORDER BY e.start`
  ).bind(user, from).all()).results;
  const eps = rows.map((r) => {
    const s = Date.parse(r.start), t = tzParts(new Date(s));
    return { id: r.id, s, e: Date.parse(r.end), min: Number(r.duration_min) || 0, evidence: r.evidence || '',
      hasClip: r.clips > 0, slot: `${t.year}-${t.month}-${t.day}/${Math.floor(Number(t.hour) / SLOT_HOURS)}` };
  }).filter((x) => isFinite(x.s));
  const decided = classifyEvidence(eps, now, st);
  const ids = Object.keys(decided);
  if (!ids.length) return;
  const drop = ids.filter((id) => decided[id] === 'short' || decided[id] === 'counted');
  for (let i = 0; i < drop.length; i += 50) {
    const part = drop.slice(i, i + 50);
    const clips = (await env.DB.prepare(
      `SELECT key FROM clips WHERE episode_id IN (${part.map(() => '?').join(',')})`
    ).bind(...part).all()).results;
    for (let j = 0; j < clips.length; j += 500) await deleteClipRows(env, clips.slice(j, j + 500));
  }
  const stmts = ids.map((id) => env.DB.prepare(
    `UPDATE episodes SET evidence = ?, clip_count = ${drop.includes(id) ? 0 : 'clip_count'} WHERE id = ?`
  ).bind(decided[id], id));
  for (let i = 0; i < stmts.length; i += 100) await env.DB.batch(stmts.slice(i, i + 100));
}

async function eraseAllData(env) {
  await ensureSchema(env);
  const out = { r2Deleted: 0, r2More: false, google: null };
  // Audio in R2 (each list returns up to 1000 keys; stop early to stay inside the request limits).
  for (let i = 0; i < 20; i++) {
    const list = await env.CLIPS.list({ limit: 1000 });
    const keys = list.objects.map((o) => o.key);
    if (keys.length) { await env.CLIPS.delete(keys); out.r2Deleted += keys.length; }
    if (!list.truncated) break;
    if (i === 19) out.r2More = true;
  }
  const counts = await env.DB.prepare(
    `SELECT (SELECT COUNT(*) FROM episodes) AS episodes, (SELECT COUNT(*) FROM clips) AS clips,
            (SELECT COUNT(*) FROM listen_sessions) AS sessions, (SELECT COUNT(*) FROM feedback) AS feedback`
  ).first();
  await env.DB.batch([
    env.DB.prepare('DELETE FROM clips'),
    env.DB.prepare('DELETE FROM episodes'),
    env.DB.prepare('DELETE FROM listen_sessions'),
    env.DB.prepare('DELETE FROM feedback'),
    env.DB.prepare('UPDATE sticks SET session_id = NULL'),
    env.DB.prepare(`DELETE FROM meta WHERE k IN ('pull_since', 'clip_since', 'sync_status')`)
  ]);
  Object.assign(out, counts);
  if (env.APPS_SCRIPT_URL && env.APPS_SCRIPT_KEY) {
    try { out.google = await gas(env, 'resetData', {}); } catch (e) { out.googleError = String(e && e.message || e); }
  }
  return out;
}

let syncRunning = false;
async function runSync(env) {
  await ensureSchema(env);
  const st = { at: new Date().toISOString(), ok: false, pushed: 0, pulled: 0, clipsUp: 0, clipsDown: 0 };
  if (syncRunning) { st.error = 'A sync is already running.'; return st; }
  syncRunning = true;
  try {
    if (!env.APPS_SCRIPT_URL || !env.APPS_SCRIPT_KEY) throw new Error('Add the APPS_SCRIPT_URL and APPS_SCRIPT_KEY secrets in Cloudflare.');
    const owner = await env.DB.prepare(`SELECT email FROM users WHERE role = 'owner' LIMIT 1`).first();
    if (!owner) throw new Error('Create the owner account first.');
    const ownerEmail = owner.email;

    await pushRows(env, ownerEmail, st);
    await pullRows(env, ownerEmail, st);
    await clipsUp(env, ownerEmail, st);
    await clipsDown(env, ownerEmail, st);
    st.ok = true;
  } catch (e) {
    st.error = String(e && e.message || e);
  } finally {
    syncRunning = false;
    st.ms = Date.now() - Date.parse(st.at);
    try { await setMeta(env, 'sync_status', JSON.stringify(st)); } catch (e) {}
  }
  return st;
}

// 1. Cloudflare → Sheet: every row changed here since the last push.
async function pushRows(env, ownerEmail, st) {
  const lim = ROWS_PER_PUSH;
  const [eps, ses, fb, us] = await env.DB.batch([
    env.DB.prepare('SELECT * FROM episodes WHERE dirty = 1 LIMIT ?').bind(lim),
    env.DB.prepare('SELECT * FROM listen_sessions WHERE dirty = 1 LIMIT ?').bind(lim),
    env.DB.prepare('SELECT * FROM feedback WHERE dirty = 1 LIMIT ?').bind(lim),
    env.DB.prepare('SELECT * FROM users WHERE dirty = 1 LIMIT ?').bind(lim)
  ]);
  const rows = {
    episodes: eps.results.map(epToObj), sessions: ses.results.map(sesToObj),
    feedback: fb.results.map(fbToObj), users: us.results.map(userToObj)
  };
  const settingsDirty = (await getMeta(env, 'settings_dirty')) === '1';
  const total = rows.episodes.length + rows.sessions.length + rows.feedback.length + rows.users.length;
  if (!total && !settingsDirty) return;

  const payload = { ownerEmail, rows };
  if (settingsDirty) payload.settings = await ownerSettings(env);
  await gas(env, 'syncPush', payload);

  // Clear the flag only if the row didn't change again while we were pushing.
  const clear = [];
  rows.episodes.forEach((o) => clear.push(env.DB.prepare('UPDATE episodes SET dirty = 0 WHERE id = ? AND updated = ?').bind(o.id, o.updated)));
  rows.sessions.forEach((o) => clear.push(env.DB.prepare('UPDATE listen_sessions SET dirty = 0 WHERE id = ? AND updated = ?').bind(o.id, o.updated)));
  rows.feedback.forEach((o) => clear.push(env.DB.prepare('UPDATE feedback SET dirty = 0 WHERE id = ? AND updated = ?').bind(o.id, o.updated)));
  rows.users.forEach((o) => clear.push(env.DB.prepare('UPDATE users SET dirty = 0 WHERE email = ? AND updated = ?').bind(o.email, o.updated)));
  if (settingsDirty) clear.push(setMetaStmt(env, 'settings_dirty', '0'));
  if (clear.length) await env.DB.batch(clear);
  st.pushed = total;
}

// 2. Sheet → Cloudflare: rows added or edited in the Sheet (including the GitHub demo's rows).
async function pullRows(env, ownerEmail, st) {
  const since = Number(await getMeta(env, 'pull_since', '0')) || 0;
  const r = await gas(env, 'syncPull', { since, ownerEmail });
  const stmts = [];
  let n = 0;
  const users = new Set((await env.DB.prepare('SELECT email FROM users').all()).results.map((u) => u.email));
  (r.rows.episodes || []).forEach((o) => { if (o.id && o.user) stmts.push(upsertEpisode(env, o)); });
  (r.rows.sessions || []).forEach((o) => { if (o.id && o.user) stmts.push(upsertSession(env, o)); });
  (r.rows.feedback || []).forEach((o) => { if (o.id && users.has(normEmail(o.user))) stmts.push(upsertFeedback(env, o)); });
  (r.rows.users || []).forEach((o) => { if (o.email) stmts.push(updateUserFromSheet(env, o)); });
  n = stmts.length;
  if (r.settings && (await getMeta(env, 'settings_dirty')) !== '1') {
    stmts.push(setMetaStmt(env, 'settings', JSON.stringify(mergeSettings(DEFAULT_SETTINGS, r.settings))));
  }
  stmts.push(setMetaStmt(env, 'pull_since', r.now));
  for (let i = 0; i < stmts.length; i += 50) await env.DB.batch(stmts.slice(i, i + 50));
  st.pulled = n;
}

// 3. Clips saved on Cloudflare (R2) → Google Drive.
async function clipsUp(env, ownerEmail, st) {
  const rows = (await env.DB.prepare(
    `SELECT * FROM clips WHERE drive_id IS NULL AND in_r2 = 1 AND tries < 6 AND name NOT LIKE 'part-%' ORDER BY created LIMIT ?`
  ).bind(CLIPS_PER_RUN).all()).results;
  for (const c of rows) {
    try {
      const obj = await env.CLIPS.get(c.key);
      if (!obj) { await env.DB.prepare('UPDATE clips SET in_r2 = 0 WHERE key = ?').bind(c.key).run(); continue; }
      const data = Buffer.from(await obj.arrayBuffer()).toString('base64');
      const res = await gas(env, 'syncClipUp', {
        user: c.user, owner: c.user === ownerEmail, episodeId: c.episode_id, name: c.name, mime: c.mime, data
      });
      await env.DB.prepare('UPDATE clips SET drive_id = ? WHERE key = ?').bind(res.fileId, c.key).run();
      st.clipsUp++;
    } catch (e) {
      await env.DB.prepare('UPDATE clips SET tries = tries + 1 WHERE key = ?').bind(c.key).run();
      st.clipError = String(e.message || e);
    }
  }
}

// 4. Clips saved in Google Drive (e.g. by the GitHub demo) → Cloudflare R2.
async function clipsDown(env, ownerEmail, st) {
  const since = Number(await getMeta(env, 'clip_since', '0')) || CLIP_SYNC_START;
  const list = await gas(env, 'syncClipList', { since: since - 3600000 });
  const known = new Set((await env.DB.prepare('SELECT drive_id FROM clips WHERE drive_id IS NOT NULL').all()).results.map((r) => r.drive_id));
  const users = new Set((await env.DB.prepare('SELECT email FROM users').all()).results.map((u) => u.email));
  const todo = (list.files || []).filter((f) => {
    if (known.has(f.id)) return false;
    f.owner = f.user === '' ? ownerEmail : normEmail(f.user);
    return users.has(f.owner) && /^E[\w-]+$/.test(String(f.episodeId));
  });
  for (const f of todo.slice(0, CLIPS_PER_RUN)) {
    const name = safeName(f.name);
    const key = `clips/${safeUser(f.owner)}/${f.episodeId}/${name}`;
    const existing = await env.DB.prepare('SELECT key FROM clips WHERE key = ?').bind(key).first();
    if (!existing) {
      const g = await gas(env, 'syncClipGet', { fileId: f.id });
      const bytes = Buffer.from(g.data, 'base64');
      const type = String(g.mime || f.mime || 'audio/mpeg').split(';')[0];
      await env.CLIPS.put(key, bytes, { httpMetadata: { contentType: type } });
      await env.DB.prepare(
        `INSERT INTO clips (key, user, episode_id, name, size, mime, created, drive_id, in_r2) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)`
      ).bind(key, f.owner, f.episodeId, name, bytes.length, type, str(f.created) || nowIso(), f.id).run();
      st.clipsDown++;
    } else {
      await env.DB.prepare('UPDATE clips SET drive_id = ? WHERE key = ?').bind(f.id, key).run();
    }
  }
  if (todo.length <= CLIPS_PER_RUN) await setMeta(env, 'clip_since', list.now);
  st.clipsDriveWaiting = Math.max(0, todo.length - CLIPS_PER_RUN);
}
