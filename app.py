

from flask_cors import CORS
from flask import Flask, request, jsonify, render_template  
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup
import base64, time, uuid, logging, sqlite3, json, re
from datetime import datetime, timedelta
from collections import defaultdict



logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__, template_folder='templates')
CORS(app)

# ============= CONFIGURATION =============
HC_BASE = "https://hcservices.ecourts.gov.in/hcservices"
DC_BASE = "https://services.ecourts.gov.in/ecourtindia_v6"

HC_BENCH_URL = f"{HC_BASE}/cases_qry/index_qry.php"
HC_CASE_TYPE_URL = f"{HC_BASE}/cases_qry/index_qry.php"
HC_CASE_STATUS_SEARCH = f"{HC_BASE}/cases_qry/index_qry.php"
HC_CASE_DETAILS_URL = f"{HC_BASE}/cases_qry/o_civil_case_history.php"
HC_CAUSE_LIST_URL = f"{HC_BASE}/cases_qry/index_qry.php"

HC_MAIN = f"{HC_BASE}/main.php"
HC_CAPTCHA = f"{HC_BASE}/securimage/securimage_show.php"
HC_SUBMIT = f"{HC_BASE}/cases_qry/index_qry.php"

DC_MAIN = f"{DC_BASE}/?p=home"
DC_CAPTCHA = f"{DC_BASE}/vendor/securimage/securimage_show.php"
DC_SUBMIT = f"{DC_BASE}/?p=cnr_status/searchByCNR/"


RATE_LIMIT = 10
RATE_WINDOW = 60
rate_tracker = defaultdict(list)

sessions = {}
SESSION_TIMEOUT = 900

# ============= DATABASE =============
def init_db():
    conn = sqlite3.connect('ecourts.db', check_same_thread=False)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS queries (
        id INTEGER PRIMARY KEY, court_type TEXT, case_input TEXT,
        captcha_input TEXT, response_data TEXT, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
        status TEXT
    )''')
    conn.commit()
    conn.close()

def save_query(court_type, case_input, captcha, response, status):
    try:
        conn = sqlite3.connect('ecourts.db', check_same_thread=False)
        c = conn.cursor()
        c.execute('''INSERT INTO queries (court_type, case_input, captcha_input, response_data, status)
                     VALUES (?, ?, ?, ?, ?)''',
                  (court_type, case_input, captcha, json.dumps(response), status))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"DB save error: {str(e)}")

init_db()

# ============= SESSION MANAGER =============
class SessionManager:
    def __init__(self, session_id, court_type):
        self.session_id = session_id
        self.court_type = court_type
        self.session = requests.Session()
        retries = Retry(total=3, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504])
        adapter = HTTPAdapter(max_retries=retries)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.created_at = datetime.now()
        self.expires_at = self.created_at + timedelta(seconds=SESSION_TIMEOUT)
        self.app_token = None

    def is_expired(self):
        return datetime.now() > self.expires_at

# ============= HELPERS =============
def get_real_headers(court_type, referer=None):
    if court_type == 'high_court':
        origin = "https://hcservices.ecourts.gov.in"
        ref = referer or HC_MAIN
    else:
        origin = "https://services.ecourts.gov.in"
        ref = referer or DC_MAIN

    return {
        'Accept': '*/*',
        'Accept-Encoding': 'gzip, deflate, br, zstd',
        'Accept-Language': 'en-GB,en-US;q=0.9,en;q=0.8',
        'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
        'Origin': origin,
        'Referer': ref,
        'Sec-Fetch-Dest': 'empty',
        'Sec-Fetch-Mode': 'cors',
        'Sec-Fetch-Site': 'same-origin',
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36',
        'X-Requested-With': 'XMLHttpRequest'
    }

def check_rate_limit(ip):
    now = time.time()
    rate_tracker[ip] = [t for t in rate_tracker[ip] if now - t < RATE_WINDOW]
    if len(rate_tracker[ip]) >= RATE_LIMIT:
        return False
    rate_tracker[ip].append(now)
    return True

def cleanup_expired_sessions():
    expired = [sid for sid, sess in list(sessions.items()) if sess.is_expired()]
    for sid in expired:
        try:
            sessions[sid].session.close()
        except:
            pass
        del sessions[sid]

def extract_app_token(html_text):
    """Extract app_token from HTML"""
    soup = BeautifulSoup(html_text, 'html.parser')
    token_input = soup.find('input', {'name': 'app_token'})
    if token_input and token_input.get('value'):
        return token_input.get('value')
    
    match = re.search(r'name="app_token"\s+value="([a-f0-9]{64})"', html_text)
    if match:
        return match.group(1)
    
    return None

# ============= ROUTES =============
@app.route('/')
def home():
    return render_template('index.html')

@app.route('/hc-advanced')
def hc_advanced():
    return render_template('hc_advanced.html')


# @app.route('/hc-features')
# def hc_features():
#     return render_template('hc_features.html')

@app.route('/api/health', methods=['GET'])
def health():
    return jsonify({'status': 'healthy', 'sessions': len(sessions)})

@app.route('/api/init-session/<court_type>', methods=['GET'])
def init_session(court_type):
    try:
        if not check_rate_limit(request.remote_addr):
            return jsonify({'success': False, 'error': 'Rate limit exceeded'}), 429

        cleanup_expired_sessions()
        time.sleep(0.5)

        session_id = str(uuid.uuid4())
        session_mgr = SessionManager(session_id, court_type)

        main_url = HC_MAIN if court_type == 'high_court' else DC_MAIN
        captcha_url = HC_CAPTCHA if court_type == 'high_court' else DC_CAPTCHA

        logger.info(f"Initializing {court_type} session {session_id}")

        main_resp = session_mgr.session.get(main_url, headers=get_real_headers(court_type), timeout=10)
        if main_resp.status_code != 200:
            return jsonify({'success': False, 'error': 'Failed to connect to e-courts'}), 500

        # Extract app_token for District Court on init
    # Extract app_token for District Court on init
        if court_type == 'district_court':
            try:
                search_resp = session_mgr.session.get(
                DC_SUBMIT, 
                headers=get_real_headers('district_court'),
                timeout=10,
                allow_redirects=True
                )
        
        # Save response to file for inspection
                with open('dc_search_page.html', 'w', encoding='utf-8') as f:
                    f.write(search_resp.text)
                logger.info(f"DC search page saved. Looking for app_token...")
        
        # Try multiple patterns
                patterns = [
                    r'app_token["\']?\s*[:=]\s*["\']([a-f0-9]+)["\']',
                    r'app_token=([a-f0-9]+)',
                    r'name="app_token"\s+value="([a-f0-9]+)"'
                ]
        
                found_token = None
                for pattern in patterns:
                    match = re.search(pattern, search_resp.text)
                    if match:
                        found_token = match.group(1)
                        logger.info(f"Token found with pattern: {found_token[:20]}...")
                    break
        
                if not found_token:
                    logger.error("NO TOKEN FOUND IN RESPONSE. Check dc_search_page.html")
                else:
                    session_mgr.app_token = found_token
            
            except Exception as e:
                logger.error(f"Error: {str(e)}", exc_info=True)
        time.sleep(0.3)

        captcha_resp = session_mgr.session.get(captcha_url, headers=get_real_headers(court_type, main_url), timeout=10)
        if captcha_resp.status_code != 200:
            return jsonify({'success': False, 'error': 'Failed to fetch captcha'}), 500

        captcha_b64 = base64.b64encode(captcha_resp.content).decode('utf-8')
        sessions[session_id] = session_mgr

        logger.info(f"Session {session_id} initialized successfully")
        return jsonify({
            'success': True,
            'session_id': session_id,
            'captcha_image': f"data:image/png;base64,{captcha_b64}",
            'expires_at': session_mgr.expires_at.isoformat()
        })

    except Exception as e:
        logger.error(f"Error in init_session: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': 'Internal error'}), 500

@app.route('/api/submit-case', methods=['POST'])
def submit_case():
    try:
        data = request.json or {}
        session_id = data.get('session_id')
        court_type = data.get('court_type')
        case_input = data.get('case_input')
        captcha = data.get('captcha')

        if not all([session_id, court_type, case_input, captcha]):
            return jsonify({'success': False, 'error': 'Missing required fields'}), 400

        if session_id not in sessions:
            return jsonify({'success': False, 'error': 'Invalid session'}), 401

        session_mgr = sessions[session_id]
        if session_mgr.is_expired():
            sessions.pop(session_id, None)
            return jsonify({'success': False, 'error': 'Session expired'}), 401

        if not check_rate_limit(request.remote_addr):
            return jsonify({'success': False, 'error': 'Rate limit exceeded'}), 429

        time.sleep(1)

        # For District Court, fetch fresh token before submission
        if court_type == 'district_court':
            try:
                search_page = session_mgr.session.get(DC_SUBMIT, headers=get_real_headers('district_court'), timeout=10)
                fresh_token = extract_app_token(search_page.text)
                if fresh_token:
                    session_mgr.app_token = fresh_token
                    logger.info(f"DC fresh token: {fresh_token[:20]}...")
                else:
                    logger.warning(f"Could not extract fresh DC token, using stored token")
            except Exception as e:
                logger.warning(f"Failed to fetch fresh token: {str(e)}, using stored token")

        # Build form data
        if court_type == 'high_court':
            form_data = {
                'captcha': captcha,
                'cino': case_input.strip().upper(),
                'appFlag': 'web',
                'action_code': 'fetchStateDistCourtNew',
                'caseStatusSearchType': 'CNRNumber'
            }
            submit_url = HC_SUBMIT
        else:
            form_data = {
                'cino': case_input.strip().upper(),
                'fcaptcha_code': captcha,
                'app_token': session_mgr.app_token or '',
                'ajax_req': 'true'
            }
            submit_url = DC_SUBMIT

        logger.info(f"Submitting {court_type} case: {case_input} with token: {session_mgr.app_token[:20] if session_mgr.app_token else 'EMPTY'}...")

        resp = session_mgr.session.post(
            submit_url,
            data=form_data,
            headers=get_real_headers(court_type),
            timeout=20,
            allow_redirects=True
        )

        logger.info(f"Response status: {resp.status_code}")
        logger.info(f"Response length: {len(resp.text)}")

        if resp.status_code != 200 or 'error' in resp.text.lower():
            with open('dc_submit_response.html', 'w', encoding='utf-8') as f:
                f.write(resp.text)
            logger.error("Submit failed - response saved to dc_submit_response.html")

            if resp.status_code != 200:
                save_query(court_type, case_input, captcha, {}, 'failed')
                logger.error(f"Submit failed with status {resp.status_code}")
                return jsonify({'success': False, 'error': 'Request failed'}), 500

    
      
        # Parse response
        html_content = ""
        if 'application/json' in resp.headers.get('Content-Type', ''):
            try:
                json_resp = resp.json()
                
                # Check if we have actual data
                has_data = any(key in json_resp for key in ['casetype_list', 'div_case_details', 'div_fir', 'div_history'])
                
                if not has_data:
                    logger.warning(f"DC API returned no data keys")
                    logger.warning(f"Response keys: {list(json_resp.keys())}")
                    save_query(court_type, case_input, captcha, {}, 'invalid_captcha')
                    return jsonify({'success': False, 'error': 'Invalid captcha or no results found'}), 400

                # Combine all relevant HTML fragments
                html_parts = []
                for key in ['casetype_list', 'div_case_details', 'div_fir', 'div_history', 'div_order', 'div_transfer']:
                    if key in json_resp and isinstance(json_resp[key], str):
                        # Unescape the HTML
                        html = json_resp[key]
                        html = html.replace('\\/', '/')  # Fix escaped slashes
                        html = html.replace('\\"', '"')  # Fix escaped quotes
                        html = html.replace('\\n', '\n')  # Fix newlines
                        html = html.replace('\\t', '\t')  # Fix tabs
                        html_parts.append(html)

                html_content = "\n".join(html_parts)
                
                # Save for debugging
                with open('dc_parsed_response.html', 'w', encoding='utf-8') as f:
                    f.write(html_content)
                logger.info("Parsed HTML saved to dc_parsed_response.html")
                
            except Exception as e:
                logger.error(f"JSON parsing error: {str(e)}")
                html_content = resp.text
        else:
            html_content = resp.text


        # Check for errors
        if not html_content or 'invalid captcha' in html_content.lower() or 'no record' in html_content.lower():
            save_query(court_type, case_input, captcha, {}, 'invalid_captcha')
            return jsonify({'success': False, 'error': 'Invalid captcha or no results found'}), 400

        # Extract data
        # Extract data
                # --- Normalize HTML before parsing ---
        html_content = (
        html_content
            .replace('\\/', '/')
            .replace('<\\/', '</')
            .replace('\\"', '"')
            .replace('\\n', '')
            .replace('\\t', '')
            .replace('\r', '')
       )
        # sometimes the API returns flattened tags without < or >
        # quick repair for missing <table>, <tr>, <td> starts
        import re
        html_content = re.sub(r'"\s*,\s*"', '" "', html_content)
        html_content = re.sub(r'\\+', '', html_content)


        # --- Parse the cleaned HTML ---
        # Extract data using appropriate function
        soup = BeautifulSoup(html_content, 'html.parser')

        if court_type == 'high_court':
            case_data = extract_hc_case_details(soup)
        else:
            case_data = extract_dc_case_details(soup)

        # Fallback for DC if main extraction failed
        if court_type == 'district_court' and (not case_data or len(case_data.keys()) < 3):
            logger.warning("[DC] Main extraction incomplete, trying fallback...")
            text = soup.get_text(" ", strip=True)
            fallback = {}
            
            # Your existing fallback regex code...
            match_hearing = re.search(r'For\s+(.*?)\s+Additional\s+Sessions\s+Judge', text)
            if match_hearing:
                fallback["Purpose"] = match_hearing.group(1).strip()
            # ... rest of fallback code ...
            
            if fallback:
                case_data = fallback

        if not case_data:
            save_query(court_type, case_input, captcha, {}, 'no_data')
            return jsonify({'success': False, 'error': 'No case details found'}), 404

        save_query(court_type, case_input, captcha, case_data, 'success')
        sessions.pop(session_id, None)

        logger.info(f"Case retrieved successfully: {case_input}")
        return jsonify({'success': True, 'data': case_data})

    except Exception as e:
        logger.error(f"Error in submit_case: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': 'Failed to process'}), 500

@app.route('/api/history', methods=['GET'])
def history():
    try:
        conn = sqlite3.connect('ecourts.db', check_same_thread=False)
        c = conn.cursor()
        c.execute('SELECT * FROM queries ORDER BY timestamp DESC LIMIT 20')
        rows = c.fetchall()
        conn.close()

        data = [{
            'id': row[0],
            'court_type': row[1],
            'case_input': row[2],
            'timestamp': row[5],
            'status': row[6]
        } for row in rows]

        return jsonify({'success': True, 'data': data})
    except Exception as e:
        logger.error(f"Error in history: {str(e)}")
        return jsonify({'success': False, 'error': 'Failed to fetch history'}), 500

@app.route('/api/download-pdf', methods=['POST'])
def download_pdf():
    try:
        data = request.json or {}
        pdf_url = data.get('pdf_url')

        if not pdf_url:
            return jsonify({'success': False, 'error': 'PDF URL required'}), 400

        resp = requests.get(pdf_url, headers=get_real_headers('high_court'), timeout=15)
        if resp.status_code != 200:
            return jsonify({'success': False, 'error': 'Download failed'}), 500

        pdf_b64 = base64.b64encode(resp.content).decode('utf-8')
        return jsonify({
            'success': True,
            'pdf': pdf_b64,
            'filename': pdf_url.split('/')[-1] or 'document.pdf'
        })

    except Exception as e:
        logger.error(f"Error downloading PDF: {str(e)}")
        return jsonify({'success': False, 'error': 'Download failed'}), 500
    



@app.route('/api/fill-hc-bench', methods=['POST'])
def fill_hc_bench():
    """Fetch benches for selected HC state"""
    try:
        data = request.json or {}
        state_code = data.get('state_code')
        session_id = data.get('session_id')

        if not state_code:
            return jsonify({'success': False, 'error': 'State code required'}), 400

        session_mgr = sessions.get(session_id)
        if not session_mgr:
            session_mgr = SessionManager(str(uuid.uuid4()), 'high_court')

        payload = {
            'action_code': 'fillHCBench',
            'state_code': state_code,
            'appFlag': 'web'
        }

        resp = session_mgr.session.post(
            HC_BENCH_URL,
            data=payload,
            headers=get_real_headers('high_court'),
            timeout=10
        )

        if resp.status_code != 200:
            return jsonify({'success': False, 'error': 'Failed to fetch benches'}), 500

        # Parse response format: "0~Select Bench#1~Jammu Wing#2~Srinagar Wing#"
        benches = []
        if resp.text:
            pairs = resp.text.split('#')
            for pair in pairs:
                if pair.strip():
                    parts = pair.split('~')
                    if len(parts) == 2:
                        benches.append({'value': parts[0].strip(), 'label': parts[1].strip()})

        logger.info(f"Benches fetched: {len(benches)}")
        return jsonify({'success': True, 'data': benches})

    except Exception as e:
        logger.error(f"Error in fill_hc_bench: {str(e)}")
        return jsonify({'success': False, 'error': 'Failed to fetch benches'}), 500

@app.route('/api/fill-hc-case-type', methods=['POST'])
def fill_hc_case_type():
    """Fetch case types for selected bench"""
    try:
        data = request.json or {}
        court_code = data.get('court_code')
        state_code = data.get('state_code')
        session_id = data.get('session_id')

        if not all([court_code, state_code]):
            return jsonify({'success': False, 'error': 'Court and state codes required'}), 400

        session_mgr = sessions.get(session_id)
        if not session_mgr:
            session_mgr = SessionManager(str(uuid.uuid4()), 'high_court')

        payload = {
            'action_code': 'fillCaseType',
            'court_code': court_code,
            'state_code': state_code,
            'appFlag': 'web'
        }

        resp = session_mgr.session.post(
            HC_CASE_TYPE_URL,
            data=payload,
            headers=get_real_headers('high_court'),
            timeout=10
        )

        if resp.status_code != 200:
            return jsonify({'success': False, 'error': 'Failed to fetch case types'}), 500

        # Parse similar format
        case_types = []
        if resp.text:
            pairs = resp.text.split('#')
            for pair in pairs:
                if pair.strip():
                    parts = pair.split('~')
                    if len(parts) == 2:
                        case_types.append({'value': parts[0].strip(), 'label': parts[1].strip()})

        logger.info(f"Case types fetched: {len(case_types)}")
        return jsonify({'success': True, 'data': case_types})

    except Exception as e:
        logger.error(f"Error in fill_hc_case_type: {str(e)}")
        return jsonify({'success': False, 'error': 'Failed to fetch case types'}), 500

@app.route('/api/search-hc-case-status', methods=['POST'])
def search_hc_case_status():
    """Search HC cases by case type and year"""
    try:
        data = request.json or {}
        session_id = data.get('session_id')
        state_code = data.get('state_code')
        court_code = data.get('court_code')
        case_type = data.get('case_type')
        search_year = data.get('search_year')
        captcha = data.get('captcha')
        status_filter = data.get('status_filter', 'Pending')  # Pending or Disposed

        if not all([session_id, state_code, court_code, case_type, search_year, captcha]):
            return jsonify({'success': False, 'error': 'Missing required fields'}), 400

        if session_id not in sessions:
            return jsonify({'success': False, 'error': 'Invalid session'}), 401

        session_mgr = sessions[session_id]
        if session_mgr.is_expired():
            sessions.pop(session_id, None)
            return jsonify({'success': False, 'error': 'Session expired'}), 401

        if not check_rate_limit(request.remote_addr):
            return jsonify({'success': False, 'error': 'Rate limit exceeded'}), 429

        time.sleep(1)

        form_data = {
            'action_code': 'showRecords',
            'court_code': court_code,
            'state_code': state_code,
            'caseStatusSearchType': 'CScaseType',
            'captcha': captcha,
            'case_type': case_type,
            'search_year': search_year,
            'f': status_filter,  # Pending or Disposed
            'appFlag': 'web'
        }

        logger.info(f"Searching HC cases: state={state_code}, court={court_code}, type={case_type}, year={search_year}, status={status_filter}")

        resp = session_mgr.session.post(
            HC_CASE_STATUS_SEARCH,
            data=form_data,
            headers=get_real_headers('high_court'),
            timeout=20,
            allow_redirects=True
        )

        if resp.status_code != 200:
            save_query('high_court', f"{case_type}/{search_year}", captcha, {}, 'failed')
            return jsonify({'success': False, 'error': 'Request failed'}), 500

        # Parse JSON response
        try:
            json_resp = resp.json()
            if 'con' not in json_resp:
                save_query('high_court', f"{case_type}/{search_year}", captcha, {}, 'no_data')
                return jsonify({'success': False, 'error': 'No cases found'}), 404

            # Parse the con array (it's JSON stringified)
      
    # Parse the con array - it might be a string or already parsed
            cases = []
            con_data = json_resp['con']
            
            if isinstance(con_data, list):
                if len(con_data) > 0:
                    # If first element is a string, parse it
                    if isinstance(con_data[0], str):
                        try:
                            cases = json.loads(con_data[0])
                        except json.JSONDecodeError:
                            cases = con_data
                    else:
                        cases = con_data
            elif isinstance(con_data, str):
                try:
                    cases = json.loads(con_data)
                except json.JSONDecodeError:
                    pass

            if not cases:
                save_query('high_court', f"{case_type}/{search_year}", captcha, {}, 'no_data')
                return jsonify({'success': False, 'error': 'No cases found'}), 404

            save_query('high_court', f"{case_type}/{search_year}", captcha, {'count': len(cases)}, 'success')
            sessions.pop(session_id, None)

            logger.info(f"Found {len(cases)} cases")
            return jsonify({'success': True, 'data': cases})

        except json.JSONDecodeError as e:
            logger.error(f"JSON decode error: {str(e)}")
            save_query('high_court', f"{case_type}/{search_year}", captcha, {}, 'parse_error')
            return jsonify({'success': False, 'error': 'Failed to parse response'}), 500

    except Exception as e:
        logger.error(f"Error in search_hc_case_status: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': 'Failed to process'}), 500

@app.route('/api/get-hc-case-details', methods=['POST'])
def get_hc_case_details():
    """Fetch full case details for a specific case"""
    try:
        data = request.json or {}
        session_id = data.get('session_id')
        state_code = data.get('state_code')
        court_code = data.get('court_code')
        case_no = data.get('case_no')
        cino = data.get('cino')

        if not all([state_code, court_code, case_no, cino]):
            return jsonify({'success': False, 'error': 'Missing required fields'}), 400

        session_mgr = sessions.get(session_id)
        if not session_mgr:
            session_mgr = SessionManager(str(uuid.uuid4()), 'high_court')

        form_data = {
            'court_code': court_code,
            'state_code': state_code,
            'case_no': case_no,
            'cino': cino,
            'appFlag': 'web'
        }

        logger.info(f"Fetching HC case details: {cino}")

        resp = session_mgr.session.post(
            HC_CASE_DETAILS_URL,
            data=form_data,
            headers=get_real_headers('high_court'),
            timeout=20,
            allow_redirects=True
        )

        if resp.status_code != 200:
            return jsonify({'success': False, 'error': 'Failed to fetch case details'}), 500

        soup = BeautifulSoup(resp.text, 'html.parser')
        case_data = extract_hc_case_details(soup)

        if not case_data:
            return jsonify({'success': False, 'error': 'No case details found'}), 404

        logger.info(f"Case details fetched for {cino}")
        return jsonify({'success': True, 'data': case_data})

    except Exception as e:
        logger.error(f"Error in get_hc_case_details: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': 'Failed to process'}), 500
    




# ============= PARSING =============
from bs4 import BeautifulSoup
import re
import logging

logger = logging.getLogger(__name__)

def extract_dc_case_details(soup):
    """Extract case details from District Court HTML response"""
    details = {}
    
    logger.info(f"[DC] Starting extraction...")
    
    # Find all tables
    all_tables = soup.find_all('table')
    logger.info(f"[DC] Found {len(all_tables)} tables")
    
    # Strategy 1: Case Details table (has Case Type, CNR, etc.)
    case_details_table = soup.find('table', class_='case_details_table')
    if not case_details_table:
        # Fallback: find by heading
        for table in all_tables:
            prev_heading = table.find_previous(['h2', 'h3'])
            if prev_heading and 'Case Details' in prev_heading.get_text():
                case_details_table = table
                logger.info("[DC] Found case details table by heading")
                break
    
    if case_details_table:
        logger.info("[DC] Parsing case details table...")
        rows = case_details_table.find_all('tr')
        for row in rows:
            cells = row.find_all('td')
            # Handle pairs: label, value
            for i in range(0, len(cells), 2):
                if i + 1 < len(cells):
                    label = cells[i].get_text(strip=True)
                    value = cells[i + 1].get_text(strip=True)
                    if label and value and label != value:
                        details[label] = value
    
    # Strategy 2: Petitioner table
    petitioner_table = soup.find('table', class_='Petitioner_Advocate_table')
    if petitioner_table:
        text = petitioner_table.get_text(separator='\n', strip=True)
        if text:
            details['Petitioner and Advocate'] = text
            logger.info("[DC] Found petitioner info")
    
    # Strategy 3: Respondent table
    respondent_table = soup.find('table', class_='Respondent_Advocate_table')
    if respondent_table:
        text = respondent_table.get_text(separator='\n', strip=True)
        if text:
            details['Respondent and Advocate'] = text
            logger.info("[DC] Found respondent info")
    
    # Strategy 4: FIR Details
    fir_table = soup.find('table', class_='FIR_details_table')
    if fir_table:
        rows = fir_table.find_all('tr')
        for row in rows:
            cells = row.find_all('td')
            if len(cells) >= 2:
                label = cells[0].get_text(strip=True)
                value = cells[1].get_text(strip=True)
                if label and value:
                    details[f'FIR {label}'] = value
        logger.info("[DC] Found FIR details")
    
    # Strategy 5: Case History table
    history_table = soup.find('table', class_='history_table')
    if history_table:
        rows = history_table.find_all('tr')
        if len(rows) > 1:
            headers = [th.get_text(strip=True) for th in rows[0].find_all(['th', 'td'])]
            if headers:
                history_data = [headers]
                for row in rows[1:]:
                    cells = [td.get_text(strip=True) for td in row.find_all('td')]
                    if cells and any(cells):
                        history_data.append(cells)
                if len(history_data) > 1:
                    details['Case History'] = history_data
                    logger.info(f"[DC] Found case history with {len(history_data)-1} entries")
    
    # Strategy 6: Orders table
    order_table = soup.find('table', class_='order_table')
    if order_table:
        rows = order_table.find_all('tr')
        if len(rows) > 1:
            headers = [th.get_text(strip=True) for th in rows[0].find_all(['th', 'td'])]
            if headers:
                order_data = [headers]
                for row in rows[1:]:
                    cells = [td.get_text(strip=True) for td in row.find_all('td')]
                    if cells and any(cells):
                        order_data.append(cells)
                if len(order_data) > 1:
                    details['Orders'] = order_data
                    logger.info(f"[DC] Found orders with {len(order_data)-1} entries")
    
    # Strategy 7: Transfer Details
    transfer_table = soup.find('table', class_='transfer_table')
    if transfer_table:
        rows = transfer_table.find_all('tr')
        if len(rows) > 1:
            headers = [th.get_text(strip=True) for th in rows[0].find_all(['th', 'td'])]
            if headers:
                transfer_data = [headers]
                for row in rows[1:]:
                    cells = [td.get_text(strip=True) for td in row.find_all('td')]
                    if cells and any(cells):
                        transfer_data.append(cells)
                if len(transfer_data) > 1:
                    details['Case Transfer Details'] = transfer_data
                    logger.info("[DC] Found transfer details")
    
    # Clean the data
    if not details:
        logger.warning("[DC] No details extracted")
        return None
    
    cleaned = {}
    for key, value in details.items():
        if isinstance(value, str):
            value = value.replace('\\/', '/').replace('\\n', ' ').replace('\\t', '')
            value = ' '.join(value.split())
            cleaned[key] = value
        elif isinstance(value, list):
            cleaned_table = []
            for row in value:
                cleaned_row = [cell.replace('\\/', '/').replace('\\n', ' ').replace('\\t', '') for cell in row]
                cleaned_row = [' '.join(cell.split()) for cell in cleaned_row]
                cleaned_table.append(cleaned_row)
            cleaned[key] = cleaned_table
        else:
            cleaned[key] = value
    
    logger.info(f"[DC] Extracted {len(cleaned)} fields")
    return cleaned


def extract_hc_case_details(soup):
    """Extract case details from High Court HTML response"""
    details = {}
    
    logger.info(f"[HC] Starting extraction...")
    
    # Find all tables
    all_tables = soup.find_all('table')
    logger.info(f"[HC] Found {len(all_tables)} tables")
    
    # HC uses different table structures - be more flexible
    
    # Strategy 1: Look for tables with case information (key-value pairs)
    for table_idx, table in enumerate(all_tables):
        logger.info(f"[HC] Analyzing table {table_idx}...")
        rows = table.find_all('tr')
        
        for row in rows:
            cells = row.find_all('td')
            
            # Two-column format: label | value
            if len(cells) == 2:
                label = cells[0].get_text(strip=True)
                value = cells[1].get_text(strip=True)
                
                # Skip empty or same values
                if label and value and label != value:
                    # Clean common prefixes
                    label = label.replace(':', '').strip()
                    details[label] = value
                    logger.info(f"[HC] Found: {label}")
            
            # Four-column format: label1 | value1 | label2 | value2
            elif len(cells) == 4:
                for i in range(0, 4, 2):
                    if i + 1 < len(cells):
                        label = cells[i].get_text(strip=True).replace(':', '').strip()
                        value = cells[i + 1].get_text(strip=True)
                        if label and value and label != value:
                            details[label] = value
                            logger.info(f"[HC] Found: {label}")
    
    # Strategy 2: Party names (often in specific sections)
    petitioner_section = soup.find(string=re.compile(r'Petitioner|Appellant', re.I))
    if petitioner_section:
        parent = petitioner_section.find_parent(['td', 'div', 'span'])
        if parent:
            next_cell = parent.find_next_sibling('td')
            if next_cell:
                details['Petitioner/Appellant'] = next_cell.get_text(strip=True)
                logger.info("[HC] Found petitioner")
    
    respondent_section = soup.find(string=re.compile(r'Respondent', re.I))
    if respondent_section:
        parent = respondent_section.find_parent(['td', 'div', 'span'])
        if parent:
            next_cell = parent.find_next_sibling('td')
            if next_cell:
                details['Respondent'] = next_cell.get_text(strip=True)
                logger.info("[HC] Found respondent")
    
    # Strategy 3: Case history/proceedings tables (multi-row data)
    for table in all_tables:
        rows = table.find_all('tr')
        if len(rows) > 2:  # Has header + data rows
            first_row = rows[0]
            headers = [cell.get_text(strip=True) for cell in first_row.find_all(['th', 'td'])]
            
            # Check if this looks like a proceedings/history table
            if any(keyword in ' '.join(headers).lower() for keyword in ['date', 'order', 'proceeding', 'hearing', 'business']):
                table_data = [headers]
                for row in rows[1:]:
                    cells = [cell.get_text(strip=True) for cell in row.find_all('td')]
                    if cells and any(cells):
                        table_data.append(cells)
                
                if len(table_data) > 1:
                    # Determine table type based on headers
                    if 'order' in ' '.join(headers).lower():
                        details['Orders/Proceedings'] = table_data
                        logger.info(f"[HC] Found orders table with {len(table_data)-1} entries")
                    else:
                        details['Case History'] = table_data
                        logger.info(f"[HC] Found history table with {len(table_data)-1} entries")
    
    # Clean the data
    if not details:
        logger.warning("[HC] No details extracted")
        return None
    
    cleaned = {}
    for key, value in details.items():
        if isinstance(value, str):
            value = ' '.join(value.split())
            cleaned[key] = value
        elif isinstance(value, list):
            cleaned_table = []
            for row in value:
                cleaned_row = [' '.join(cell.split()) for cell in row]
                cleaned_table.append(cleaned_row)
            cleaned[key] = cleaned_table
        else:
            cleaned[key] = value
    
    logger.info(f"[HC] Extracted {len(cleaned)} fields")
    return cleaned



@app.route('/api/get-hc-cause-list', methods=['POST'])
def get_hc_cause_list():
    """Fetch HC cause list for a specific date"""
    try:
        data = request.json or {}
        session_id = data.get('session_id')
        state_code = data.get('state_code')
        court_code = data.get('court_code')
        causelist_date = data.get('causelist_date')  # Format: DD-MM-YYYY
        captcha = data.get('captcha')
        selprevdays = data.get('selprevdays', '1')

        if not all([session_id, state_code, court_code, causelist_date, captcha]):
            return jsonify({'success': False, 'error': 'Missing required fields'}), 400

        if session_id not in sessions:
            return jsonify({'success': False, 'error': 'Invalid session'}), 401

        session_mgr = sessions[session_id]
        if session_mgr.is_expired():
            sessions.pop(session_id, None)
            return jsonify({'success': False, 'error': 'Session expired'}), 401

        if not check_rate_limit(request.remote_addr):
            return jsonify({'success': False, 'error': 'Rate limit exceeded'}), 429

        time.sleep(1)

        form_data = {
            'action_code': 'showCauseList',
            'flag': '',
            'selprevdays': selprevdays,
            'captcha': captcha,
            'state_code': state_code,
            'court_code': court_code,
            'caseStatusSearchType': 'CLcauselist',
            'appFlag': '',
            'causelist_date': causelist_date
        }

        logger.info(f"Fetching HC cause list: state={state_code}, court={court_code}, date={causelist_date}")

        resp = session_mgr.session.post(
            HC_CAUSE_LIST_URL,
            data=form_data,
            headers=get_real_headers('high_court'),
            timeout=20,
            allow_redirects=True
        )

        if resp.status_code != 200:
            save_query('high_court', f"CauseList/{causelist_date}", captcha, {}, 'failed')
            return jsonify({'success': False, 'error': 'Request failed'}), 500

        # Parse HTML table response
        soup = BeautifulSoup(resp.text, 'html.parser')
        
        # Extract cause list data from table
        cause_list = []
        table = soup.find('table')
        
        if table:
          rows = table.find_all('tr')
        if len(rows) > 1:
            headers = [th.get_text(strip=True) for th in rows[0].find_all(['th', 'td'])]

            for row in rows[1:]:
                cells = []
                for td in row.find_all('td'):
                    # If there's a link in the cell, extract its href
                    link = td.find('a')
                    if link and 'href' in link.attrs:
                        href = link['href']
                        # Ensure it's a full URL
                        if not href.startswith('http'):
                            href = f"https://hcservices.ecourts.gov.in/hcservices/cases/{href.lstrip('./')}"
                        cells.append(href)
                    else:
                        cells.append(td.get_text(strip=True))
                
                if cells:
                    row_dict = dict(zip(headers, cells))
                    cause_list.append(row_dict)

        
        if not cause_list:
            save_query('high_court', f"CauseList/{causelist_date}", captcha, {}, 'no_data')
            return jsonify({'success': False, 'error': 'No cause list found for this date'}), 404

        save_query('high_court', f"CauseList/{causelist_date}", captcha, {'count': len(cause_list)}, 'success')
        sessions.pop(session_id, None)

        logger.info(f"Found {len(cause_list)} cases in cause list")
        return jsonify({'success': True, 'data': cause_list, 'html': resp.text})

    except Exception as e:
        logger.error(f"Error in get_hc_cause_list: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'error': 'Failed to process'}), 500


@app.route('/api/get-state-codes', methods=['GET'])
def get_state_codes():
    """Return all HC state codes"""
    hc_states = [
        {"label": "Allahabad High Court", "value": "13"},
        {"label": "Bombay High Court", "value": "1"},
        {"label": "Calcutta High Court", "value": "16"},
        {"label": "Gauhati High Court", "value": "6"},
        {"label": "High Court for State of Telangana", "value": "29"},
        {"label": "High Court of Andhra Pradesh", "value": "2"},
        {"label": "High Court of Chhattisgarh", "value": "18"},
        {"label": "High Court of Delhi", "value": "26"},
        {"label": "High Court of Gujarat", "value": "17"},
        {"label": "High Court of Himachal Pradesh", "value": "5"},
        {"label": "High Court of Jammu and Kashmir", "value": "12"},
        {"label": "High Court of Jharkhand", "value": "7"},
        {"label": "High Court of Karnataka", "value": "3"},
        {"label": "High Court of Kerala", "value": "4"},
        {"label": "High Court of Madhya Pradesh", "value": "23"},
        {"label": "High Court of Manipur", "value": "25"},
        {"label": "High Court of Meghalaya", "value": "21"},
        {"label": "High Court of Orissa", "value": "11"},
        {"label": "High Court of Punjab and Haryana", "value": "22"},
        {"label": "High Court of Rajasthan", "value": "9"},
        {"label": "High Court of Sikkim", "value": "24"},
        {"label": "High Court of Tripura", "value": "20"},
        {"label": "High Court of Uttarakhand", "value": "15"},
        {"label": "Madras High Court", "value": "10"},
        {"label": "Patna High Court", "value": "8"}
    ]
    return jsonify({'success': True, 'data': hc_states})

if __name__ == '__main__':
    logger.info("Starting E-Courts API server...")
    app.run(debug=False, host='0.0.0.0', port=5000)