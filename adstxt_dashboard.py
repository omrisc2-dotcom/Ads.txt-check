#!/usr/bin/env python3
"""
Ads.txt Daily Dashboard
=======================
Queries Redshift, generates an HTML report, and opens it in your browser.
Reads credentials from .env file in the same directory.

Double-click "Run Dashboard.command" to run, or:
  python3 adstxt_dashboard.py
"""

import json
import os
import sys
import webbrowser
from collections import defaultdict
from datetime import date, timedelta
from html import escape

try:
    import psycopg2
except ImportError:
    print("ERROR: psycopg2 not installed. Run: pip3 install psycopg2-binary")
    sys.exit(1)

try:
    import gspread
    from google.oauth2.service_account import Credentials
    GSHEETS_AVAILABLE = True
except ImportError:
    GSHEETS_AVAILABLE = False

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


# ─── Configuration ──────────────────────────────────────────────────────────────

VIDEO_DOMAINS = {
    'totalprosports.com',
    'brobible.com',
    'motorbiscuit.com',
    'thefreedictionary.com',   # farlex.com
    'southasianherald.com',
}

DEMAND_KEY_TO_PARTNER = {
    'adswizz': 'AdsWizz',
    'magnite': 'Magnite',
    'soundstack': 'SoundStack',
    'consumable': 'Consumable',
    'consumable_jx': 'Consumable JAMX',
    'consumable jamx': 'Consumable JAMX',
    'xander': 'Xander',
    'bold_collective': 'Bold Collective',
    'bold collective': 'Bold Collective',
    'tvisionary': 'Tvisonary',
    'tvisonary': 'Tvisonary',
    'soundcast': 'Soundcast',
    'winvid': 'Winvid',
    'audire': 'audire.fm',
    'audire.fm': 'audire.fm',
    'entravision': 'Entravision',
    'benefitmedia': 'BenefitMedia',
    'equativ': 'Equativ',
    'katz': 'Katz',
    'nexxen': 'Nexxen',
    'sonobi': 'Sonobi',
    'connatix': 'Connatix',
    'sovern': 'SOVERN',
    'targetspot': None,
    'copper6': None,
    'dax': None,
    'acceex': None,
    'awg': None,
    'mosher': None,
}


# ─── .env loader ───────────────────────────────────────────────────────────────

def load_env():
    """Load .env file from the script's directory into os.environ."""
    env_path = os.path.join(SCRIPT_DIR, '.env')
    if not os.path.exists(env_path):
        return  # env vars may be set directly (e.g., cloud deployment)
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            key = key.strip()
            value = value.strip().strip("'").strip('"')
            if key and value:
                os.environ.setdefault(key, value)


# ─── Database ───────────────────────────────────────────────────────────────────

def get_connection():
    return psycopg2.connect(
        host=os.environ.get('REDSHIFT_HOST', 'localhost'),
        port=int(os.environ.get('REDSHIFT_PORT', '5439')),
        dbname=os.environ.get('REDSHIFT_DB', 'dev'),
        user=os.environ.get('REDSHIFT_USER', ''),
        password=os.environ.get('REDSHIFT_PASSWORD', ''),
    )


def query(conn, sql):
    with conn.cursor() as cur:
        cur.execute(sql)
        columns = [desc[0] for desc in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]


def get_active_sellers(conn):
    return query(conn, """
        SELECT
            ps.id, ps.domain, ps.name,
            ps.ads_txt_per_demand, ps.adstxt_missing_lines, ps.adstxt_verified,
            SUM(CASE WHEN ehn.type IN ('imp', 'imp_h') THEN ehn.cnt ELSE 0 END) AS impressions
        FROM partner_sellers ps
        JOIN events_hourly_new ehn ON CAST(ps.id AS VARCHAR) = ehn.sub_seller
        WHERE ehn.hour_trunc >= DATEADD(day, -1, CURRENT_DATE)
          AND ehn.hour_trunc < CURRENT_DATE
        GROUP BY ps.id, ps.domain, ps.name, ps.ads_txt_per_demand,
                 ps.adstxt_missing_lines, ps.adstxt_verified
        HAVING SUM(CASE WHEN ehn.type IN ('imp', 'imp_h') THEN ehn.cnt ELSE 0 END) > 100
        ORDER BY domain;
    """)


def get_adstxt_rows(conn):
    return query(conn, "SELECT * FROM adstxt_rows ORDER BY priority, type;")


# ─── Analysis ───────────────────────────────────────────────────────────────────

def normalize_row(s):
    return ','.join(part.strip().lower() for part in s.strip().rstrip('\t').split(','))


def build_partner_row_map(adstxt_rows):
    """Build mapping: partner_name -> list of {type, priority, row_string}."""
    result = defaultdict(list)
    for row in adstxt_rows:
        if row['partner_name']:
            result[row['partner_name']].append({
                'type': row['type'],
                'priority': row['priority'],
                'row_string': row['row_string'].strip().rstrip('\t'),
            })
    return dict(result)


def build_unnamed_row_lookup(adstxt_rows):
    lookup = {}
    for row in adstxt_rows:
        if not row['partner_name']:
            key = normalize_row(row['row_string'])
            lookup[key] = {
                'type': row['type'],
                'priority': row['priority'],
                'row_string': row['row_string'].strip(),
            }
    return lookup


def is_relevant_type(row_type, is_video_domain):
    if is_video_domain:
        return row_type in ('audio', 'video')
    return row_type == 'audio'


def analyze_domain(domain, sellers, partner_row_map, unnamed_lookup):
    is_video = domain.lower() in {d.lower() for d in VIDEO_DOMAINS}

    red_partners = set()
    all_missing_normalized = set()
    total_impressions = 0
    seller_details = []

    for seller in sellers:
        total_impressions += seller['impressions']
        seller_details.append({
            'id': seller['id'],
            'name': seller['name'].strip(),
            'impressions': int(seller['impressions']),
        })

        if seller['ads_txt_per_demand']:
            try:
                demand = json.loads(seller['ads_txt_per_demand'])
                for key, status in demand.items():
                    if status == 'RED' and key:
                        red_partners.add(key)
            except (json.JSONDecodeError, TypeError):
                pass

        if seller['adstxt_missing_lines']:
            try:
                missing = json.loads(seller['adstxt_missing_lines'])
                for line in missing:
                    all_missing_normalized.add(normalize_row(line))
            except (json.JSONDecodeError, TypeError):
                pass

    # Collect actual missing lines from named partners
    missing_p1 = []
    missing_p2 = []
    p3_count = 0

    seen_partners = set()
    for red_key in red_partners:
        canonical = DEMAND_KEY_TO_PARTNER.get(red_key.lower())
        if canonical is None or canonical in seen_partners:
            continue
        seen_partners.add(canonical)

        rows = partner_row_map.get(canonical, [])
        for row in rows:
            if not is_relevant_type(row['type'], is_video):
                continue
            entry = {
                'partner': canonical,
                'type': row['type'],
                'row_string': row['row_string'],
            }
            if row['priority'] == 1:
                missing_p1.append(entry)
            elif row['priority'] == 2:
                missing_p2.append(entry)
            elif row['priority'] == 3:
                p3_count += 1

    # Unnamed/generic row alerts
    for norm_line, row_data in unnamed_lookup.items():
        if norm_line not in all_missing_normalized:
            continue
        if not is_relevant_type(row_data['type'], is_video):
            continue
        entry = {
            'partner': None,
            'type': row_data['type'],
            'row_string': row_data['row_string'],
        }
        if row_data['priority'] == 1:
            missing_p1.append(entry)
        elif row_data['priority'] == 2:
            missing_p2.append(entry)
        elif row_data['priority'] == 3:
            p3_count += 1

    return {
        'domain': domain,
        'is_video': is_video,
        'total_impressions': int(total_impressions),
        'sellers': seller_details,
        'missing_p1': missing_p1,
        'missing_p2': missing_p2,
        'p3_count': p3_count,
    }


def has_issues(r):
    return bool(r['missing_p1'] or r['missing_p2'])


# ─── HTML Generation ────────────────────────────────────────────────────────────

def generate_html(results):
    today = date.today()
    yesterday = today - timedelta(days=1)

    total_active = len(results)
    p1_domains = [r for r in results if r['missing_p1']]
    p2_domains = [r for r in results if r['missing_p2']]
    clean_domains = [r for r in results if not has_issues(r)]

    # Build domain cards HTML — only for domains with P1 or P2 issues
    domain_cards = []

    for r in results:
        if not r['missing_p1'] and not r['missing_p2']:
            continue

        border_class = 'critical' if r['missing_p1'] else 'warning'
        badge = '<span class="badge video">VIDEO+AUDIO</span>' if r['is_video'] else '<span class="badge audio">AUDIO</span>'

        card = f'''
        <div class="domain-card {border_class}">
            <div class="domain-header">
                <div>
                    <span class="domain-name">{escape(r['domain'])}</span>
                    {badge}
                </div>
                <span class="impressions">{r['total_impressions']:,} imps</span>
            </div>
            <div class="sellers">
                {''.join(f'<div class="seller">{escape(s["name"])} <span class="seller-meta">(id:{s["id"]}, {s["impressions"]:,} imps)</span></div>' for s in r['sellers'])}
            </div>'''

        # P1 section — show actual missing lines
        if r['missing_p1']:
            items = []
            for a in r['missing_p1']:
                partner_label = f'<span class="partner-label">{escape(a["partner"])}</span> ' if a['partner'] else ''
                items.append(f'<div class="alert-item p1"><span class="x-icon">&#10007;</span> {partner_label}<span class="type-badge">{escape(a["type"])}</span> <code>{escape(a["row_string"])}</code></div>')
            card += f'''
            <div class="alert-section p1-section">
                <div class="alert-title p1-title">P1 CRITICAL &mdash; {len(r["missing_p1"])} missing line(s)</div>
                {''.join(items)}
            </div>'''

        # P2 section — show actual missing lines
        if r['missing_p2']:
            items = []
            for a in r['missing_p2']:
                partner_label = f'<span class="partner-label">{escape(a["partner"])}</span> ' if a['partner'] else ''
                items.append(f'<div class="alert-item p2"><span class="warn-icon">&#9888;</span> {partner_label}<span class="type-badge">{escape(a["type"])}</span> <code>{escape(a["row_string"])}</code></div>')
            card += f'''
            <div class="alert-section p2-section">
                <div class="alert-title p2-title">P2 WARNING &mdash; {len(r["missing_p2"])} missing line(s)</div>
                {''.join(items)}
            </div>'''

        # P3 heads-up (just a note, no individual lines)
        if r['p3_count'] >= 3:
            card += f'''
            <div class="alert-section p3-section">
                <div class="alert-title p3-title">Note: {r["p3_count"]} tier-3 entries also missing</div>
            </div>'''

        card += '</div>'
        domain_cards.append((border_class, card))

    # Sort: critical first, then warning
    order = {'critical': 0, 'warning': 1}
    domain_cards.sort(key=lambda x: order.get(x[0], 2))

    # Clean domains list
    clean_html = ''
    if clean_domains:
        clean_list = ', '.join(sorted(r['domain'] for r in clean_domains))
        clean_html = f'''
        <div class="clean-section">
            <h3>All Clear (P1 + P2)</h3>
            <p>{escape(clean_list)}</p>
        </div>'''

    html = f'''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Ads.txt Dashboard &mdash; {today}</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background: #0f1117;
            color: #e1e4e8;
            padding: 24px;
            line-height: 1.5;
        }}
        .header {{
            text-align: center;
            margin-bottom: 32px;
            padding-bottom: 20px;
            border-bottom: 1px solid #2d333b;
        }}
        .header h1 {{
            font-size: 28px;
            font-weight: 700;
            color: #fff;
            margin-bottom: 6px;
        }}
        .header .subtitle {{
            color: #8b949e;
            font-size: 14px;
        }}
        .summary-cards {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
            gap: 16px;
            margin-bottom: 32px;
        }}
        .summary-card {{
            background: #161b22;
            border: 1px solid #2d333b;
            border-radius: 12px;
            padding: 20px;
            text-align: center;
        }}
        .summary-card .number {{
            font-size: 36px;
            font-weight: 700;
            display: block;
            margin-bottom: 4px;
        }}
        .summary-card .label {{
            font-size: 13px;
            color: #8b949e;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }}
        .summary-card.p1 .number {{ color: #f85149; }}
        .summary-card.p2 .number {{ color: #d29922; }}
        .summary-card.ok .number {{ color: #3fb950; }}
        .summary-card.total .number {{ color: #58a6ff; }}

        .section-title {{
            font-size: 16px;
            font-weight: 600;
            margin: 28px 0 16px 0;
            padding: 8px 0;
            border-bottom: 1px solid #2d333b;
            color: #8b949e;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }}

        .domain-card {{
            background: #161b22;
            border: 1px solid #2d333b;
            border-radius: 12px;
            padding: 20px;
            margin-bottom: 16px;
            border-left: 4px solid #2d333b;
        }}
        .domain-card.critical {{ border-left-color: #f85149; }}
        .domain-card.warning {{ border-left-color: #d29922; }}
        .domain-card.info {{ border-left-color: #8b949e; }}

        .domain-header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 12px;
        }}
        .domain-name {{
            font-size: 18px;
            font-weight: 700;
            color: #fff;
        }}
        .impressions {{
            font-size: 14px;
            color: #8b949e;
            font-weight: 500;
        }}
        .badge {{
            display: inline-block;
            font-size: 11px;
            font-weight: 600;
            padding: 2px 8px;
            border-radius: 12px;
            margin-left: 8px;
            vertical-align: middle;
        }}
        .badge.video {{
            background: #1f3a5f;
            color: #58a6ff;
        }}
        .badge.audio {{
            background: #2d333b;
            color: #8b949e;
        }}

        .sellers {{
            margin-bottom: 12px;
            padding-bottom: 12px;
            border-bottom: 1px solid #21262d;
        }}
        .seller {{
            font-size: 13px;
            color: #8b949e;
            padding: 2px 0;
        }}
        .seller-meta {{
            color: #484f58;
        }}

        .alert-section {{
            margin-top: 12px;
            padding: 12px;
            border-radius: 8px;
        }}
        .p1-section {{ background: rgba(248, 81, 73, 0.08); }}
        .p2-section {{ background: rgba(210, 153, 34, 0.08); }}
        .p3-section {{ background: rgba(139, 148, 158, 0.06); }}

        .alert-title {{
            font-size: 13px;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            margin-bottom: 8px;
        }}
        .p1-title {{ color: #f85149; }}
        .p2-title {{ color: #d29922; }}
        .p3-title {{ color: #8b949e; }}

        .alert-item {{
            font-size: 14px;
            padding: 4px 0;
        }}
        .alert-item.p1 {{ color: #ffa198; }}
        .alert-item.p2 {{ color: #e3b341; }}
        .x-icon {{ color: #f85149; margin-right: 4px; }}
        .warn-icon {{ color: #d29922; margin-right: 4px; }}

        .type-badge {{
            display: inline-block;
            font-size: 11px;
            font-weight: 600;
            padding: 1px 6px;
            border-radius: 4px;
            background: #21262d;
            color: #8b949e;
            margin: 0 4px;
        }}
        .row-count {{
            font-size: 12px;
            color: #6e7681;
        }}
        .partner-label {{
            color: #6e7681;
            font-size: 12px;
            margin-right: 4px;
        }}
        code {{
            font-size: 12px;
            background: #0d1117;
            padding: 2px 6px;
            border-radius: 4px;
            color: #8b949e;
            word-break: break-all;
        }}

        .clean-section {{
            background: #0d1117;
            border: 1px solid #238636;
            border-radius: 12px;
            padding: 20px;
            margin-top: 20px;
        }}
        .clean-section h3 {{
            color: #3fb950;
            font-size: 14px;
            margin-bottom: 8px;
        }}
        .clean-section p {{
            color: #8b949e;
            font-size: 14px;
        }}

        .footer {{
            text-align: center;
            color: #484f58;
            font-size: 12px;
            margin-top: 40px;
            padding-top: 20px;
            border-top: 1px solid #21262d;
        }}
        .search-box {{
            width: 100%;
            max-width: 400px;
            margin: 0 auto 24px auto;
            display: block;
            padding: 10px 16px;
            font-size: 15px;
            background: #161b22;
            border: 1px solid #2d333b;
            border-radius: 8px;
            color: #e1e4e8;
            outline: none;
        }}
        .search-box:focus {{
            border-color: #58a6ff;
        }}
        .search-box::placeholder {{
            color: #484f58;
        }}
        .no-results {{
            text-align: center;
            color: #8b949e;
            padding: 40px 0;
            display: none;
        }}
    </style>
</head>
<body>
    <div class="header">
        <h1>Ads.txt Dashboard</h1>
        <div class="subtitle">Report: {today} | Activity checked: {yesterday}</div>
    </div>

    <input type="text" class="search-box" placeholder="Search domains..." oninput="filterDomains(this.value)">

    <div class="summary-cards">
        <div class="summary-card total">
            <span class="number">{total_active}</span>
            <span class="label">Active Domains</span>
        </div>
        <div class="summary-card p1">
            <span class="number">{len(p1_domains)}</span>
            <span class="label">P1 Critical</span>
        </div>
        <div class="summary-card p2">
            <span class="number">{len(p2_domains)}</span>
            <span class="label">P2 Warning</span>
        </div>
        <div class="summary-card ok">
            <span class="number">{len(clean_domains)}</span>
            <span class="label">All Clear</span>
        </div>
    </div>

    {''.join(card for _, card in domain_cards)}

    {clean_html}

    <div class="no-results" id="no-results">No domains match your search.</div>

    <div class="footer">
        Generated by Ads.txt Dashboard &middot; {today.strftime("%B %d, %Y at %H:%M")}
    </div>

    <script>
    function filterDomains(query) {{
        query = query.toLowerCase().trim();
        const cards = document.querySelectorAll('.domain-card');
        const cleanSection = document.querySelector('.clean-section');
        let visible = 0;
        cards.forEach(card => {{
            const name = card.querySelector('.domain-name').textContent.toLowerCase();
            if (!query || name.includes(query)) {{
                card.style.display = '';
                visible++;
            }} else {{
                card.style.display = 'none';
            }}
        }});
        if (cleanSection) {{
            cleanSection.style.display = query ? 'none' : '';
        }}
        document.getElementById('no-results').style.display = (query && visible === 0) ? 'block' : 'none';
    }}
    </script>
</body>
</html>'''

    return html


# ─── Google Sheets Export ────────────────────────────────────────────────────────

def export_to_sheets(results):
    """Export results to Google Sheets."""
    if not GSHEETS_AVAILABLE:
        print("Google Sheets export skipped: install gspread and google-auth")
        print("  pip3 install gspread google-auth")
        return

    creds_path = os.path.join(SCRIPT_DIR, 'google_credentials.json')
    if not os.path.exists(creds_path):
        print("Google Sheets export skipped: no google_credentials.json found")
        print(f"  Place your service account JSON at: {creds_path}")
        return

    sheet_id = os.environ.get('GOOGLE_SHEET_ID', '')
    if not sheet_id:
        print("Google Sheets export skipped: GOOGLE_SHEET_ID not set in .env")
        return

    print("Exporting to Google Sheets...")

    scopes = [
        'https://www.googleapis.com/auth/spreadsheets',
        'https://www.googleapis.com/auth/drive',
    ]
    creds = Credentials.from_service_account_file(creds_path, scopes=scopes)
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(sheet_id)

    today = date.today()
    yesterday = today - timedelta(days=1)
    sheet_name = f"{today}"

    # Create or clear the sheet
    try:
        ws = sh.worksheet(sheet_name)
        ws.clear()
    except gspread.exceptions.WorksheetNotFound:
        ws = sh.add_worksheet(title=sheet_name, rows=1000, cols=10)

    # Build rows
    header = ['Domain', 'Type', 'Impressions', 'Priority', 'Activity', 'Missing Line', 'Partner']
    rows = [header]

    for r in results:
        relevance = 'VIDEO+AUDIO' if r['is_video'] else 'AUDIO'

        if not r['missing_p1'] and not r['missing_p2']:
            rows.append([r['domain'], relevance, r['total_impressions'], '', 'All Clear', '', ''])
            continue

        for line in r['missing_p1']:
            rows.append([
                r['domain'], relevance, r['total_impressions'],
                'P1', 'CRITICAL', line['row_string'], line.get('partner', '')
            ])
        for line in r['missing_p2']:
            rows.append([
                r['domain'], relevance, r['total_impressions'],
                'P2', 'WARNING', line['row_string'], line.get('partner', '')
            ])
        if r['p3_count'] >= 3:
            rows.append([
                r['domain'], relevance, r['total_impressions'],
                'P3', f'{r["p3_count"]} tier-3 also missing', '', ''
            ])

    ws.update(range_name='A1', values=rows)

    # Basic formatting: bold header
    ws.format('A1:G1', {'textFormat': {'bold': True}})

    print(f"Exported to Google Sheets: sheet '{sheet_name}'")


# ─── Main ───────────────────────────────────────────────────────────────────────

def main():
    load_env()

    print("Connecting to Redshift...")
    conn = get_connection()

    try:
        print("Fetching active sellers and ads.txt rows...")
        active_sellers = get_active_sellers(conn)
        adstxt_rows = get_adstxt_rows(conn)
    finally:
        conn.close()

    if not active_sellers:
        print("No active sellers found for yesterday. Check your data.")
        return

    # Build lookups
    partner_row_map = build_partner_row_map(adstxt_rows)
    unnamed_lookup = build_unnamed_row_lookup(adstxt_rows)

    # Group sellers by domain
    domain_sellers = defaultdict(list)
    for seller in active_sellers:
        domain_sellers[seller['domain']].append(seller)

    # Analyze each domain
    results = []
    for domain in sorted(domain_sellers.keys()):
        result = analyze_domain(domain, domain_sellers[domain], partner_row_map, unnamed_lookup)
        results.append(result)

    print(f"Analyzed {len(results)} active domains.")

    # Generate HTML
    html = generate_html(results)

    output_path = os.path.join(SCRIPT_DIR, 'dashboard_report.html')
    with open(output_path, 'w') as f:
        f.write(html)

    print(f"Report saved to: {output_path}")
    print("Opening in browser...")
    webbrowser.open(f'file://{output_path}')

    # Google Sheets export
    export_to_sheets(results)


if __name__ == '__main__':
    main()
