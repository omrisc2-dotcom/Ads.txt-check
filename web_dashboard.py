#!/usr/bin/env python3
"""
Ads.txt Web Dashboard
=====================
Flask web app that serves the ads.txt compliance dashboard as a website.
Coworkers can visit the URL to see live results.

Local:   python3 web_dashboard.py  →  http://localhost:5000
Deploy:  Push to GitHub, deploy on Render.com (free).
"""

import time
from datetime import datetime
from collections import defaultdict

import os

from flask import Flask, Response, redirect

from adstxt_dashboard import (
    load_env,
    get_connection,
    get_active_sellers,
    get_adstxt_rows,
    build_partner_row_map,
    build_unnamed_row_lookup,
    analyze_domain,
    generate_html,
)

app = Flask(__name__)
load_env()

# Simple in-memory cache (avoids hammering Redshift on every page load)
_cache = {'html': None, 'time': 0}
CACHE_TTL = 300  # seconds (5 minutes)


def fetch_dashboard():
    """Query Redshift and generate the dashboard HTML."""
    conn = get_connection()
    try:
        active_sellers = get_active_sellers(conn)
        adstxt_rows = get_adstxt_rows(conn)
    finally:
        conn.close()

    if not active_sellers:
        return None

    partner_row_map = build_partner_row_map(adstxt_rows)
    unnamed_lookup = build_unnamed_row_lookup(adstxt_rows)

    domain_sellers = defaultdict(list)
    for seller in active_sellers:
        domain_sellers[seller['domain']].append(seller)

    results = []
    for domain in sorted(domain_sellers.keys()):
        results.append(
            analyze_domain(domain, domain_sellers[domain], partner_row_map, unnamed_lookup)
        )

    return generate_html(results)


def inject_web_controls(html, updated_at):
    """Add a refresh button and last-updated timestamp to the web version."""
    ts = updated_at.strftime('%H:%M:%S')
    controls = (
        '<div style="text-align:center;margin-bottom:20px">'
        '<a href="/refresh" style="display:inline-block;padding:8px 24px;'
        'background:#238636;color:#fff;text-decoration:none;border-radius:8px;'
        'font-size:14px;font-weight:600">&#8635; Refresh Data</a>'
        f'<span style="color:#8b949e;font-size:13px;margin-left:12px">'
        f'Last updated: {ts}</span>'
        '</div>\n\n    '
    )
    return html.replace(
        '<input type="text" class="search-box"',
        controls + '<input type="text" class="search-box"',
    )


@app.route('/')
def dashboard():
    now = time.time()
    if _cache['html'] is None or (now - _cache['time']) > CACHE_TTL:
        raw = fetch_dashboard()
        if raw is None:
            return Response(
                '<html><body style="background:#0f1117;color:#e1e4e8;'
                'font-family:sans-serif;padding:60px;text-align:center">'
                '<h1>No active sellers found for yesterday.</h1>'
                '<p style="color:#8b949e;margin-top:12px">'
                'Check your Redshift data or try again later.</p>'
                '</body></html>',
                content_type='text/html',
            )
        _cache['html'] = raw
        _cache['time'] = now

    html = inject_web_controls(
        _cache['html'], datetime.fromtimestamp(_cache['time'])
    )
    return Response(html, content_type='text/html')


@app.route('/refresh')
def refresh():
    """Force a fresh query (bypasses cache)."""
    _cache['html'] = None
    _cache['time'] = 0
    return redirect('/')


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8080))
    print(f"Ads.txt Dashboard running at http://localhost:{port}")
    app.run(host='0.0.0.0', port=port)
