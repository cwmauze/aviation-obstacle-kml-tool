import sys
import os
import json
import time
import zipfile
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import datetime
import re
import ijson
from bs4 import BeautifulSoup

# --- CONFIGURATION ---
DOF_URL = "https://www.faa.gov/air_traffic/flight_info/aeronav/digital_products/dof/"

# Exact FAA APT.txt Column Slices (0-indexed)
APT_COLS = {
    'id': (27, 31),
    'name': (133, 183),
    'lat': (523, 538), 
    'lon': (550, 565)  
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
}

def create_http_session():
    session = requests.Session()
    retry_strategy = Retry(
        total=5,
        connect=5,
        read=5,
        status=5,
        backoff_factor=1.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "OPTIONS", "POST"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session

SESSION = create_http_session()

def download_stream_with_retry(url, dest_path, headers=None, params=None, timeout=(15, 120), max_attempts=5, validate_zip=False):
    """Stream a file to disk with automatic retries on IncompleteRead, network drops, or corrupt ZIPs."""
    req_headers = headers or HEADERS
    last_err = None

    for attempt in range(1, max_attempts + 1):
        try:
            if os.path.exists(dest_path):
                os.remove(dest_path)

            with SESSION.get(url, headers=req_headers, params=params, stream=True, timeout=timeout) as resp:
                resp.raise_for_status()
                expected_len = resp.headers.get("Content-Length")
                content_encoding = resp.headers.get("Content-Encoding", "").lower()

                bytes_written = 0
                with open(dest_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
                            bytes_written += len(chunk)

                # Verify full payload arrived if Content-Length was provided on an uncompressed stream
                if expected_len and expected_len.isdigit() and content_encoding in ("", "identity"):
                    expected_int = int(expected_len)
                    if bytes_written < expected_int:
                        raise IOError(f"Truncated download: got {bytes_written} bytes, expected {expected_int} bytes")

            if validate_zip:
                with zipfile.ZipFile(dest_path) as z:
                    if not z.namelist():
                        raise zipfile.BadZipFile("Downloaded ZIP archive is empty")

            return dest_path

        except Exception as e:
            last_err = e
            if os.path.exists(dest_path):
                try:
                    os.remove(dest_path)
                except OSError:
                    pass
            if attempt < max_attempts:
                wait_s = min(30, 2 ** attempt)
                print(f"    > [!] Download attempt {attempt}/{max_attempts} failed ({e}). Retrying in {wait_s}s...")
                time.sleep(wait_s)

    raise RuntimeError(f"Failed to download {url} after {max_attempts} attempts: {last_err}")

def get_current_airac_cycle():
    base_date = datetime.date(2026, 1, 22) 
    today = datetime.date.today()
    delta = (today - base_date).days
    cycles_passed = delta // 28
    return base_date + datetime.timedelta(days=cycles_passed*28)

def get_dof_zip_url():
    response = SESSION.get(DOF_URL, headers=HEADERS, timeout=30)
    response.raise_for_status()
    
    soup = BeautifulSoup(response.text, 'html.parser')
    valid_links = []
    
    for link in soup.find_all('a', href=True):
        href = link['href']
        if 'dof' in href.lower() and href.lower().endswith('.zip'):
            full_url = href if href.startswith('http') else f"https://www.faa.gov{href}"
            valid_links.append(full_url)
            
    if valid_links:
        valid_links.sort()
        return valid_links[-1]
            
    match = re.search(r'["\']([^"\']*dof[^"\']*\.zip)["\']', response.text, re.IGNORECASE)
    if match:
        url = match.group(1)
        return url if url.startswith('http') else f"https://www.faa.gov{url}"
        
    raise Exception("Could not find a valid DOF ZIP link.")

def faa_to_decimal(s):
    if not s or s.strip() == "": return 0.0
    s = s.strip().upper()
    mult = -1 if ('S' in s or 'W' in s) else 1
    clean = s.replace('N','').replace('S','').replace('E','').replace('W','')
    parts = clean.split('-')
    try:
        if len(parts) >= 3:
            dd = float(parts[0]) + float(parts[1])/60 + float(parts[2])/3600
        else:
            dd = float(clean)
        return round(dd * mult, 6)
    except: 
        return 0.0

def parse_dof_dms(dms_str):
    dms_str = dms_str.strip()
    if not dms_str: return 0.0
    direction = dms_str[-1]
    parts = dms_str[:-1].split()
    if len(parts) != 3: return 0.0
    decimal = float(parts[0]) + (float(parts[1]) / 60.0) + (float(parts[2]) / 3600.0)
    if direction in ['S', 'W']: decimal = -decimal
    return decimal

def harvest_notams():
    CLIENT_ID = os.environ.get("FAA_CLIENT_ID")
    CLIENT_SECRET = os.environ.get("FAA_CLIENT_SECRET")
    
    if not CLIENT_ID or not CLIENT_SECRET:
        print("[!] NMS-API Credentials missing in environment. Aborting.")
        sys.exit(1)
    
    AUTH_URL = "https://api-nms.aim.faa.gov/v1/auth/token"
    NOTAM_URL = "https://api-nms.aim.faa.gov/nmsapi/v1/notams"

    print("[-] Fetching nationwide public NOTAMs via NMS-API...")
    processed_notams = []

    token = None
    for attempt in range(1, 5):
        try:
            auth_response = SESSION.post(
                AUTH_URL,
                data={"grant_type": "client_credentials"},
                auth=(CLIENT_ID, CLIENT_SECRET),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": "kml-obstacle-tool/2.0 (python-requests)"
                },
                timeout=30
            )
            auth_response.raise_for_status()
            token = auth_response.json().get("access_token")
            if not token:
                raise RuntimeError("Missing access_token in NMS-API response")
            break
        except Exception as e:
            if attempt < 4:
                wait_s = 2 ** attempt
                print(f"    > [!] NMS-API Auth attempt {attempt}/4 failed ({e}). Retrying in {wait_s}s...")
                time.sleep(wait_s)
            else:
                print(f"    > [!] NMS-API Authentication failed: {e}")
                sys.exit(1)

    headers = {
        "Authorization": f"Bearer {token}",
        "nmsResponseFormat": "GEOJSON",
        "User-Agent": "kml-obstacle-tool/2.0 (python-requests)"
    }
    params = {
        "classification": "DOMESTIC",
        "feature": "OBST"
    }
    
    lighting_words = ["LGT", "LIGHT", "UNLGTD", "UNLIT"]
    outage_words = ["OUT", "U/S", "UNMON", "UNLIT", "OBSCURED", "OTS", "O/S", "INOP", "UNLGTD"]

    for attempt in range(1, 5):
        try:
            processed_notams.clear()
            print("    > Streaming NOTAM payload to disk...")
            download_stream_with_retry(
                NOTAM_URL,
                "temp_notams.json",
                headers=headers,
                params=params,
                timeout=(15, 120),
                max_attempts=3,
                validate_zip=False
            )
                    
            print("    > Streamed successfully. Iterative parsing starting...")
            
            with open("temp_notams.json", "rb") as f:
                features = ijson.items(f, 'data.geojson.item')
                for feature in features:
                    props = feature.get("properties", {}).get("coreNOTAMData", {}).get("notam", {})
                    text = props.get("text", "").upper()
                    
                    has_obst = ("OBST" in text) or ("TWR" in text) or ("TOWER" in text)
                    has_lgt = any(w in text for w in lighting_words)
                    is_outage = any(w in text for w in outage_words)
                    
                    is_unlit_obstacle = has_obst and has_lgt and is_outage
                    
                    if is_unlit_obstacle:
                        geom_list = feature.get("geometry", {}).get("geometries", [])
                        point_geom = next((g for g in geom_list if g.get("type") == "Point"), None)
                        
                        if point_geom:
                            coords = point_geom.get("coordinates", [0.0, 0.0])
                            lon_val = round(float(coords[0]), 6)
                            lat_val = round(float(coords[1]), 6)
                            
                            agl_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:FT)?\s*AGL", text)
                            if agl_match:
                                agl_val = agl_match.group(1)
                            else:
                                backup_match = re.search(r"MSL\s*\(\s*(\d+(?:\.\d+)?)\s*(?:FT)?\s*\)", text)
                                agl_val = backup_match.group(1) if backup_match else "Unknown"
                            
                            processed_notams.append([
                                lat_val,
                                lon_val,
                                agl_val,
                                text
                            ])
                            
            if os.path.exists("temp_notams.json"):
                os.remove("temp_notams.json")
            break
                        
        except Exception as e:
            if os.path.exists("temp_notams.json"):
                try:
                    os.remove("temp_notams.json")
                except OSError:
                    pass
            if attempt < 4:
                wait_s = 2 ** attempt
                print(f"    > [!] NOTAM stream/parse attempt {attempt}/4 failed ({e}). Retrying in {wait_s}s...")
                time.sleep(wait_s)
            else:
                print(f"    > [!] API request or parsing failed: {e}")
                sys.exit(1)
         
    try:
        with open("notams.json", 'w') as f:
            json.dump(processed_notams, f, indent=2)
        print(f"    > Scraped and saved {len(processed_notams)} nationwide NOTAM obstacles to notams.json.")
        return len(processed_notams)
    except Exception as e:
        print(f"    > [!] Failed to save notams.json: {e}")
        sys.exit(1)

def get_nasr_candidate_urls(cycle_date):
    """Return prioritized candidate URLs for NASR APT.txt (preferring the ~10MB APT.zip over the ~260MB full subscription)."""
    candidates = []
    # Try current cycle, then previous 28-day cycle as a fallback if early in changeover window
    for c_date in (cycle_date, cycle_date - datetime.timedelta(days=28)):
        date_str = c_date.strftime("%Y-%m-%d")
        landing_url = f"https://www.faa.gov/air_traffic/flight_info/aeronav/aero_data/NASR_Subscription/{date_str}"
        try:
            page_resp = SESSION.get(landing_url, headers=HEADERS, timeout=30)
            if page_resp.ok:
                # 1. Prefer the standalone legacy APT.zip (~10 MB) containing APT.txt
                apt_match = re.search(r'href=["\']([^"\']*/APT\.zip)["\']', page_resp.text, re.IGNORECASE)
                if apt_match:
                    url = apt_match.group(1)
                    if not url.startswith("http"):
                        url = "https://www.faa.gov" + url
                    candidates.append((c_date, url))

                # 2. Fallback to the full 28-Day Subscription ZIP (~260 MB)
                full_match = re.search(r'href=["\']([^"\']*28DaySubscription[^"\']*\.zip)["\']', page_resp.text, re.IGNORECASE)
                if not full_match:
                    full_match = re.search(r'href=["\']([^"\']+\.zip)["\']', page_resp.text)
                if full_match:
                    url = full_match.group(1)
                    if not url.startswith("http"):
                        url = "https://www.faa.gov" + url
                    if (c_date, url) not in candidates:
                        candidates.append((c_date, url))
        except Exception as e:
            print(f"    > [!] Warning: could not fetch NASR landing page {landing_url}: {e}")

        # Direct deterministic URLs as additional fallbacks
        direct_apt = f"https://nfdc.faa.gov/webContent/28DaySub/{date_str}/APT.zip"
        if (c_date, direct_apt) not in candidates:
            candidates.append((c_date, direct_apt))

        if candidates:
            break

    return candidates
        
def process_data():
    obstacles = []
    airports = {}
    metadata = {"dof_date": "Unknown", "apt_count": 0, "obs_count": 0}

    print("[-] Fetching latest DOF ZIP...")
    try:
        dof_zip_url = get_dof_zip_url()
        print(f"[-] Downloading: {dof_zip_url}")
        
        download_stream_with_retry(
            dof_zip_url,
            "temp_dof.zip",
            headers=HEADERS,
            timeout=(15, 180),
            max_attempts=5,
            validate_zip=True
        )
                
        with zipfile.ZipFile("temp_dof.zip") as z:
            dat_filename = next(name for name in z.namelist() if name.upper().endswith('DOF.DAT'))
            with z.open(dat_filename) as f:
                for line_bytes in f:
                    line = line_bytes.decode('utf-8', errors='ignore')
                    
                    if line.startswith("  CURRENCY DATE ="):
                        metadata["dof_date"] = line.split("=")[1].strip()
                        
                    if len(line) < 100 or line.startswith("CUR") or line.startswith("-") or line.startswith("OAS") or line.startswith(" "):
                        continue
                    try:
                        agl_str = line[83:88].strip()
                        if not agl_str.isdigit(): continue
                        agl = int(agl_str)
                        if agl < 200: continue
                        
                        lat = parse_dof_dms(line[35:47])
                        lon = parse_dof_dms(line[48:61])
                        state = line[15:17].strip().upper() 
                        oas = line[0:9].strip()
                        
                        obstacles.append([oas, state, lat, lon, agl])
                    except:
                        continue
                        
        if os.path.exists("temp_dof.zip"):
            os.remove("temp_dof.zip")
            
        print(f"    > Parsed {len(obstacles)} Obstacles.")
    except Exception as e:
        print(f"[!] DOF Process failed: {e}")
        sys.exit(1)

    print("\n[-] Fetching latest NASR APT ZIP...")
    cycle_date = get_current_airac_cycle()
    metadata["apt_date"] = cycle_date.strftime("%m/%d/%y")
    
    try:
        candidates = get_nasr_candidate_urls(cycle_date)
        if not candidates:
            raise RuntimeError("Could not find any NASR ZIP links.")

        last_nasr_err = None
        for eff_date, zip_url in candidates:
            try:
                print(f"[-] Downloading: {zip_url}")
                download_stream_with_retry(
                    zip_url,
                    "temp_nasr.zip",
                    headers=HEADERS,
                    timeout=(15, 180),
                    max_attempts=5,
                    validate_zip=True
                )
                
                with zipfile.ZipFile("temp_nasr.zip") as z:
                    apt_file_info = next(f for f in z.infolist() if f.filename.endswith('APT.txt'))
                    with z.open(apt_file_info) as f:
                        for line_bytes in f:
                            line = line_bytes.decode('latin-1', errors='ignore')
                            if line.startswith("APT"):
                                loc_id = line[APT_COLS['id'][0]:APT_COLS['id'][1]].strip()
                                name_str = line[APT_COLS['name'][0]:APT_COLS['name'][1]].strip()
                                lat_str = line[APT_COLS['lat'][0]:APT_COLS['lat'][1]].strip()
                                lon_str = line[APT_COLS['lon'][0]:APT_COLS['lon'][1]].strip()
                                if loc_id and lat_str and lon_str:
                                    lat = faa_to_decimal(lat_str)
                                    lon = faa_to_decimal(lon_str)
                                    if lat != 0.0 and lon != 0.0:
                                        airports[loc_id] = {"name": name_str, "lat": lat, "lon": lon}
                                        
                if os.path.exists("temp_nasr.zip"):
                    os.remove("temp_nasr.zip")
                
                metadata["apt_date"] = eff_date.strftime("%m/%d/%y")
                print(f"    > Parsed {len(airports)} Airports/Heliports.")
                break
            except Exception as candidate_err:
                last_nasr_err = candidate_err
                print(f"    > [!] Candidate {zip_url} failed ({candidate_err}). Trying next candidate...")
                if os.path.exists("temp_nasr.zip"):
                    try:
                        os.remove("temp_nasr.zip")
                    except OSError:
                        pass

        if not airports:
            raise RuntimeError(f"All NASR candidates failed. Last error: {last_nasr_err}")
    except Exception as e:
        print(f"[!] NASR Process failed: {e}")
        sys.exit(1)

    print("\n[-] Compiling outputs...")
    
    if len(obstacles) > 0:
        with open("obstacles.json", 'w') as f:
            json.dump(obstacles, f, separators=(',', ':'))
        metadata["obs_count"] = len(obstacles)
        print(f"[-] Saved {len(obstacles)} obstacles.")
    else:
        print("[!] WARNING: No obstacles parsed. Skipping overwrite to protect existing data.")
        if os.path.exists("obstacles.json"):
            try:
                with open("obstacles.json", 'r') as f:
                    metadata["obs_count"] = len(json.load(f))
            except: pass
            
    if len(airports) > 0:
        with open("airports.json", 'w') as f:
            json.dump(airports, f, separators=(',', ':'))
        metadata["apt_count"] = len(airports)
        print(f"[-] Saved {len(airports)} airports.")
        
    notam_count = harvest_notams()
    
    metadata["notam_date"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%MZ")
    metadata["notam_count"] = notam_count
        
    with open("metadata.json", 'w') as f:
        json.dump(metadata, f)
        
    print("[-] Success. Database update complete.")

if __name__ == "__main__":
    process_data()
