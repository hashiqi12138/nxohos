#!/usr/bin/env python3
"""Generate the nx2ohos compatibility list page.

What the page answers: what this project can run, how well, and what it looks like. Two kinds of fact go
into it, and they are never mixed:

  measured here   docs/gallery/gallery.json - a run on this device: the pictures, the frame rate, the SDK
                  and shader chain the run logged, and when it was verified. Only these are "Verified".
  profile facts   dm/games/<title id>/game.tsv and README.md - the constants a title needs, the modules it
                  loads, the build it was brought up on, and which platforms its notes mention. A profile
                  is what the engine knows, not proof that anything runs.

A title with a profile and no measured run is listed as "Profile only": the honest state for most of the
338 profiles. The README wording is never parsed for a rating - it is quoted, so a reader can judge it.

Usage:
  python tools/gen_game_list.py                    # write docs/list/index.html
  python tools/gen_game_list.py --check            # exit 1 if the committed page is stale (for CI)
  python tools/gen_game_list.py --out <path>
  python tools/gen_game_list.py --json <path>      # the same data as JSON, for anything else to consume
"""
import argparse
import html
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent                              # the outer monorepo (tools/ sits at its root)
NESTED = ROOT / 'nx2ohos' / 'nxnative'
PROFILES = NESTED / 'dm' / 'games'
GALLERY = ROOT / 'docs' / 'gallery' / 'gallery.json'
OUT = ROOT / 'docs' / 'list' / 'index.html'

# Tiers, best first: the sort order of the status column and the legend both come from here.
TIERS = [
    ('Verified', '在这台设备上跑起来过：有画面、有帧率、有日志'),
    ('Profile only', '引擎有它的配置（常量、模块、构建），但这台机器上还没跑过'),
]

TITLE_ID = re.compile(r'0[14]00[0-9A-Fa-f]{12}')


def read_tsv(path):
    """One game.tsv: a dict of key -> list of values (build and shader_versions repeat)."""
    rows = {}
    if not path.is_file():
        return rows
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        c = line.split('\t')
        if len(c) < 2:
            continue
        rows.setdefault(c[0].strip(), []).append(c[1].strip())
    return rows


def one(rows, key, default=''):
    v = rows.get(key)
    return v[0] if v else default


def as_int(rows, key, default=0):
    try:
        return int(one(rows, key), 0)
    except (TypeError, ValueError):
        return default


def gib(n):
    return f'{n / (1 << 30):.2f}'


def opening_paragraph(readme_text):
    """The README's first prose paragraph: what the title is, and how far the notes say it got."""
    body = re.sub(r'^#\s.*\n+', '', readme_text, count=1)
    for block in re.split(r'\n\s*\n', body):
        b = block.strip()
        if not b or b.startswith(('#', '|', '-', '>', '```')):
            continue
        return re.sub(r'\s+', ' ', b)
    return ''


def platforms_in(text):
    """Which platforms the notes name. A mention is not a test, so the page shows them as "notes mention"."""
    out = []
    for name, pat in (('Mac', r'\bMac\b'), ('iPhone', r'\biPhone\b'), ('iPad', r'\biPad\b')):
        if re.search(pat, text):
            out.append(name)
    return out


def scan_profiles():
    out = {}
    if not PROFILES.is_dir():
        return out
    for d in sorted(PROFILES.iterdir()):
        if not d.is_dir() or not TITLE_ID.fullmatch(d.name):
            continue
        rows = read_tsv(d / 'game.tsv')
        if not rows:
            continue
        readme = ''
        rp = d / 'README.md'
        if rp.is_file():
            readme = rp.read_text(encoding='utf-8', errors='replace')
        tid = d.name.upper()
        out[tid] = {
            'id': tid,
            'name': one(rows, 'name') or tid,
            'switch2': tid.startswith('0400'),
            'modules': one(rows, 'modules'),
            'build': one(rows, 'build'),
            'depth_mode': one(rows, 'depth_mode'),
            'mem_reserve': as_int(rows, 'mem_reserve'),
            'mem_alias': as_int(rows, 'mem_alias'),
            'app_pool': as_int(rows, 'app_pool'),
            'has_patches': (d / 'patches.py').is_file(),
            'has_readme': bool(readme),
            'platforms': platforms_in(readme),
            'summary': opening_paragraph(readme),
        }
    return out


def load_gallery():
    if not GALLERY.is_file():
        return {}
    data = json.loads(GALLERY.read_text(encoding='utf-8'))
    return {e['title_id'].upper(): e for e in data.get('entries', [])}


def build_entries():
    profiles = scan_profiles()
    gallery = load_gallery()
    entries = []

    # A verified run first, whether or not its profile still exists: a measured picture never disappears.
    for tid, g in gallery.items():
        p = profiles.pop(tid, None) or {}
        entries.append({
            'id': tid,
            'name': g.get('title') or p.get('name') or tid,
            'switch2': p.get('switch2', g.get('console') == 'Switch 2'),
            'tier': 'Verified',
            'verified_on': g.get('verified_on', ''),
            'run': g,
            'profile': p or None,
        })

    for tid, p in profiles.items():
        entries.append({
            'id': tid, 'name': p['name'], 'switch2': p['switch2'],
            'tier': 'Profile only', 'verified_on': '', 'run': None, 'profile': p,
        })

    rank = {name: i for i, (name, _) in enumerate(TIERS)}
    entries.sort(key=lambda e: (rank.get(e['tier'], 99), not e['switch2'], e['name'].lower()))
    return entries


def esc(s):
    return html.escape(str(s), quote=True)


def row_of(e):
    g, p = e['run'], e['profile']
    cons = 'Switch 2' if e['switch2'] else 'Switch 1'
    cons_cls = 's2' if e['switch2'] else 's1'

    fps = ''
    if g and g.get('fps'):
        f = g['fps']
        fps = f"{f.get('peak', '?')} fps"
        if f.get('best_frame_ms'):
            fps += f" · {f['best_frame_ms']} ms"
        if f.get('mean'):
            fps += f"<br><span class=\"sub\">均 {f['mean']} fps</span>"

    shots = ''
    if g and g.get('shots'):
        s0 = g['shots'][0]['file']
        # The page is served at <site>/list/, so the gallery is one level up: ../gallery/, not ../../,
        # which resolves above the site root and 404s (that is why no picture showed).
        src = f"../gallery/{esc(g['id'])}/{esc(s0)}"
        more = len(g['shots']) - 1
        badge = f'<span class="shot-n">{more + 1}</span>' if more > 0 else ''
        shots = (f'<a class="thumb" href="{src}" target="_blank" rel="noopener" '
                 f'title="{esc(g["shots"][0].get("caption", ""))}">'
                 f'<img src="{src}" alt="" loading="lazy">{badge}</a>')
    else:
        # A title nobody has run here has no picture, and a stock image would say it does. It gets a tile
        # instead: the name's initial over the profile's own colour, so the column still reads at a glance
        # and an empty cell still means "no run".
        initials = ''.join(w[0] for w in re.split(r'[\s:]+', e['name']) if w)[:2].upper()
        shots = f'<span class="tile" title="还没有人在这台机器上跑过">{esc(initials)}</span>'

    # The gallery column: a verified title links to its own card in the gallery (the page anchors each
    # entry by title id); a title with no run links nowhere, because there is nothing to show.
    if g:
        gal = (f'<a class="gal" href="../gallery/#{esc(e["id"])}" target="_blank" rel="noopener">'
               f'查看 <span class="gal-n">{len(g.get("shots", []))}</span> 张</a>')
    else:
        gal = '<span class="gal-none">—</span>'

    when = e['verified_on'][:16] if e['verified_on'] else '—'

    # What the run logged, falling back to what the profile declares.
    facts = []
    if g:
        for k, v in (('SDK', g.get('sdk')), ('链', g.get('shader_chain')),
                     ('AS', g.get('guest_as')), ('深度', g.get('depth_mode')),
                     ('呈现', g.get('present'))):
            if v:
                facts.append(f'<span class="kv"><b>{k}</b>{esc(v)}</span>')
    if p:
        if not g:
            for k, v in (('模块', p['modules']), ('构建', p['build']),
                         ('深度', p['depth_mode']),
                         ('内存', f"{gib(p['mem_reserve'])} GiB" if p['mem_reserve'] else '')):
                if v:
                    facts.append(f'<span class="kv"><b>{k}</b>{esc(v)}</span>')
        if p['platforms']:
            facts.append(f'<span class="kv"><b>笔记提及</b>{esc(" / ".join(p["platforms"]))}</span>')
        if p['has_patches']:
            facts.append('<span class="kv"><b>补丁</b>rewriter</span>')

    notes = []
    if g and g.get('notes'):
        notes.append(esc(g['notes']))
    if g and g.get('fps', {}).get('note'):
        notes.append(esc(g['fps']['note']))
    if not g and p and p['summary']:
        notes.append(f'<span class="quote">{esc(p["summary"][:260])}</span>')

    return f'''<tr data-tier="{esc(e["tier"])}" data-cons="{cons}" data-name="{esc(e["name"].lower())}" data-id="{esc(e["id"])}" data-plat="{esc(" ".join((p or {}).get("platforms", [])))}">
  <td class="c-game">
    <div class="gname">{esc(e["name"])}</div>
    <code class="gid">{esc(e["id"])}</code>
  </td>
  <td class="c-tier"><span class="pill t-{esc(e["tier"]).replace(" ", "-")}">{esc(e["tier"])}</span></td>
  <td class="c-cons"><span class="cons {cons_cls}">{cons}</span></td>
  <td class="c-fps">{fps or "—"}</td>
  <td class="c-when">{esc(when)}</td>
  <td class="c-shot">{shots}</td>
  <td class="c-gal">{gal}</td>
  <td class="c-notes">
    <div class="kvs">{"".join(facts)}</div>
    {f'<p class="note">{"; ".join(notes)}</p>' if notes else ""}
  </td>
</tr>'''


def render(entries):
    # No clock in the page. It is regenerated on a schedule and compared byte for byte against what is
    # committed (--check, and the Pages job), so a timestamp would make every comparison differ and the
    # page could never be "current". The date that matters is per entry: when that title was verified.
    counts = {}
    for e in entries:
        counts[e['tier']] = counts.get(e['tier'], 0) + 1
    s2 = sum(1 for e in entries if e['switch2'])
    s2_verified = sum(1 for e in entries if e['switch2'] and e['tier'] == 'Verified')
    verified = counts.get('Verified', 0)
    fpses = [e['run']['fps']['peak'] for e in entries
             if e['run'] and e['run'].get('fps', {}).get('peak')]
    best = max(fpses) if fpses else 0
    stamps = sorted((e['verified_on'] for e in entries if e['verified_on']), reverse=True)
    newest = stamps[0][:16] if stamps else '—'

    chips = ''.join(
        f'<button type="button" class="chip" data-fv="{esc(n)}">{esc(n)}<b>{counts.get(n, 0)}</b></button>'
        for n, _ in TIERS)
    legend = ''.join(
        f'<div><span class="pill t-{esc(n).replace(" ", "-")}">{esc(n)}</span>{esc(d)}</div>'
        for n, d in TIERS)
    rows = '\n'.join(row_of(e) for e in entries)

    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>nx2ohos 兼容列表</title>
<style>
:root {{
  --bg:#f6f7f9; --surface:#fff; --fg:#1a1d24; --muted:#5d6573; --line:#dfe3ea;
  --accent:#2f6fdb; --accent-soft:#e7effc;
  --good:#1f7a4d; --good-bg:#e2f4ea; --idle:#616a78; --idle-bg:#eceff3;
  --s2:#6b3fc4; --s1:#0b6e6e;
  --display:"Bricolage Grotesque",system-ui,sans-serif;
  --body:"Figtree",system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
  --mono:"JetBrains Mono",ui-monospace,Consolas,monospace;
}}
@media (prefers-color-scheme:dark) {{
  :root {{ --bg:#121419; --surface:#1a1d24; --fg:#e8eaef; --muted:#9aa2b0; --line:#2c313b;
    --accent:#7ba7f5; --accent-soft:#1d2a44; --good:#6fd6a0; --good-bg:#173226;
    --idle:#a3abb8; --idle-bg:#262a33; --s2:#c4a6ff; --s1:#6fd6d6; color-scheme:dark; }}
}}
* {{ box-sizing:border-box; }}
[hidden] {{ display:none !important; }}
body {{ margin:0; background:var(--bg); color:var(--fg); font:15px/1.5 var(--body); }}
.wrap {{ max-width:1520px; margin:0 auto; padding:30px 16px 56px; }}
h1 {{ font:700 clamp(24px,3.4vw,33px)/1.15 var(--display); margin:0 0 8px; letter-spacing:-.01em; }}
h1 span {{ color:var(--accent); }}
.lede {{ color:var(--muted); font-size:14px; margin:0; max-width:76ch; }}
.lede b {{ color:var(--fg); font-weight:600; }}
.stats {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(132px,1fr)); gap:10px; margin:20px 0 0; }}
.stat {{ background:var(--surface); border:1px solid var(--line); border-radius:10px; padding:11px 14px; }}
.stat .k {{ color:var(--muted); font-size:11px; letter-spacing:.05em; text-transform:uppercase; }}
.stat .v {{ font-size:22px; font-weight:600; font-variant-numeric:tabular-nums; line-height:1.2; }}
.stat .v small {{ font-size:12px; font-weight:400; color:var(--muted); }}
.stat.hi .v {{ color:var(--good); }}
.filters {{ position:sticky; top:0; z-index:20; display:flex; flex-wrap:wrap; gap:8px; align-items:center;
  margin:20px 0 0; padding:12px 0; background:var(--bg); border-bottom:1px solid var(--line); }}
.field {{ flex:1 1 230px; }}
.field input {{ width:100%; padding:9px 12px; border:1px solid var(--line); border-radius:9px;
  background:var(--surface); color:var(--fg); font:14px var(--body); }}
.field input:focus {{ outline:2px solid var(--accent); outline-offset:1px; }}
.chip {{ display:inline-flex; align-items:center; gap:7px; padding:7px 12px; border-radius:99px;
  border:1px solid var(--line); background:var(--surface); color:var(--fg); font:13px var(--body); cursor:pointer; }}
.chip b {{ font-variant-numeric:tabular-nums; color:var(--muted); font-weight:600; }}
.chip[aria-pressed="true"] {{ background:var(--accent-soft); border-color:var(--accent); color:var(--accent); }}
.chip[aria-pressed="true"] b {{ color:var(--accent); }}
.reset {{ padding:7px 12px; border-radius:9px; border:1px solid var(--line); background:transparent;
  color:var(--muted); font:13px var(--body); cursor:pointer; }}
.reset:hover {{ color:var(--fg); border-color:var(--fg); }}
.count {{ color:var(--muted); font-size:13px; margin-left:auto; font-variant-numeric:tabular-nums; }}
.mine {{ display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:12px 0 0; }}
.btn {{ padding:8px 14px; border-radius:9px; border:1px solid var(--line); background:var(--surface);
  color:var(--fg); font:13.5px var(--body); cursor:pointer; }}
.btn:hover {{ border-color:var(--accent); }}
.btn.primary {{ background:var(--accent); border-color:var(--accent); color:#fff; font-weight:600; }}
.btn.primary:hover {{ filter:brightness(1.08); }}
.mine-note {{ color:var(--muted); font-size:13px; }}
.mine-note b {{ color:var(--fg); }}
tr.mine td {{ background:color-mix(in srgb, var(--s2) 8%, transparent); }}
tr.mine .gname::after {{ content:" · 你有"; color:var(--s2); font-weight:600; font-size:12px; }}
.tablebox {{ margin-top:4px; overflow-x:auto; background:var(--surface); border:1px solid var(--line); border-radius:12px; }}
table {{ width:100%; border-collapse:collapse; font-size:14px; }}
th {{ text-align:left; font-size:11.5px; font-weight:600; color:var(--muted); text-transform:uppercase;
  letter-spacing:.05em; padding:11px 12px; border-bottom:1px solid var(--line); white-space:nowrap;
  background:var(--surface); position:sticky; top:0; z-index:1; }}
td {{ padding:11px 12px; border-bottom:1px solid var(--line); vertical-align:top; }}
tr:last-child td {{ border-bottom:0; }}
tbody tr:hover td {{ background:color-mix(in srgb, var(--accent) 5%, transparent); }}
.c-game {{ min-width:230px; }}
.gname {{ font-weight:600; }}
.gid {{ font:12px var(--mono); color:var(--muted); }}
.pill {{ display:inline-block; padding:2px 9px; border-radius:99px; font-size:12px; font-weight:600; white-space:nowrap; }}
.t-Verified {{ color:var(--good); background:var(--good-bg); }}
.t-Profile-only {{ color:var(--idle); background:var(--idle-bg); }}
.cons {{ font-size:12px; font-weight:600; white-space:nowrap; }}
.cons.s2 {{ color:var(--s2); }}
.cons.s1 {{ color:var(--s1); }}
.c-fps {{ font-variant-numeric:tabular-nums; white-space:nowrap; font-weight:600; }}
.c-fps .sub {{ font-weight:400; font-size:12px; color:var(--muted); }}
.c-when {{ font:12px var(--mono); color:var(--muted); white-space:nowrap; }}
.thumb {{ position:relative; display:inline-block; }}
.thumb img {{ width:132px; height:auto; border-radius:6px; border:1px solid var(--line); display:block; }}
.shot-n {{ position:absolute; right:4px; bottom:4px; min-width:18px; height:18px; padding:0 5px;
  border-radius:9px; background:#000a; color:#fff; font:600 11px/18px var(--body); text-align:center; }}
.tile {{ display:inline-grid; place-items:center; width:132px; height:74px; border-radius:6px;
  border:1px dashed var(--line); background:var(--idle-bg); color:var(--idle);
  font:600 20px var(--display); letter-spacing:.02em; }}
.gal {{ display:inline-block; padding:4px 10px; border-radius:7px; border:1px solid var(--line);
  background:var(--surface); color:var(--accent); font:12.5px var(--body); text-decoration:none; white-space:nowrap; }}
.gal:hover {{ border-color:var(--accent); background:var(--accent-soft); }}
.gal-n {{ font-variant-numeric:tabular-nums; font-weight:600; }}
.gal-none {{ color:var(--muted); }}
.kvs {{ display:flex; flex-wrap:wrap; gap:3px 14px; font:12px var(--mono); color:var(--muted); }}
.kv b {{ font-weight:600; color:var(--fg); margin-right:5px; font-family:var(--body); }}
.note {{ margin:6px 0 0; font-size:12.5px; color:var(--muted); }}
.quote {{ font-style:italic; }}
.empty {{ padding:48px 16px; text-align:center; color:var(--muted); }}
.legend {{ margin-top:20px; display:grid; gap:8px; font-size:13px; color:var(--muted); }}
.legend div {{ display:flex; gap:10px; align-items:baseline; }}
footer {{ margin-top:28px; padding-top:16px; border-top:1px solid var(--line); color:var(--muted); font-size:12.5px; }}
footer code {{ font-family:var(--mono); }}
@media (max-width:820px) {{
  /* seven columns: game, tier, console, fps, when, shot, gallery, notes - drop when/shot/notes, keep gallery */
  .c-when, .c-shot, .c-notes {{ display:none; }}
  th:nth-child(5), th:nth-child(6), th:nth-child(8) {{ display:none; }}
}}
</style>
</head>
<body>
<div class="wrap">
  <h1>nx2ohos <span>兼容列表</span></h1>
  <p class="lede">
    这个项目把 Switch 游戏以原生方式移植到 HarmonyOS。列表区分两件事：
    <b>引擎有它的配置</b>，和<b>它真的在这台设备上跑起来过</b>——只有后者算 Verified，有画面、有帧率、有日志。
    其余 300 多个 profile 是「有配置但还没跑过」，不当作能运行。
  </p>

  <div class="stats">
    <div class="stat hi"><div class="k">已验证</div><div class="v">{verified}</div></div>
    <div class="stat"><div class="k">总条目</div><div class="v">{len(entries)}</div></div>
    <div class="stat"><div class="k">Switch 2</div><div class="v">{s2} <small>/ {s2_verified} 已验证</small></div></div>
    <div class="stat"><div class="k">最高帧率</div><div class="v">{best or "—"} <small>fps</small></div></div>
    <div class="stat"><div class="k">最近验证</div><div class="v" style="font-size:13px;font-weight:400">{newest}</div></div>
  </div>

  <div class="filters">
    <div class="field"><input id="q" type="search" placeholder="搜索游戏名或 Title ID" autocomplete="off"></div>
    {chips}
    <button class="reset" id="reset" type="button">清除筛选</button>
    <span class="count" id="count"></span>
  </div>

  <div class="mine">
    <button type="button" class="btn primary" id="mine-open">看看我有哪些</button>
    <button type="button" class="btn" id="mine-clear" hidden>清除</button>
    <span class="mine-note" id="mine-note" hidden></span>
  </div>
  <div class="mine" id="mine-files" hidden>
    <input type="file" id="mine-input" webkitdirectory multiple>
  </div>

  <div class="tablebox">
    <table>
      <thead><tr>
        <th>游戏 / Title ID</th>
        <th>状态</th>
        <th>主机</th>
        <th>帧率</th>
        <th>验证时间</th>
        <th>画面</th>
        <th>画廊</th>
        <th>运行参数</th>
      </tr></thead>
      <tbody id="rows">
{rows}
      </tbody>
    </table>
    <div class="empty" id="empty" hidden>没有匹配的游戏。</div>
  </div>

  <div class="legend">{legend}</div>

  <footer>
    由 <code>tools/gen_game_list.py</code> 从 <code>dm/games/</code> 的 profile 与
    <code>docs/gallery/</code> 的实测记录生成，两者都不会被当作对方。
    验证截图与日志见 <a href="../gallery/index.html">画廊</a>。
  </footer>
</div>

<script>
const rows = [...document.querySelectorAll('#rows tr')];
const chips = [...document.querySelectorAll('.chip')];
const q = document.getElementById('q');
const countEl = document.getElementById('count');
const emptyEl = document.getElementById('empty');
const active = new Set();
const plat = new Set();

function apply() {{
  const term = q.value.trim().toLowerCase();
  let shown = 0;
  for (const tr of rows) {{
    const okTerm = !term || tr.dataset.name.includes(term) || tr.dataset.id.toLowerCase().includes(term);
    const okTier = active.size === 0 || active.has(tr.dataset.tier);
    const okPlat = plat.size === 0 || [...plat].every(p => tr.dataset.plat.split(' ').includes(p));
    const show = okTerm && okTier && okPlat;
    tr.hidden = !show;
    if (show) shown++;
  }}
  countEl.textContent = shown + ' / ' + rows.length;
  emptyEl.hidden = shown !== 0;
}}

q.addEventListener('input', apply);
for (const c of chips) {{
  c.addEventListener('click', () => {{
    const v = c.dataset.fv;
    if (active.has(v)) {{ active.delete(v); c.setAttribute('aria-pressed', 'false'); }}
    else {{ active.add(v); c.setAttribute('aria-pressed', 'true'); }}
    apply();
  }});
}}
document.getElementById('reset').addEventListener('click', () => {{
  q.value = ''; active.clear(); plat.clear();
  for (const c of chips) c.setAttribute('aria-pressed', 'false');
  apply();
}});
apply();

// ---- "看看我有哪些": read a games folder's names, in this browser only ----
// Only file and folder names are read, never a file's contents, and nothing is sent anywhere. The result
// stays in localStorage so the next visit does not ask again. A title ID in any name wins (that is exact);
// a game name is the fallback, and only for names of four characters or more, so "A" or "It" cannot match.
const MINE_KEY = 'nx2ohos.mine.v1';
const mineOpen = document.getElementById('mine-open');
const mineClear = document.getElementById('mine-clear');
const mineNote = document.getElementById('mine-note');
const ID_RE = /(0[14]00[0-9A-Fa-f]{12})/;
const byId = new Map(rows.map(r => [r.dataset.id.toUpperCase(), r]));
const byName = new Map();
for (const r of rows) {{
  const n = r.dataset.name;
  if (n.length >= 4) byName.set(n, r);
}}

function markMine(ids) {{
  for (const r of rows) r.classList.remove('mine');
  let hit = 0;
  for (const id of ids) {{
    const r = byId.get(id.toUpperCase());
    if (r) {{ r.classList.add('mine'); hit++; }}
  }}
  mineNote.hidden = false;
  mineNote.innerHTML = `从文件夹里认出 <b>${{hit}}</b> 个列表中的游戏（共读到 <b>${{ids.size}}</b> 个 Title ID）`;
  mineClear.hidden = false;
  mineOpen.textContent = '重新选择文件夹';
  apply();
}}

function loadMine() {{
  try {{
    const raw = localStorage.getItem(MINE_KEY);
    if (!raw) return false;
    const ids = new Set(JSON.parse(raw));
    if (!ids.size) return false;
    markMine(ids);
    return true;
  }} catch (e) {{ return false; }}
}}

async function walk(dir, ids, budget) {{
  for await (const [name, handle] of dir.entries()) {{
    if (budget.n++ > 200000) return;
    const m = name.match(ID_RE);
    if (m) ids.add(m[1].toUpperCase());
    else {{
      const n = name.toLowerCase().replace(/\\.(nsp|nsz|xci|xcz|nup)$/, '');
      const r = byName.get(n);
      if (r) ids.add(r.dataset.id.toUpperCase());
    }}
    if (handle.kind === 'directory') await walk(handle, ids, budget);
  }}
}}

mineOpen.addEventListener('click', async () => {{
  if (!window.showDirectoryPicker) {{
    mineNote.hidden = false;
    mineNote.textContent = '这个浏览器不支持选择文件夹（需要 Chrome / Edge）。可以改用下面的文件选择。';
    document.getElementById('mine-files').hidden = false;
    return;
  }}
  try {{
    const dir = await window.showDirectoryPicker({{ mode: 'read' }});
    mineNote.hidden = false;
    mineNote.textContent = '正在读取文件名…';
    const ids = new Set();
    await walk(dir, ids, {{ n: 0 }});
    localStorage.setItem(MINE_KEY, JSON.stringify([...ids]));
    markMine(ids);
  }} catch (e) {{
    if (e.name !== 'AbortError') {{
      mineNote.hidden = false;
      mineNote.textContent = '读取失败：' + e.message;
    }}
  }}
}});

mineClear.addEventListener('click', () => {{
  localStorage.removeItem(MINE_KEY);
  for (const r of rows) r.classList.remove('mine');
  mineNote.hidden = true;
  mineClear.hidden = true;
  mineOpen.textContent = '看看我有哪些';
  apply();
}});

// The fallback for browsers without showDirectoryPicker: a directory <input> hands over a flat file
// list, which is enough, since a title ID or a game name is all this reads.
document.getElementById('mine-input').addEventListener('change', (ev) => {{
  const ids = new Set();
  for (const f of ev.target.files) {{
    const rel = f.webkitRelativePath || f.name;
    for (const part of rel.split('/')) {{
      const m = part.match(ID_RE);
      if (m) ids.add(m[1].toUpperCase());
      else {{
        const n = part.toLowerCase().replace(/\\.(nsp|nsz|xci|xcz|nup)$/, '');
        const r = byName.get(n);
        if (r) ids.add(r.dataset.id.toUpperCase());
      }}
    }}
  }}
  localStorage.setItem(MINE_KEY, JSON.stringify([...ids]));
  markMine(ids);
}});

loadMine();
</script>
</body>
</html>
'''


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', default=str(OUT))
    ap.add_argument('--json', help='also write the data as JSON here')
    ap.add_argument('--check', action='store_true', help='exit 1 if the page would change')
    a = ap.parse_args()

    entries = build_entries()
    page = render(entries)
    out = Path(a.out)

    if a.json:
        p = Path(a.json)
        p.parent.mkdir(parents=True, exist_ok=True)
        # No generation time here either: refresh-list.yml commits only when this file changed, and a
        # clock would make every hourly run look like a change.
        p.write_text(json.dumps({'tiers': [n for n, _ in TIERS],
                                 'entries': entries}, ensure_ascii=False, indent=1), encoding='utf-8')
        print(f'gen_game_list: {p}')

    if a.check:
        old = out.read_text(encoding='utf-8') if out.is_file() else ''
        if old != page:
            print(f'gen_game_list: {out} is stale; run tools/gen_game_list.py')
            return 1
        verified = sum(1 for e in entries if e['tier'] == 'Verified')
        print(f'gen_game_list: {out} is current ({len(entries)} entries, {verified} verified)')
        return 0

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding='utf-8')
    verified = sum(1 for e in entries if e['tier'] == 'Verified')
    print(f'gen_game_list: {out} ({len(entries)} entries, {verified} verified, {len(page):,} bytes)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
