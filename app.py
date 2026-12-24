import os, csv, re, time, threading, smtplib, ssl
from html import escape
from io import BytesIO
from email.message import EmailMessage
from functools import wraps
from collections import defaultdict
from dashboard_geo_index import build_geo_index

import requests
from flask import Flask, jsonify, render_template, request, redirect, url_for, session, flash
from werkzeug.security import check_password_hash
from dotenv import load_dotenv
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from postgres_voter_count import count_registered_voters

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, '.env'))

app = Flask(__name__)
app.secret_key = os.getenv('FLASK_SECRET_KEY', 'CHANGE-ME')

SIMULATION_BASE_URL = os.getenv('SIMULATION_BASE_URL', '').rstrip('/')
SIMULATION_DASHBOARD_API_KEY = os.getenv('SIMULATION_DASHBOARD_API_KEY', '').strip()
COUNTY_MAIN_FILENAME = os.getenv('COUNTY_MAIN_FILENAME', 'county_main.csv').strip()
AGENTS_LOGIN_FILENAME = os.getenv('AGENTS_LOGIN_FILENAME', 'agents_login.csv').strip()
CACHE_SECONDS = max(3, int(os.getenv('CACHE_SECONDS', '10')))
UPSTREAM_TIMEOUT_SECONDS = max(120.0, float(os.getenv('UPSTREAM_TIMEOUT_SECONDS', '120')))
AUTH_USERNAME = os.getenv('AUTH_USERNAME', '').strip()
AUTH_PASSWORD_HASH = os.getenv('AUTH_PASSWORD_HASH', '').strip()
# Test candidates for this county-based contest are registered in Kisumu.
# Keep this configurable for a later multi-county candidate catalogue.
CANDIDATE_DEFAULT_COUNTY = os.getenv('CANDIDATE_DEFAULT_COUNTY', 'Kisumu').strip()
SMTP_HOST = os.getenv('SMTP_HOST', '').strip()
SMTP_PORT = int(os.getenv('SMTP_PORT', '587') or 587)
SMTP_USERNAME = os.getenv('SMTP_USERNAME', '').strip()
SMTP_PASSWORD = os.getenv('SMTP_PASSWORD', '')
SMTP_FROM_EMAIL = os.getenv('SMTP_FROM_EMAIL', SMTP_USERNAME).strip()
SMTP_FROM_NAME = os.getenv('SMTP_FROM_NAME', '2027 Gubernatorial Nomination Results').strip()
SMTP_USE_TLS = os.getenv('SMTP_USE_TLS', 'true').strip().lower() in {'1','true','yes','on'}
SMTP_USE_SSL = os.getenv('SMTP_USE_SSL', 'false').strip().lower() in {'1','true','yes','on'}

_http = requests.Session()
_fetch_lock = threading.Lock()
_cache = {'snapshot': None, 'snapshot_at': 0.0, 'last_error': ''}
_geo = None
_registered = None
_voter_count_cache = {}
_voter_count_cache_lock = threading.Lock()
VOTER_COUNT_CACHE_SECONDS = max(60, int(os.getenv('VOTER_COUNT_CACHE_SECONDS', '600')))


def norm(v):
    return re.sub(r'[-_\s]+', ' ', str(v or '').strip().lower()).strip()


def friendly(v):
    text = str(v or '').strip()
    return re.sub(r'\s+', ' ', re.sub(r'[_-]+', ' ', text)).title() if text else ''


def to_int(v):
    try:
        return int(float(str(v or '0').replace(',', '').strip()))
    except Exception:
        return 0

def format_vote_count(value):
    return 'Unavailable' if value is None else f'{value:,}'


def active_party_code():
    try:
        r=_http.get(SIMULATION_BASE_URL.rstrip('/')+'/api/party-branding',timeout=(3,8),headers={'Accept':'application/json'})
        code=str((r.json().get('brand') or {}).get('code') or 'ODM').upper() if r.ok else 'ODM'
    except Exception: code='ODM'
    return code if code in {'ODM','UDA'} else 'ODM'

def membership_registered(snapshot, county='', constituency='', ward='', poll_station=''):
    def authoritative_count(selected_constituency='', selected_ward='', selected_station=''):
        # Dashboard dropdowns use URL-safe keys such as west_pokot and
        # pokot_south.  The register stores human names with spaces.  Send the
        # human form so an exact register filter cannot silently miss rows.
        params = {
            'county': friendly(county),
            'constituency': friendly(selected_constituency),
            'ward': friendly(selected_ward),
            'polling_station': friendly(selected_station),
        }
        cache_key = tuple(norm(params[k]) for k in ('county', 'constituency', 'ward', 'polling_station'))
        now = time.time()
        with _voter_count_cache_lock:
            cached = _voter_count_cache.get(cache_key)
        if cached and now - cached['at'] <= VOTER_COUNT_CACHE_SECONDS:
            return cached['count']

        last_error = None
        for attempt in range(3):
            try:
                response = _http.get(
                    SIMULATION_BASE_URL.rstrip('/') + '/api/voters-register/count',
                    params=params,
                    headers={
                        'X-Dashboard-Key': SIMULATION_DASHBOARD_API_KEY,
                        'Accept': 'application/json',
                    },
                    timeout=(5, 120),
                )
                if response.status_code == 200:
                    payload = response.json()
                    if not payload.get('ok'):
                        raise RuntimeError(payload.get('error') or 'Voters Register count failed.')
                    count = to_int(payload.get('registered_voters'))
                    with _voter_count_cache_lock:
                        _voter_count_cache[cache_key] = {'count': count, 'at': time.time()}
                    return count
                last_error = RuntimeError(
                    'Voters Register count service returned HTTP ' + str(response.status_code) + '.'
                )
                if response.status_code not in (502, 503, 504):
                    break
            except Exception as exc:
                last_error = exc
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))

        # A temporary Render/upstream failure must not erase a count already
        # shown to election officials.  Use stale cache only after all retries.
        if cached:
            app.logger.warning('Using last successful Voters Register count after upstream failure: %s', last_error)
            return cached['count']
        raise last_error or RuntimeError('Voters Register count service did not respond.')

    try:
        if constituency or ward or poll_station:
            return authoritative_count(constituency, ward, poll_station)

        # County records contain legacy geography variations. The protected
        # Voters Register is authoritative at constituency level, so derive a
        # county total by summing every constituency in the selected county.
        # This also includes legacy Kobo members and applies the register's
        # National-ID deduplication rules.
        constituency_rows = list(
            load_geo().get('constituencies_ui', {}).get(norm(county), {}).values()
        )
        if constituency_rows:
            return sum(
                authoritative_count(str(item.get('value') or ''))
                for item in constituency_rows
            )
        return authoritative_count()
    except Exception as exc:
        app.logger.exception('Authoritative Voters Register count failed')
        raise RuntimeError(
            'Registered-voter count could not be read from the authoritative '
            'Voters Register service. Candidate results remain available.'
        ) from exc


def candidate_county(record):
    """Return the candidate's county across supported simulation feed formats."""
    record = record or {}
    for key in ('county', 'county_name', 'candidate_county', 'home_county', 'selected_county'):
        value = record.get(key)
        if value:
            return friendly(value)
    for container in ('location', 'electoral_area', 'geography'):
        nested = record.get(container)
        if isinstance(nested, dict):
            value = nested.get('county') or nested.get('county_name')
            if value:
                return friendly(value)
    return ''


def explicit_results_party(value):
    code = str(value or '').strip().upper()
    return code if code in ('ODM', 'UDA') else ''


def results_party_args():
    code = explicit_results_party(request.args.get('party_code'))
    return {'party_code': code} if code else {}


def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if AUTH_USERNAME and AUTH_PASSWORD_HASH and not session.get('dashboard_user'):
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Authentication required.'}), 401
            return redirect(url_for('login', **results_party_args()))
        return fn(*args, **kwargs)
    return wrapped


@app.route('/login', methods=['GET', 'POST'])
def login():
    if not AUTH_USERNAME or not AUTH_PASSWORD_HASH:
        return redirect(url_for('index', **results_party_args()))
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        if username == AUTH_USERNAME and check_password_hash(AUTH_PASSWORD_HASH, password):
            session['dashboard_user'] = username
            return redirect(url_for('index', **results_party_args()))
        flash('Invalid username or password.', 'error')
    return render_template('login.html')


@app.get('/logout')
def logout():
    session.clear()
    return redirect(url_for('login', **results_party_args()))


def load_geo():
    global _geo
    if _geo is not None:
        return _geo
    _geo = build_geo_index(os.path.join(BASE_DIR, COUNTY_MAIN_FILENAME))
    return _geo

    path = os.path.join(BASE_DIR, COUNTY_MAIN_FILENAME)
    with open(path, encoding='utf-8-sig', errors='replace', newline='') as f:
        rows = list(csv.DictReader(f))

    counties, constituencies, wards, stations, streams = {}, {}, {}, {}, {}
    for r in rows:
        kind, name = r.get('list_name', ''), r.get('name', '')
        if not name:
            continue
        item = {k: (v or '') for k, v in r.items()}
        if kind == 'county': counties[norm(name)] = item
        elif kind == 'constituency': constituencies[norm(name)] = item
        elif kind == 'ward': wards[norm(name)] = item
        elif kind == 'poll_station': stations[norm(name)] = item
        elif kind == 'poll_station_stream': streams[norm(name)] = item

    by_stream = {}
    counties_ui = {}
    constituencies_ui = defaultdict(dict)
    wards_ui = defaultdict(dict)
    expected_by_filter = defaultdict(list)

    for _, srow in streams.items():
        station = stations.get(norm(srow.get('poll_station_key')), {})
        ward = wards.get(norm(station.get('ward_key')), {})
        constituency = constituencies.get(norm(ward.get('constituency_key')), {})
        county = counties.get(norm(constituency.get('county_key')), {})
        geo = {
            'county': county.get('name', ''),
            'county_label': county.get('label') or friendly(county.get('name', '')),
            'constituency': constituency.get('name', ''),
            'constituency_label': constituency.get('label') or friendly(constituency.get('name', '')),
            'ward': ward.get('name', ''),
            'ward_label': ward.get('label') or friendly(ward.get('name', '')),
            'poll_station': station.get('name', ''),
            'stream': srow.get('name', ''),
        }
        skey = norm(geo['stream'])
        by_stream[skey] = geo

        ck, cok, wk = norm(geo['county']), norm(geo['constituency']), norm(geo['ward'])
        if ck:
            counties_ui[ck] = {'value': geo['county'], 'label': geo['county_label']}
        if ck and cok:
            constituencies_ui[ck][cok] = {'value': geo['constituency'], 'label': geo['constituency_label']}
        if ck and cok and wk:
            wards_ui[(ck, cok)][wk] = {'value': geo['ward'], 'label': geo['ward_label']}

        expected_by_filter[('', '', '')].append(skey)
        expected_by_filter[(ck, '', '')].append(skey)
        expected_by_filter[(ck, cok, '')].append(skey)
        expected_by_filter[(ck, cok, wk)].append(skey)

    _geo = {
        'by_stream': by_stream,
        'counties_ui': counties_ui,
        'constituencies_ui': constituencies_ui,
        'wards_ui': wards_ui,
        'expected_by_filter': expected_by_filter,
    }
    return _geo


def load_registered():
    global _registered
    if _registered is not None:
        return _registered
    idx = {}
    path = os.path.join(BASE_DIR, AGENTS_LOGIN_FILENAME)
    try:
        with open(path, encoding='utf-8-sig', errors='replace', newline='') as f:
            for r in csv.DictReader(f):
                stream = str(r.get('poll_station_name', '') or '').strip()
                if stream:
                    idx[norm(stream)] = to_int(r.get('total_registered_voters'))
    except Exception:
        pass
    _registered = idx
    return idx


def fetch_snapshot(force=False,party_code=''):
    party_code=str(party_code or active_party_code()).upper()
    now = time.time()
    if not force and _cache['snapshot'] is not None and _cache.get('party_code')==party_code and now - _cache['snapshot_at'] < CACHE_SECONDS:
        return _cache['snapshot']

    with _fetch_lock:
        now = time.time()
        if not force and _cache['snapshot'] is not None and _cache.get('party_code')==party_code and now - _cache['snapshot_at'] < CACHE_SECONDS:
            return _cache['snapshot']
        if not SIMULATION_BASE_URL or not SIMULATION_DASHBOARD_API_KEY:
            raise RuntimeError('Simulation dashboard connection is not configured.')
        try:
            r = _http.get(
                f'{SIMULATION_BASE_URL}/api/dashboard/governor',params={'party_code':party_code},
                headers={'X-Dashboard-Key': SIMULATION_DASHBOARD_API_KEY},
                timeout=(3.0, UPSTREAM_TIMEOUT_SECONDS),
            )
            if not r.ok:
                raise RuntimeError(f'Simulation API HTTP {r.status_code}')
            data = r.json()
            _cache['snapshot'] = data
            _cache['party_code'] = party_code
            _cache['snapshot_at'] = time.time()
            _cache['last_error'] = ''
            return data
        except Exception as exc:
            _cache['last_error'] = str(exc)
            if _cache['snapshot'] is not None and _cache.get('party_code')==party_code:
                return _cache['snapshot']
            raise RuntimeError(f'Voting simulation is temporarily unavailable: {exc}')


def unaccounted_vote_count(stream):
    """Return the shortfall reported by the feed, or derive it from complete totals."""
    if 'issued_without_counted_vote' in stream:
        value = stream['issued_without_counted_vote']
        return None if value is None else max(0, to_int(value))
    if stream.get('participants') is None or stream.get('candidate_selections') is None:
        return None
    return max(0, to_int(stream['participants']) - to_int(stream['candidate_selections']))


def filtered_license_counts(snapshot, county, constituency, ward):
    areas = snapshot.get('license_areas')
    if areas is None:
        return None
    counts = dict.fromkeys(('issued', 'used', 'pending', 'unused'), 0)
    filters = {'county': county, 'constituency': constituency, 'ward': ward}
    for area in areas:
        if any(value and norm(area.get(field)) != norm(value) for field, value in filters.items()):
            continue
        for key in counts:
            counts[key] += to_int(area.get(key))
    return counts


def build_summary(county='', constituency='', ward='',party_code=''):
    party_code=str(party_code or active_party_code()).upper();snap = fetch_snapshot(party_code=party_code)
    geo = load_geo()

    key = (norm(county), norm(constituency), norm(ward))
    expected = geo['expected_by_filter'].get(key, [])
    stream_rows = snap.get('streams') or []

    candidate_names = {}
    candidate_counties = {}
    candidate_votes = defaultdict(int)
    candidate_selections = participants = unaccounted_votes = unknown_discrepancies = 0
    electronic_votes = paper_votes = 0
    vote_split_known = True
    opened = closed = 0
    last_updated = ''

    for c in snap.get('candidates') or []:
        cid = str(c.get('candidate_id', '') or '')
        if cid:
            candidate_names[cid] = c.get('name') or cid
            candidate_counties[cid] = candidate_county(c) or friendly(CANDIDATE_DEFAULT_COUNTY)

    for row in stream_rows:
        if county and norm(row.get('county')) != norm(county):
            continue
        if constituency and norm(row.get('constituency')) != norm(constituency):
            continue
        if ward and norm(row.get('ward')) != norm(ward):
            continue
        status = str(row.get('status') or '').upper()
        if status in {'OPEN', 'CLOSED'}: opened += 1
        if status == 'CLOSED': closed += 1
        if status != 'CLOSED':
            continue
        stream_total = to_int(row.get('candidate_selections'))
        candidate_selections += stream_total
        electronic = row.get('electronic_votes_cast')
        paper = row.get('paper_votes_cast')
        if stream_total:
            if electronic is None or paper is None or to_int(electronic) + to_int(paper) != stream_total:
                vote_split_known = False
            else:
                electronic_votes += to_int(electronic)
                paper_votes += to_int(paper)
        participants += to_int(row.get('participants'))
        difference = unaccounted_vote_count(row)
        if difference is None:
            unknown_discrepancies += 1
        else:
            unaccounted_votes += difference
        names = row.get('candidate_names') or {}
        counties = row.get('candidate_counties') or {}
        for cid, n in (row.get('candidate_votes') or {}).items():
            candidate_names[cid] = names.get(cid) or candidate_names.get(cid) or cid
            candidate_counties[cid] = friendly(counties.get(cid)) or candidate_counties.get(cid, '')
            candidate_votes[cid] += to_int(n)
        t = row.get('closed_at') or row.get('opened_at') or ''
        if t > last_updated: last_updated = t

    registered = None
    register_warning = ''
    try:
        registered = membership_registered(snap, county, constituency, ward)
    except Exception as exc:
        # The electorate count and the submitted result feed are independent.
        # A register connection problem must never erase valid candidates,
        # votes, participation or stream statistics from the dashboard.
        register_warning = str(exc)
    expected_count = len(expected)
    not_started = max(0, expected_count - opened)
    total_votes_not_cast = max(0, registered - participants) if registered is not None else None

    candidates = []
    for cid in set(candidate_names) | set(candidate_votes):
        votes = candidate_votes.get(cid, 0)
        registered_county = candidate_counties.get(cid) or friendly(CANDIDATE_DEFAULT_COUNTY)
        # Governor candidates belong to one county. Do not manufacture a zero-vote
        # row for a Kisumu candidate when another county is selected.
        if county and norm(registered_county) != norm(county):
            continue
        candidates.append({
            'candidate_id': cid,
            'candidate': candidate_names.get(cid, cid),
            'county': registered_county or 'County Not Provided',
            'votes': votes,
            'share': round((votes / candidate_selections * 100), 2) if candidate_selections else 0,
        })
    candidates.sort(key=lambda x: (-x['votes'], x['candidate'].lower()))

    return {
        'party_code':party_code,'filters': {'county': county, 'constituency': constituency, 'ward': ward},
        'totals': {
            'registered_voters': registered,
            'candidate_selections': candidate_selections,
            'electronic_votes_cast': electronic_votes if vote_split_known else None,
            'paper_votes_cast': paper_votes if vote_split_known else None,
            'total_votes_cast': candidate_selections,
            'participants': participants,
            'unaccounted_votes': unaccounted_votes,
            'unaccounted_unknown_streams': unknown_discrepancies,
            'turnout_percent': round(participants / registered * 100, 2) if registered else None,
            'total_votes_not_cast': total_votes_not_cast,
        },
        'licenses': filtered_license_counts(snap, county, constituency, ward),
        'reporting': {
            'expected_streams': expected_count,
            'opened_streams': opened,
            'closed_streams': closed,
            'not_started_streams': not_started,
        },
        'candidates': candidates,
        'last_updated': last_updated,
        'data_age_seconds': max(0, int(time.time() - _cache['snapshot_at'])) if _cache['snapshot_at'] else None,
        'using_cached_snapshot': bool(_cache['last_error']),
        'warning': ' — '.join(part for part in (_cache['last_error'], register_warning) if part),
    }

def stream_license_key(row):
    area = tuple(
        re.sub(r'[^a-z0-9]+', '_', str(row.get(field) or '').lower()).strip('_')
        for field in ('county', 'constituency', 'ward', 'poll_station')
    )
    label = re.sub(r'[^a-z0-9]+', ' ', str(row.get('stream') or '').lower()).strip()
    slot = re.search(r'(?:^| )0*(\d+)$', label)
    return (*area, str(int(slot[1])) if slot else label)


def build_stream_status(county='', constituency='', ward='', submission_status='all', page=1, page_size=100,party_code='',license_status='all'):
    """Fast paginated stream submission view built from local hierarchy + cached live snapshot."""
    geo = load_geo()
    key = (norm(county), norm(constituency), norm(ward))
    expected = geo['expected_by_filter'].get(key, [])

    # Reuse the snapshot already loaded by the dashboard whenever possible so this
    # list does not create a second upstream request during normal page loading.
    snap = _cache.get('snapshot')
    if snap is None:
        snap = fetch_snapshot(party_code=party_code)

    live_by_geo = {}
    live_by_stream = {}
    for row in (snap.get('streams') or []):
        skey = norm(row.get('stream'))
        if not skey:
            continue
        gkey = (norm(row.get('county')), norm(row.get('constituency')), norm(row.get('ward')), norm(row.get('poll_station')), skey)
        live_by_geo[gkey] = row
        # Keep name-only fallback for older snapshots, but only as a fallback.
        live_by_stream.setdefault(skey, row)

    license_rows = snap.get('license_streams')
    license_by_stream = {stream_license_key(row): row['status'] for row in (license_rows or [])}
    wanted_license = str(license_status or 'all').strip().lower()
    if wanted_license not in {'all', 'issued', 'used', 'pending', 'unused', 'not_issued'}:
        wanted_license = 'all'

    wanted = str(submission_status or 'all').strip().lower()
    rows = []
    submitted_count = 0
    not_submitted_count = discrepancy_count = 0

    for skey in expected:
        g = geo['by_stream'].get(skey, {})
        gkey = (norm(g.get('county')), norm(g.get('constituency')), norm(g.get('ward')), norm(g.get('poll_station')), norm(g.get('stream') or skey))
        live = live_by_geo.get(gkey) or live_by_stream.get(skey, {})
        live_status = str(live.get('status') or '').strip().upper()
        submitted = live_status == 'CLOSED'
        difference = unaccounted_vote_count(live) if submitted else None
        has_discrepancy = difference is not None and difference > 0
        discrepancy_count += int(has_discrepancy)
        if submitted:
            submitted_count += 1
        else:
            not_submitted_count += 1

        if wanted == 'discrepancies' and not has_discrepancy:
            continue
        if wanted == 'submitted' and not submitted:
            continue
        if wanted == 'not_submitted' and submitted:
            continue

        stream_license = None
        if license_rows is not None:
            stream_license = license_by_stream.get(stream_license_key(g), 'not_issued')
        if wanted_license == 'issued' and stream_license not in {'used', 'pending', 'unused'}:
            continue
        if wanted_license not in {'all', 'issued'} and stream_license != wanted_license:
            continue

        rows.append({
            'county': g.get('county_label') or friendly(g.get('county')),
            'constituency': g.get('constituency_label') or friendly(g.get('constituency')),
            'ward': g.get('ward_label') or friendly(g.get('ward')),
            'poll_station': friendly(g.get('poll_station')),
            'stream': g.get('stream') or live.get('stream') or '',
            'submission_status': 'CLOSED & SUBMITTED' if submitted else 'NOT YET SUBMITTED',
            'license_status': stream_license,
            'unaccounted_votes': difference,
            'participants': live.get('participants') if submitted else None,
            'valid_votes': live.get('candidate_selections') if submitted else None,
            'operational_status': live_status if live_status in {'OPEN', 'CLOSED'} else 'NOT STARTED',
            'opened_at': live.get('opened_at') or '',
            'closed_at': live.get('closed_at') or '',
        })

    rows.sort(key=lambda r: (
        norm(r['county']), norm(r['constituency']), norm(r['ward']),
        norm(r['poll_station']), norm(r['stream'])
    ))

    try:
        page = max(1, int(page))
    except Exception:
        page = 1
    try:
        page_size = min(200, max(25, int(page_size)))
    except Exception:
        page_size = 100

    total_filtered = len(rows)
    total_pages = max(1, (total_filtered + page_size - 1) // page_size)
    if page > total_pages:
        page = total_pages
    start = (page - 1) * page_size
    page_rows = rows[start:start + page_size]

    return {
        'filters': {
            'county': county,
            'constituency': constituency,
            'ward': ward,
            'submission_status': wanted,
            'license_status': wanted_license,
        },
        'license_status_available': license_rows is not None,
        'counts': {
            'expected_streams': len(expected),
            'submitted': submitted_count,
            'not_submitted': not_submitted_count,
            'discrepancies': discrepancy_count,
            'filtered': total_filtered,
        },
        'page': page,
        'page_size': page_size,
        'total_pages': total_pages,
        'rows': page_rows,
        'snapshot_age_seconds': max(0, int(time.time() - _cache['snapshot_at'])) if _cache['snapshot_at'] else None,
    }


@app.get('/')
@login_required
def index():
    return render_template('index.html', auth_enabled=bool(AUTH_USERNAME and AUTH_PASSWORD_HASH),
                           results_party=explicit_results_party(request.args.get('party_code')))


@app.get('/api/summary')
@login_required
def api_summary():
    county = request.args.get('county', '').strip()
    if not county:
        return jsonify({'error': 'Select a county before loading results. National presentation is disabled for performance.'}), 400
    try:
        return jsonify(build_summary(county, request.args.get('constituency', ''), request.args.get('ward', ''),
                                          explicit_results_party(request.args.get('party_code'))))
    except Exception as exc:
        return jsonify({'error': str(exc)}), 503

@app.get('/api/stream-status')
@login_required
def api_stream_status():
    county = request.args.get('county', '').strip()
    if not county:
        return jsonify({'error': 'Select a county before loading stream results.'}), 400
    try:
        return jsonify(build_stream_status(
            county,
            request.args.get('constituency', ''),
            request.args.get('ward', ''),
            request.args.get('submission_status', 'all'),
            request.args.get('page', 1),
            request.args.get('page_size', 100),
            party_code=explicit_results_party(request.args.get('party_code')),
            license_status=request.args.get('license_status', 'all'),
        ))
    except Exception as exc:
        return jsonify({'error': str(exc)}), 503



def valid_email(value):
    value = str(value or '').strip()
    return bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value))


def build_results_pdf(summary):
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        rightMargin=16*mm, leftMargin=16*mm,
        topMargin=14*mm, bottomMargin=14*mm,
        title='Gubernatorial Candidate Results - Training Simulation Only'
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('TitleCenter', parent=styles['Title'], alignment=TA_CENTER, fontSize=16, leading=20, spaceAfter=6)
    notice_style = ParagraphStyle('Notice', parent=styles['Normal'], alignment=TA_CENTER, fontSize=9, leading=12, textColor=colors.HexColor('#A14E00'), spaceAfter=10)
    meta_style = ParagraphStyle('Meta', parent=styles['Normal'], fontSize=9, leading=12, spaceAfter=10)
    story = [
        Paragraph('2027 Gubernatorial Nomination Results', title_style),
        Paragraph('<b>TRAINING / SIMULATION ONLY — NON-BINDING</b>', notice_style),
    ]
    f = summary.get('filters') or {}
    county = friendly(f.get('county')) or 'All Counties'
    constituency = friendly(f.get('constituency')) or 'All Constituencies'
    ward = friendly(f.get('ward')) or 'All Wards'
    story.append(Paragraph(f'<b>County:</b> {county}<br/><b>Constituency:</b> {constituency}<br/><b>Ward:</b> {ward}', meta_style))
    totals = summary.get('totals') or {}
    reporting = summary.get('reporting') or {}
    story.append(Paragraph(
        f"<b>Total Votes Cast:</b> {to_int(totals.get('candidate_selections')):,} &nbsp;&nbsp; "
        f"<b>Electronic Votes Cast:</b> {format_vote_count(totals.get('electronic_votes_cast'))} &nbsp;&nbsp; "
        f"<b>Paper Votes Cast:</b> {format_vote_count(totals.get('paper_votes_cast'))}<br/>"
        f"<b>Participants:</b> {to_int(totals.get('participants')):,}<br/>"
        f"<b>Streams Closed:</b> {to_int(reporting.get('closed_streams')):,} / {to_int(reporting.get('expected_streams')):,}",
        meta_style
    ))
    data = [['Rank', 'Candidate', 'County', 'Votes', 'Share']]
    candidates = summary.get('candidates') or []
    if candidates:
        for i, row in enumerate(candidates, 1):
            data.append([
                str(i),
                Paragraph(escape(str(row.get('candidate') or '')), styles['Normal']),
                Paragraph(escape(str(row.get('county') or 'County Not Provided')), styles['Normal']),
                f"{to_int(row.get('votes')):,}",
                f"{row.get('share', 0)}%",
            ])
    else:
        data.append(['', 'No gubernatorial candidate selections yet.', '', '0', '0%'])
    table = Table(data, colWidths=[14*mm, 65*mm, 48*mm, 24*mm, 20*mm], repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND',(0,0),(-1,0),colors.HexColor('#F3F4F6')),
        ('TEXTCOLOR',(0,0),(-1,0),colors.black),
        ('FONTNAME',(0,0),(-1,0),'Helvetica-Bold'),
        ('FONTNAME',(0,1),(-1,-1),'Helvetica'),
        ('FONTSIZE',(0,0),(-1,-1),9),
        ('ALIGN',(0,0),(0,-1),'CENTER'),
        ('ALIGN',(3,1),(-1,-1),'RIGHT'),
        ('VALIGN',(0,0),(-1,-1),'MIDDLE'),
        ('GRID',(0,0),(-1,-1),0.35,colors.HexColor('#CCCCCC')),
        ('BOTTOMPADDING',(0,0),(-1,-1),6),
        ('TOPPADDING',(0,0),(-1,-1),6),
    ]))
    story += [table, Spacer(1, 8*mm), Paragraph('This report is generated from a training/simulation dashboard and does not constitute an official election result.', styles['Italic'])]
    doc.build(story)
    return buf.getvalue()


def send_results_email(recipient, pdf_bytes, summary):
    if not SMTP_HOST or not SMTP_FROM_EMAIL:
        raise RuntimeError('Email service is not configured on this dashboard.')
    f = summary.get('filters') or {}
    county = friendly(f.get('county')) or 'All Counties'
    constituency = friendly(f.get('constituency')) or 'All Constituencies'
    ward = friendly(f.get('ward')) or 'All Wards'
    candidate_lines = []
    for i, row in enumerate(summary.get('candidates') or [], 1):
        candidate_lines.append(
            f"{i}. {row.get('candidate') or ''} — {row.get('county') or 'County Not Provided'}: "
            f"{to_int(row.get('votes')):,} votes ({row.get('share', 0)}%)"
        )
    candidate_results = '\n'.join(candidate_lines) or 'No gubernatorial candidate selections yet.'
    msg = EmailMessage()
    msg['Subject'] = f'Gubernatorial Simulation Candidate Results — {county}'
    msg['From'] = f'{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>' if SMTP_FROM_NAME else SMTP_FROM_EMAIL
    msg['To'] = recipient
    msg.set_content(
        'Attached are the current 2027 Gubernatorial Simulation Candidate Results.\n\n'
        'TRAINING / SIMULATION ONLY — NON-BINDING\n'
        f'County: {county}\nConstituency: {constituency}\nWard: {ward}\n\n'
        f'Candidate Results:\n{candidate_results}\n\n'
        'This dashboard is for training and simulation only and does not constitute an official election result.'
    )
    safe_county = re.sub(r'[^A-Za-z0-9_-]+', '_', county).strip('_') or 'All_Counties'
    msg.add_attachment(pdf_bytes, maintype='application', subtype='pdf', filename=f'Gubernatorial_Simulation_Results_{safe_county}.pdf')
    if SMTP_USE_SSL:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30, context=context) as server:
            if SMTP_USERNAME:
                server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(msg)
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.ehlo()
            if SMTP_USE_TLS:
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
            if SMTP_USERNAME:
                server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(msg)


@app.post('/api/email-results')
@login_required
def api_email_results():
    try:
        payload = request.get_json(silent=True) or {}
        if not str(payload.get('county') or '').strip():
            return jsonify({'error':'Select a county before emailing results.'}), 400
        recipient = str(payload.get('recipient') or '').strip()
        if not valid_email(recipient):
            return jsonify({'error': 'Enter a valid recipient email address.'}), 400
        summary = build_summary(payload.get('county',''), payload.get('constituency',''), payload.get('ward',''),
                                explicit_results_party(payload.get('party_code')))
        pdf_bytes = build_results_pdf(summary)
        send_results_email(recipient, pdf_bytes, summary)
        return jsonify({'ok': True, 'message': f'Results PDF emailed to {recipient}.'})
    except Exception as exc:
        app.logger.exception('Email results failed')
        return jsonify({'error': str(exc)}), 500

@app.get('/api/counties')
@login_required
def api_counties():
    rows = list(load_geo()['counties_ui'].values())
    return jsonify(sorted(rows, key=lambda x: x['label']))


@app.get('/api/constituencies')
@login_required
def api_constituencies():
    ck = norm(request.args.get('county', ''))
    rows = list(load_geo()['constituencies_ui'].get(ck, {}).values())
    return jsonify(sorted(rows, key=lambda x: x['label']))


@app.get('/api/wards')
@login_required
def api_wards():
    ck = norm(request.args.get('county', ''))
    cok = norm(request.args.get('constituency', ''))
    rows = list(load_geo()['wards_ui'].get((ck, cok), {}).values())
    return jsonify(sorted(rows, key=lambda x: x['label']))


@app.post('/api/refresh')
@login_required
def api_refresh():
    try:
        fetch_snapshot(force=True, party_code=explicit_results_party(request.args.get('party_code')))
        return jsonify({'success': True})
    except Exception as exc:
        return jsonify({'success': False, 'error': str(exc)}), 503


@app.get('/health')
def health():
    # Never call the upstream simulation from health checks.
    return jsonify({'ok': True, 'service': 'gubernatorial-simulation-dashboard-fresh'})


# Load local CSV indexes once at worker startup. This is local-only and avoids
# expensive parsing during the first browser request.
try:
    load_geo()
    load_registered()
except Exception:
    pass

from system_usage import install_usage_tracking

install_usage_tracking(app,('governor',),lambda response: {'governor'} if session.get("dashboard_user") else set())

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', '5000')))
