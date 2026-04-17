import os
import re
import json
import base64
import datetime
import unicodedata
import math
from flask import Flask, render_template, request, jsonify, send_file
from PIL import Image, ImageEnhance, ImageFilter, ImageOps
import io

app = Flask(__name__)
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024
app.secret_key = 'unifilaire-rgie-2026'

RGIE_COMPONENTS = {
    'disjoncteur': {'label': 'Disjoncteur', 'symbol': 'dj', 'color': '#1a3a5c'},
    'differentiel': {'label': 'Différentiel 30mA type A', 'symbol': 'diff', 'color': '#0a5c2e'},
    'transformateur': {'label': 'Transformateur', 'symbol': 'tr', 'color': '#5c3a00'},
    'fusible': {'label': 'Fusible', 'symbol': 'fu', 'color': '#8b0000'},
    'compteur': {'label': 'Compteur', 'symbol': 'cpt', 'color': '#2c2c8b'},
    'sectionneur': {'label': 'Sectionneur', 'symbol': 'sec', 'color': '#4a0070'},
    'mise_a_terre': {'label': 'Mise à la terre', 'symbol': 'mat', 'color': '#5c4a00'},
}


_KEYWORD_MAP = [
    (['disjoncteur', 'disj.', 'gardy', 'merlin', 'hager', 'legrand', 'schneider', 'contacteur', 'relais'], 'disjoncteur'),
    (['differentiel', 'differentielle', '30ma', '300ma', 'type a', 'type ac', 'type f'], 'differentiel'),
    (['transformateur', 'transfo', 'trafo'], 'transformateur'),
    (['sectionneur', 'interrupteur sectionneur'], 'sectionneur'),
    (['fusible', 'fusibles', ' nh0', ' nh1', ' nh2', ' nh3'], 'fusible'),
    (['compteur', ' kwh', 'wattmetre', 'energie electrique'], 'compteur'),
    (['mise a terre', ' pe ', 'equipotentiel', 'prise de terre'], 'mise_a_terre'),
]

_RE_CURRENT_MULTI = re.compile(r'(\d+)\s*[xX×]\s*(\d+(?:[.,]\d+)?)\s*[Aa](?!\w)')
_RE_CURRENT = re.compile(r'(\d+(?:[.,]\d+)?)\s*[Aa](?!\w)')
_RE_KVA = re.compile(r'(\d+(?:[.,]\d+)?)\s*[kK][Vv][Aa]')
_RE_KV = re.compile(r'(\d+(?:[.,]\d+)?)\s*[kK][Vv](?!\w)')
_RE_MVA = re.compile(r'(\d+(?:[.,]\d+)?)\s*[Mm][Vv][Aa]')
_RE_SECTION = re.compile(r'(\d+(?:[.,]\d+)?)\s*mm[²2]')
_RE_VOLTAGE_RATIO = re.compile(r'(\d+(?:[.,]\d+)?)\s*/\s*(\d+(?:[.,]\d+)?)\s*[Vv](?!\w)')


def _norm(s):
    return unicodedata.normalize('NFD', s).encode('ascii', 'ignore').decode().lower()


def parse_ocr_components(text):
    """Scan OCR text line by line; extract RGIE component type + electrical characteristics."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    detected = []

    for line in lines:
        norm = _norm(line)
        comp_type = None
        for keywords, ctype in _KEYWORD_MAP:
            if any(kw in norm for kw in keywords):
                comp_type = ctype
                break
        if not comp_type:
            continue

        # Current — handle "3x1000A" first, then plain "400A"
        current = ''
        m = _RE_CURRENT_MULTI.search(line)
        if m:
            current = m.group(2)   # value per phase
            multi_note = f'{m.group(1)}×{m.group(2)} A'
        else:
            m = _RE_CURRENT.search(line)
            if m:
                current = m.group(1)
            multi_note = ''

        section = ''
        m = _RE_SECTION.search(line)
        if m:
            section = m.group(1)

        # Power / voltage annotations
        notes_parts = []
        if multi_note:
            notes_parts.append(multi_note)
        m = _RE_KVA.search(line)
        if m:
            notes_parts.append(f'{m.group(1)} kVA')
        m = _RE_KV.search(line)
        if m:
            notes_parts.append(f'{m.group(1)} kV')
        m = _RE_MVA.search(line)
        if m:
            notes_parts.append(f'{m.group(1)} MVA')
        m = _RE_VOLTAGE_RATIO.search(line)
        if m:
            notes_parts.append(f'{m.group(1)}/{m.group(2)} V')

        detected.append({
            'type': comp_type,
            'type_label': RGIE_COMPONENTS[comp_type]['label'],
            'name': line[:60].strip(),
            'current': current,
            'section': section,
            'notes': ' — '.join(notes_parts),
            'source_line': line,
        })

    return detected


@app.route('/')
def index():
    return render_template('index.html', components=RGIE_COMPONENTS)


DEMO_TEXT = """
Transformateur 400kVA 10.5kV/220V
Sectionneur 12kV 400A
Disjoncteur GARDY 12kV 400A 350MVA
Transformateur 160kVA
Fusibles généraux 3x1000A
Compteur général kWh
"""


CLAUDE_MODEL = 'claude-sonnet-4-6'

CLAUDE_PROMPT = """Analyse cette photo d'un schéma électrique, d'un TGBT ou d'une armoire électrique.
Liste TOUS les composants électriques visibles sous forme de tableau JSON strict :
[{"type": "...", "name": "...", "rating": "...", "voltage": "...", "notes": "..."}]

Règles pour chaque champ :
- type : utilise UNIQUEMENT l'un de ces mots : disjoncteur | differentiel | transformateur | fusible | compteur | sectionneur | mise_a_terre | relais | contacteur
- name : référence complète visible (ex: "GARDY 12kV", "NH-00 1000A", "TR1 400kVA")
- rating : courant en ampères tel qu'inscrit (ex: "400A", "3x1000A", "16A")
- voltage : tension ou puissance (ex: "12kV", "400kVA", "10.5kV/220V", "400V")
- notes : marque, type de courbe, calibre, autres infos visibles

Réponds UNIQUEMENT avec le tableau JSON valide. Aucun texte avant ni après. Si aucun composant visible, retourne [].
"""

_CLAUDE_TYPE_MAP = {
    'disjoncteur': 'disjoncteur',
    'differentiel': 'differentiel',
    'différentiel': 'differentiel',
    'transformateur': 'transformateur',
    'transfo': 'transformateur',
    'fusible': 'fusible',
    'compteur': 'compteur',
    'sectionneur': 'sectionneur',
    'mise_a_terre': 'mise_a_terre',
    'mise a terre': 'mise_a_terre',
    'relais': 'disjoncteur',
    'contacteur': 'disjoncteur',
}


def _img_to_b64_jpeg(img, max_side=1600):
    """Resize if needed and encode as base64 JPEG."""
    img = img.convert('RGB')
    w, h = img.size
    if max(w, h) > max_side:
        ratio = max_side / max(w, h)
        img = img.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=88)
    return base64.b64encode(buf.getvalue()).decode()


def _claude_vision(img_orig):
    """Send image to Claude Vision; return list of raw component dicts."""
    import anthropic
    api_key = os.environ.get('ANTHROPIC_API_KEY')
    if not api_key:
        raise RuntimeError('ANTHROPIC_API_KEY non définie dans l\'environnement')

    img_b64 = _img_to_b64_jpeg(img_orig)
    client = anthropic.Anthropic(api_key=api_key)
    message = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=1500,
        messages=[{
            'role': 'user',
            'content': [
                {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': img_b64}},
                {'type': 'text', 'text': CLAUDE_PROMPT},
            ],
        }],
    )
    raw = message.content[0].text.strip()
    # Strip markdown code fences if present
    raw = re.sub(r'^```(?:json)?\s*', '', raw)
    raw = re.sub(r'\s*```$', '', raw)
    return json.loads(raw)


def _claude_items_to_detected(items):
    """Map Claude Vision JSON output to RGIE detected-component format."""
    detected = []
    for item in items:
        # Resolve type
        raw_type = _norm(item.get('type', ''))
        comp_type = next((v for k, v in _CLAUDE_TYPE_MAP.items() if k in raw_type), None)
        if not comp_type:
            # Keyword fallback on full text
            full = f"{item.get('type','')} {item.get('name','')} {item.get('notes','')}"
            for keywords, ctype in _KEYWORD_MAP:
                if any(kw in _norm(full) for kw in keywords):
                    comp_type = ctype
                    break
        if not comp_type:
            comp_type = 'disjoncteur'

        # Extract numeric current from rating field
        rating = item.get('rating', '')
        current = ''
        m = _RE_CURRENT_MULTI.search(rating)
        if m:
            current = m.group(2)
            rating_note = f'{m.group(1)}×{m.group(2)} A'
        else:
            m = _RE_CURRENT.search(rating)
            if m:
                current = m.group(1)
            rating_note = rating if rating else ''

        notes_parts = [p for p in [item.get('voltage', ''), item.get('notes', ''), rating_note] if p]
        name = (item.get('name') or f"{item.get('type','')}").strip()[:60] or 'Composant'

        detected.append({
            'type': comp_type,
            'type_label': RGIE_COMPONENTS[comp_type]['label'],
            'name': name,
            'current': current,
            'section': '',
            'notes': ' — '.join(dict.fromkeys(notes_parts)),  # deduplicate, preserve order
            'source_line': f"{item.get('type','')} {name} {rating}".strip(),
        })
    return detected


@app.route('/ocr', methods=['POST'])
def ocr():
    if 'file' not in request.files:
        return jsonify({'error': 'Aucun fichier'}), 400
    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'Fichier vide'}), 400
    try:
        img_orig = Image.open(file.stream)

        # Thumbnail from original colours
        thumb = img_orig.copy()
        thumb.thumbnail((400, 400))
        buf = io.BytesIO()
        thumb.convert('RGB').save(buf, format='JPEG', quality=70)
        thumb_b64 = base64.b64encode(buf.getvalue()).decode()

        demo = False
        detected = []
        lines = []
        error_detail = ''

        try:
            items = _claude_vision(img_orig)
            app.logger.info(f'Claude Vision: {len(items)} items returned')
            detected = _claude_items_to_detected(items)
            lines = [f"{d['type_label']} — {d['name']}" + (f" {d['current']}A" if d['current'] else '') for d in detected]
        except Exception as e:
            error_detail = str(e)
            app.logger.warning(f'Claude Vision failed: {e}')

        # Demo fallback si API muette ou absente
        if not detected:
            demo = True
            detected = parse_ocr_components(DEMO_TEXT)
            lines = [l.strip() for l in DEMO_TEXT.splitlines() if l.strip()]

        return jsonify({
            'lines': lines,
            'detected': detected,
            'thumbnail': thumb_b64,
            'demo': demo,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/generate_svg', methods=['POST'])
def generate_svg():
    data = request.json
    components = data.get('components', [])
    project_name = data.get('project_name', 'Schéma unifilaire')
    address = data.get('address', '')
    date = data.get('date', datetime.date.today().isoformat())

    svg = build_svg(components, project_name, address, date)
    return jsonify({'svg': svg})


@app.route('/export_json', methods=['POST'])
def export_json():
    data = request.json
    data['exported_at'] = datetime.datetime.now().isoformat()
    data['standard'] = 'RGIE 2026 - Règlement Général sur les Installations Électriques (Belgique)'
    json_str = json.dumps(data, ensure_ascii=False, indent=2)
    buf = io.BytesIO(json_str.encode('utf-8'))
    buf.seek(0)
    return send_file(buf, mimetype='application/json',
                     as_attachment=True,
                     download_name='schema_unifilaire.json')


@app.route('/export_markdown', methods=['POST'])
def export_markdown():
    data = request.json
    md = build_markdown(data)
    buf = io.BytesIO(md.encode('utf-8'))
    buf.seek(0)
    return send_file(buf, mimetype='text/markdown',
                     as_attachment=True,
                     download_name='schema_unifilaire.md')


def build_markdown(data):
    components = data.get('components', [])
    project_name = data.get('project_name', 'Schéma unifilaire')
    address = data.get('address', '')
    date = data.get('date', datetime.date.today().isoformat())

    lines = [
        f'# {project_name}',
        '',
        f'**Date :** {date}  ',
        f'**Adresse :** {address}  ',
        f'**Norme :** RGIE 2026 — Règlement Général sur les Installations Électriques (Belgique)',
        '',
        '## Composants du schéma unifilaire',
        '',
        '| # | Type | Nom | Courant (A) | Section (mm²) | Localisation |',
        '|---|------|-----|-------------|---------------|--------------|',
    ]
    for i, c in enumerate(components, 1):
        lines.append(
            f'| {i} | {c.get("type_label", "")} | {c.get("name", "")} | '
            f'{c.get("current", "")} | {c.get("section", "")} | {c.get("location", "")} |'
        )

    lines += [
        '',
        '## Notes RGIE',
        '',
        '- Différentiels 30mA type A obligatoires pour circuits prise de courant (RGIE art. 86)',
        '- Section minimale câbles selon charge et longueur (RGIE art. 52)',
        '- Mise à la terre conforme NEN-IEC 60364 applicable en Belgique',
        '- Schéma à conserver dans l\'armoire électrique (RGIE art. 270)',
        '',
        f'*Généré le {datetime.datetime.now().strftime("%d/%m/%Y %H:%M")} — Unifilaire App v1.0*',
    ]
    return '\n'.join(lines)


# ── Colour palette by voltage level ───────────────────────────────────────────
C_HT  = '#cc1f1f'   # HT / MT (>1 kV) — red
C_BT  = '#1a5ab5'   # BT (230 / 400 V) — blue
C_TBT = '#0a7a30'   # TBT (<50 V) / PE  — green
C_WIRE= '#222222'   # generic conductor

# ── Component classification ───────────────────────────────────────────────────
def _is_ht(comp):
    """True if component operates at HT (voltage mentions kV but not kVA)."""
    txt = f"{comp.get('notes','')} {comp.get('name','')} {comp.get('location','')}".lower()
    return bool(re.search(r'\d+\s*kv(?!a)', txt))


def _classify(components):
    """Return (ht_protection, transformers, bt_departures)."""
    ht, tr, bt = [], [], []
    for c in components:
        t = c.get('type', '')
        if t == 'transformateur':
            tr.append(c)
        elif t == 'mise_a_terre' or t == 'compteur':
            bt.append(c)
        elif _is_ht(c):
            ht.append(c)
        else:
            bt.append(c)
    return ht, tr, bt


def _ht_voltage(ht_prot, transformers):
    """Best guess HT voltage string from component data."""
    for c in ht_prot + transformers:
        m = re.search(r'(\d+(?:[.,]\d+)?)\s*kV(?!A)', c.get('notes','') + ' ' + c.get('name',''), re.I)
        if m:
            return f"{m.group(1)} kV"
    return '10.5 kV'


# ── Drawing primitives ─────────────────────────────────────────────────────────
def _wire(x1, y1, x2, y2, color, w=2):
    return f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="{w}"/>'


def _label(x, y, text, size=9, color='#222', anchor='middle', bold=False):
    fw = 'bold' if bold else 'normal'
    return (f'<text x="{x}" y="{y}" font-family="Arial" font-size="{size}" '
            f'fill="{color}" text-anchor="{anchor}" font-weight="{fw}">{_esc(text)}</text>')


def _network_symbol(cx, cy, voltage, color=C_HT):
    """IEC source triangle (point up) with voltage label."""
    h = 22
    pts = f'{cx},{cy-h} {cx-h},{cy+h} {cx+h},{cy+h}'
    return (
        f'<polygon points="{pts}" fill="none" stroke="{color}" stroke-width="2.5"/>'
        + _label(cx, cy + h + 14, 'Réseau', 10, color, bold=True)
        + _label(cx, cy + h + 27, voltage, 9, color)
    )


def _transformer_iec(cx, cy, comp, c_ht=C_HT, c_bt=C_BT):
    """IEC transformer: two overlapping circles, HT top / BT bottom."""
    r, gap = 14, 4
    cy1, cy2 = cy - gap, cy + gap
    name   = comp.get('name', 'TR')[:22]
    notes  = comp.get('notes', '')[:28]
    return (
        f'<circle cx="{cx}" cy="{cy1}" r="{r}" fill="white" stroke="{c_ht}" stroke-width="2"/>'
        f'<circle cx="{cx}" cy="{cy2}" r="{r}" fill="white" stroke="{c_bt}" stroke-width="2"/>'
        + _label(cx + r + 6, cy - 6, name,  9, '#333', 'start', bold=True)
        + _label(cx + r + 6, cy + 7, notes, 8, '#666', 'start')
    )


def _comp_on_wire(comp, cx, cy, color, label_right=False):
    """Draw component symbol centred at (cx,cy) with label right or below."""
    sym   = _symbol(comp.get('type','disjoncteur'), cx, cy, color)
    name  = comp.get('name', '')[:26]
    cur   = comp.get('current', '')
    notes = comp.get('notes', '')[:20]
    info  = (f'{cur}A' if cur else '') + (f'  {notes}' if notes else '')
    if label_right:
        lx, ly, anc = cx + 17, cy - 3, 'start'
        lx2, ly2    = cx + 17, cy + 10
    else:
        lx, ly, anc = cx, cy + 31, 'middle'
        lx2, ly2    = cx, cy + 43
    return (sym
            + _label(lx,  ly,  name, 9, '#222', anc, bold=True)
            + _label(lx2, ly2, info, 8, '#555', anc))


def _cartouche(W, y, project_name, address, date):
    """IEC title block."""
    H = 72
    col2 = W - 280
    parts = [
        f'<rect x="0" y="{y}" width="{W}" height="{H}" fill="#10203a"/>',
        f'<line x1="0" y1="{y+38}" x2="{W}" y2="{y+38}" stroke="#2a4a70" stroke-width="0.8"/>',
        f'<line x1="{col2}" y1="{y}" x2="{col2}" y2="{y+H}" stroke="#2a4a70" stroke-width="0.8"/>',
        _label(12, y+24, project_name,  14, '#ffffff', 'start', bold=True),
        _label(12, y+54, address,       10, '#8ab0d8', 'start'),
        _label(col2+12, y+18, 'Norme : RGIE 2026 — Belgique', 9,  '#8ab0d8', 'start'),
        _label(col2+12, y+32, f'Date : {date}',               9,  '#8ab0d8', 'start'),
        _label(col2+12, y+46, 'Dessinateur : Unifilaire App', 9,  '#8ab0d8', 'start'),
        _label(col2+12, y+60, 'IEC 60617 / NEN-IEC 60364',   8,  '#4a6a90', 'start'),
    ]
    return '\n'.join(parts)


# ── Main SVG builder ───────────────────────────────────────────────────────────
def build_svg(components, project_name, address, date):
    ht_prot, transformers, bt_dep = _classify(components)

    # Column layout for BT departures
    N_DEP   = max(1, len(bt_dep))
    COL_W   = max(100, min(160, (860) // N_DEP))
    W       = max(900, 60 + N_DEP * COL_W + 60)
    CX      = W // 2   # horizontal centre (HT column)

    # ── Y coordinates ─────────────────────────────────────────────────────────
    Y_NET   = 70                                    # network triangle centre
    Y_CONN  = Y_NET + 24                            # wire leaves triangle
    # Stack HT protection components vertically
    HT_STEP = 72
    ht_ys   = [Y_CONN + 14 + i * HT_STEP for i in range(len(ht_prot))]
    y_after_ht = (ht_ys[-1] + 24) if ht_ys else Y_CONN

    # Transformer(s)
    Y_TR    = y_after_ht + 26 if transformers else None
    y_after_tr = (Y_TR + 24) if Y_TR else y_after_ht

    Y_BUS   = y_after_tr + 30
    Y_DEP   = Y_BUS + 65                           # departure protection centre
    Y_DEP_BOT = Y_DEP + 50                         # termination tick
    CART_Y  = Y_DEP_BOT + 35
    H       = CART_Y + 76

    # BT bus x-extents
    BUS_X1  = 40
    BUS_X2  = W - 40

    parts = []

    # ── Background + zone bands ────────────────────────────────────────────────
    parts.append(f'<rect width="{W}" height="{H}" fill="#f8f9fb"/>')
    # HT zone tint
    ht_zone_h = Y_BUS - 10
    parts.append(f'<rect x="0" y="0" width="{W}" height="{ht_zone_h}" fill="#fff0f0" opacity="0.5"/>')
    # Zone labels (rotated, left margin)
    parts.append(f'<text x="14" y="{ht_zone_h//2}" font-family="Arial" font-size="9" fill="{C_HT}" '
                 f'text-anchor="middle" transform="rotate(-90,14,{ht_zone_h//2})" font-weight="bold">HT / MT</text>')
    parts.append(f'<text x="14" y="{ht_zone_h+(H-ht_zone_h-76)//2}" font-family="Arial" font-size="9" fill="{C_BT}" '
                 f'text-anchor="middle" transform="rotate(-90,14,{ht_zone_h+(H-ht_zone_h-76)//2})" font-weight="bold">BT</text>')
    # Dashed separator line
    parts.append(f'<line x1="30" y1="{ht_zone_h}" x2="{W-10}" y2="{ht_zone_h}" '
                 f'stroke="#cc4444" stroke-width="1" stroke-dasharray="6,4" opacity="0.5"/>')

    # ── Network symbol ─────────────────────────────────────────────────────────
    parts.append(_network_symbol(CX, Y_NET, _ht_voltage(ht_prot, transformers)))

    # ── HT wire + protection stack ─────────────────────────────────────────────
    y_prev = Y_CONN
    for i, c in enumerate(ht_prot):
        cy = ht_ys[i]
        parts.append(_wire(CX, y_prev, CX, cy - 22, C_HT, 2.5))
        parts.append(_comp_on_wire(c, CX, cy, C_HT, label_right=True))
        y_prev = cy + 22

    # ── Transformer(s) ─────────────────────────────────────────────────────────
    if transformers:
        # Wire HT → top of transformer
        parts.append(_wire(CX, y_prev, CX, Y_TR - 20, C_HT, 2.5))
        n_tr = len(transformers)
        tr_xs = [CX + (i - (n_tr - 1) / 2) * 160 for i in range(n_tr)]
        # Horizontal HT bus at Y_TR-20 if multiple transformers
        if n_tr > 1:
            parts.append(_wire(int(min(tr_xs)), Y_TR - 20, int(max(tr_xs)), Y_TR - 20, C_HT, 2))
        for i, tr in enumerate(transformers):
            tcx = int(tr_xs[i])
            if tcx != CX:
                parts.append(_wire(tcx, Y_TR - 20, tcx, Y_TR - 16, C_HT, 2))
            parts.append(_transformer_iec(tcx, Y_TR, tr))
            # BT wire from transformer down to bus
            parts.append(_wire(tcx, Y_TR + 20, tcx, Y_BUS, C_BT, 2.5))
        # Connect multiple transformer BT outputs horizontally at bus level
        if n_tr > 1:
            parts.append(_wire(int(min(tr_xs)), Y_BUS, int(max(tr_xs)), Y_BUS, C_BT, 2))
    else:
        # No transformer: direct wire to BT bus
        parts.append(_wire(CX, y_prev, CX, Y_BUS, C_BT if not ht_prot else C_HT, 2))

    # ── BT Bus bar ─────────────────────────────────────────────────────────────
    parts.append(f'<line x1="{BUS_X1}" y1="{Y_BUS}" x2="{BUS_X2}" y2="{Y_BUS}" '
                 f'stroke="{C_BT}" stroke-width="7" stroke-linecap="square"/>')
    parts.append(_label(BUS_X1 + 4, Y_BUS - 9, 'Jeu de barres BT — 400/230 V', 10, C_BT, 'start', bold=True))

    # ── BT Departures ──────────────────────────────────────────────────────────
    if bt_dep:
        total_w  = N_DEP * COL_W
        dep_x0   = (W - total_w) // 2 + COL_W // 2
        for i, c in enumerate(bt_dep):
            dcx = dep_x0 + i * COL_W
            col = C_TBT if c.get('type') == 'mise_a_terre' else C_BT
            parts.append(_wire(dcx, Y_BUS, dcx, Y_DEP - 22, col))
            parts.append(_comp_on_wire(c, dcx, Y_DEP, col, label_right=False))
            parts.append(_wire(dcx, Y_DEP + 22, dcx, Y_DEP_BOT, col))
            # Termination tick
            parts.append(f'<line x1="{dcx-8}" y1="{Y_DEP_BOT}" x2="{dcx+8}" y2="{Y_DEP_BOT}" '
                         f'stroke="{col}" stroke-width="2.5"/>')
    else:
        parts.append(_label(W // 2, Y_DEP, '— Aucun départ BT —', 11, '#aaa'))

    # ── Cartouche ──────────────────────────────────────────────────────────────
    parts.append(_cartouche(W, CART_Y, project_name, address, date))

    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
            f'viewBox="0 0 {W} {H}">\n'
            + '\n'.join(parts)
            + '\n</svg>')


def _symbol(ctype, cx, cy, color):
    if ctype == 'disjoncteur':
        return (
            f'<rect x="{cx-10}" y="{cy-20}" width="20" height="28" rx="3" '
            f'fill="white" stroke="{color}" stroke-width="2"/>'
            f'<line x1="{cx}" y1="{cy-20}" x2="{cx-8}" y2="{cy+8}" stroke="{color}" stroke-width="2"/>'
        )
    elif ctype == 'differentiel':
        return (
            f'<rect x="{cx-12}" y="{cy-20}" width="24" height="28" rx="3" '
            f'fill="white" stroke="{color}" stroke-width="2"/>'
            f'<text x="{cx}" y="{cy-2}" font-family="Arial" font-size="8" fill="{color}" text-anchor="middle">30mA</text>'
            f'<text x="{cx}" y="{cy+8}" font-family="Arial" font-size="7" fill="{color}" text-anchor="middle">Type A</text>'
        )
    elif ctype == 'fusible':
        return (
            f'<rect x="{cx-8}" y="{cy-18}" width="16" height="26" rx="2" '
            f'fill="white" stroke="{color}" stroke-width="2"/>'
            f'<line x1="{cx-6}" y1="{cy-12}" x2="{cx+6}" y2="{cy+2}" stroke="{color}" stroke-width="1.5"/>'
        )
    elif ctype == 'transformateur':
        return (
            f'<circle cx="{cx-6}" cy="{cy-8}" r="10" fill="white" stroke="{color}" stroke-width="2"/>'
            f'<circle cx="{cx+6}" cy="{cy+4}" r="10" fill="white" stroke="{color}" stroke-width="2"/>'
        )
    elif ctype == 'compteur':
        return (
            f'<rect x="{cx-12}" y="{cy-18}" width="24" height="26" rx="2" '
            f'fill="white" stroke="{color}" stroke-width="2"/>'
            f'<text x="{cx}" y="{cy-4}" font-family="Arial" font-size="9" fill="{color}" text-anchor="middle">kWh</text>'
        )
    elif ctype == 'sectionneur':
        return (
            f'<rect x="{cx-10}" y="{cy-18}" width="20" height="26" rx="2" '
            f'fill="white" stroke="{color}" stroke-width="2"/>'
            f'<line x1="{cx-6}" y1="{cy-14}" x2="{cx+6}" y2="{cy+4}" stroke="{color}" stroke-width="2"/>'
        )
    elif ctype == 'mise_a_terre':
        return (
            f'<line x1="{cx}" y1="{cy-20}" x2="{cx}" y2="{cy+4}" stroke="{color}" stroke-width="2"/>'
            f'<line x1="{cx-12}" y1="{cy+4}" x2="{cx+12}" y2="{cy+4}" stroke="{color}" stroke-width="2.5"/>'
            f'<line x1="{cx-8}" y1="{cy+9}" x2="{cx+8}" y2="{cy+9}" stroke="{color}" stroke-width="2"/>'
            f'<line x1="{cx-4}" y1="{cy+14}" x2="{cx+4}" y2="{cy+14}" stroke="{color}" stroke-width="1.5"/>'
        )
    return f'<circle cx="{cx}" cy="{cy}" r="12" fill="white" stroke="{color}" stroke-width="2"/>'


def _esc(s):
    return str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')


if __name__ == '__main__':
    os.makedirs('uploads', exist_ok=True)
    app.run(debug=True, host='0.0.0.0', port=5000)
