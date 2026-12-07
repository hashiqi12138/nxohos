/**
 * nx2ohos Diagnostic Relay — Optional Opt-In Cloudflare Worker + R2 (P2)
 *
 * Privacy & Policy:
 *   - Strictly user-initiated (the app NEVER auto-uploads in the background).
 *   - Enforces max upload size (24 MB) and short TTL via R2 lifecycle rules (recommended 14 days).
 *   - Endpoints match `pack_server.py`:
 *       POST /report        -> stores .nxreport.zip in R2, returns { ok: true, code: "D-XXXX", bytes }
 *       GET  /report/D-XXXX -> streams the .nxreport.zip for `python scripts/nxreport.py fetch D-XXXX`
 *       GET  /health        -> 200 OK
 */

const MAX_BYTES = 24 * 1024 * 1024;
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

function jsonResp(status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json; charset=utf-8' },
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === 'GET' && url.pathname === '/health') {
      return jsonResp(200, { ok: true, service: 'nx2ohos-diag-relay' });
    }

    if (request.method === 'POST' && url.pathname === '/report') {
      const len = Number(request.headers.get('content-length') || '0');
      if (len > MAX_BYTES) {
        return jsonResp(413, { ok: false, error: 'bundle exceeds 24 MB limit' });
      }
      const buf = await request.arrayBuffer();
      if (buf.byteLength === 0 || buf.byteLength > MAX_BYTES) {
        return jsonResp(400, { ok: false, error: 'invalid bundle size' });
      }
      const code = makeCode();
      const key = `reports/${code}.nxreport.zip`;
      await env.DIAG_BUCKET.put(key, buf, {
        httpMetadata: { contentType: 'application/zip' },
        customMetadata: {
          title: (request.headers.get('x-nx-title') || '').slice(0, 32),
          category: (request.headers.get('x-nx-category') || '').slice(0, 64),
          uploadedAt: new Date().toISOString(),
        },
      });
      return jsonResp(200, { ok: true, code, bytes: buf.byteLength });
    }

    if (request.method === 'GET' && url.pathname.startsWith('/report/')) {
      const code = url.pathname.slice('/report/'.length).toUpperCase();
      if (!/^D-[A-Z0-9]{4}$/.test(code)) {
        return jsonResp(400, { ok: false, error: 'invalid code format' });
      }
      const obj = await env.DIAG_BUCKET.get(`reports/${code}.nxreport.zip`);
      if (!obj) {
        return jsonResp(404, { ok: false, error: 'report not found or expired' });
      }
      return new Response(obj.body, {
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
