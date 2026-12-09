/**
 * nx2ohos Diagnostic Relay — Optional Opt-In Cloudflare Worker + R2 / KV (P2)
 *
 * Privacy & Policy:
 *   - Strictly user-initiated (the app NEVER auto-uploads in the background).
 *   - Enforces max upload size (24 MB) and 14-day TTL (KV expirationTtl or R2 lifecycle rules).
 *   - Endpoints match `pack_server.py`:
 *       POST /report        -> stores .nxreport.zip in R2 or KV, returns { ok: true, code: "D-XXXX", bytes }
 *       GET  /report/D-XXXX -> streams the .nxreport.zip for `python scripts/nxreport.py fetch D-XXXX`
 *       GET  /reports       -> lists stored reports (requires Authorization: Bearer <ADMIN_TOKEN>)
 *       GET  /health        -> 200 OK
 */

const MAX_BYTES = 24 * 1024 * 1024;
const KV_TTL_SECONDS = 14 * 24 * 60 * 60;
const ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';

function makeCode() {
  const bytes = new Uint8Array(4);
  crypto.getRandomValues(bytes);
  let s = 'D-';
  for (let i = 0; i < 4; i++) {
    s += ALPHABET[bytes[i] % ALPHABET.length];
  }
  return s;
}

function safeDecode(s) {
  if (!s) return '';
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
}

function bearerToken(request) {
  const auth = request.headers.get('authorization') || '';
  if (!auth.toLowerCase().startsWith('bearer ')) return '';
  return auth.slice(7).trim();
}

function jsonResp(status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json; charset=utf-8' },
  });
}

async function keyExists(env, key) {
  if (env.DIAG_BUCKET) return (await env.DIAG_BUCKET.head(key)) !== null;
  if (env.DIAG_KV) {
    const res = await env.DIAG_KV.getWithMetadata(key, { type: 'arrayBuffer' });
    return res && res.value !== null;
  }
  return false;
}

async function putReport(env, key, buf, meta) {
  if (env.DIAG_BUCKET) {
    await env.DIAG_BUCKET.put(key, buf, {
      httpMetadata: { contentType: 'application/zip' },
      customMetadata: meta,
    });
    return;
  }
  await env.DIAG_KV.put(key, buf, {
    expirationTtl: KV_TTL_SECONDS,
    metadata: { ...meta, bytes: buf.byteLength },
  });
}

async function getReport(env, key) {
  if (env.DIAG_BUCKET) {
    const obj = await env.DIAG_BUCKET.get(key);
    return obj ? obj.body : null;
  }
  return await env.DIAG_KV.get(key, { type: 'stream' });
}

async function listReports(env, limit, cursor) {
  if (env.DIAG_BUCKET) {
    const listed = await env.DIAG_BUCKET.list({
      prefix: 'reports/',
      limit,
      cursor,
      include: ['customMetadata'],
    });
    const items = listed.objects.map((obj) => {
      const meta = obj.customMetadata || {};
      const name = obj.key.slice('reports/'.length);
      const code = name.endsWith('.nxreport.zip') ? name.slice(0, -'.nxreport.zip'.length) : name;
      return {
        code,
        key: obj.key,
        bytes: obj.size,
        uploadedAt: meta.uploadedAt || obj.uploaded,
        title: meta.title || '',
        category: meta.category || '',
      };
    });
    return {
      items,
      truncated: listed.truncated,
      cursor: listed.truncated ? listed.cursor : null,
    };
  }
  const listed = await env.DIAG_KV.list({ prefix: 'reports/', limit, cursor });
  const items = listed.keys.map((k) => {
    const meta = k.metadata || {};
    const name = k.name.slice('reports/'.length);
    const code = name.endsWith('.nxreport.zip') ? name.slice(0, -'.nxreport.zip'.length) : name;
    return {
      code,
      key: k.name,
      bytes: meta.bytes || 0,
      uploadedAt: meta.uploadedAt || '',
      title: meta.title || '',
      category: meta.category || '',
    };
  });
  return {
    items,
    truncated: !listed.list_complete,
    cursor: listed.list_complete ? null : listed.cursor,
  };
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const storage = env.DIAG_BUCKET ? 'r2' : env.DIAG_KV ? 'kv' : 'none';

    if (request.method === 'GET' && url.pathname === '/health') {
      return jsonResp(200, { ok: true, service: 'nx2ohos-diag-relay', storage });
    }

    if (storage === 'none') {
      return jsonResp(503, { ok: false, error: 'no storage binding configured (DIAG_BUCKET or DIAG_KV)' });
    }

    if (request.method === 'POST' && url.pathname === '/report') {
      if (env.UPLOAD_TOKEN && request.headers.get('x-nx-token') !== env.UPLOAD_TOKEN) {
        return jsonResp(401, { ok: false, error: 'unauthorized' });
      }
      const len = Number(request.headers.get('content-length') || '0');
      if (len > MAX_BYTES) {
        return jsonResp(413, { ok: false, error: 'bundle exceeds 24 MB limit' });
      }
      const buf = await request.arrayBuffer();
      if (buf.byteLength === 0 || buf.byteLength > MAX_BYTES) {
        return jsonResp(400, { ok: false, error: 'invalid bundle size' });
      }
      let code = '';
      let key = '';
      for (let attempt = 0; attempt < 5; attempt++) {
        code = makeCode();
        key = `reports/${code}.nxreport.zip`;
        if (!(await keyExists(env, key))) break;
      }
      const meta = {
        title: (request.headers.get('x-nx-title') || '').slice(0, 32),
        category: safeDecode(request.headers.get('x-nx-category') || '').slice(0, 64),
        uploadedAt: new Date().toISOString(),
      };
      await putReport(env, key, buf, meta);
      return jsonResp(200, { ok: true, code, bytes: buf.byteLength });
    }

    if (request.method === 'GET' && url.pathname === '/reports') {
      if (!env.ADMIN_TOKEN) {
        return jsonResp(503, { ok: false, error: 'ADMIN_TOKEN not configured' });
      }
      if (bearerToken(request) !== env.ADMIN_TOKEN) {
        return jsonResp(401, { ok: false, error: 'unauthorized' });
      }
      const cursor = url.searchParams.get('cursor') || undefined;
      const limit = Math.min(100, Math.max(1, Number(url.searchParams.get('limit') || '50')));
      const res = await listReports(env, limit, cursor);
      return jsonResp(200, { ok: true, ...res });
    }

    if (request.method === 'GET' && url.pathname.startsWith('/report/')) {
      const code = url.pathname.slice('/report/'.length).toUpperCase();
      if (!/^D-[A-Z0-9]{4}$/.test(code)) {
        return jsonResp(400, { ok: false, error: 'invalid code format' });
      }
      const body = await getReport(env, `reports/${code}.nxreport.zip`);
      if (!body) {
        return jsonResp(404, { ok: false, error: 'report not found or expired' });
      }
      return new Response(body, {
        status: 200,
        headers: {
          'Content-Type': 'application/zip',
          'Content-Disposition': `attachment; filename="${code}.nxreport.zip"`,
        },
      });
    }

    return jsonResp(404, { ok: false, error: 'not found' });
  },
};
