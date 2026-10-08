#main.py
import smtplib
import logging
import time
import os
import tempfile
import subprocess
import html
import platform
import sys
import multiprocessing
import random
import pandas as pd
from urllib.parse import unquote
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders
from email.header import Header

# Selenium
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from webdriver_manager.chrome import ChromeDriverManager

# Local modules
from config import SMTP_SERVER, SMTP_PORT, SENDER_EMAIL, SENDER_PASSWORD
from scraper import scrape_ubereats_store_dynamically, get_failure_reason
from excel_formatter import format_and_export_excel
from excel_formatter import deliver_report_via_email
from timezone_utils import determine_timezone_and_state, extract_store_id

# Phase 2 (Uber One) extended checks live in uberone.py and are OPTIONAL. The
# import is guarded so any problem loading it can never stop the Phase 1 scrape.
ENABLE_UBER_ONE = True
try:
    import uberone as _uberone
except Exception:
    _uberone = None

# On a LOGGED-IN run, tell the scraper to STOP wiping location cookies/storage
# before every store load. That cookie/storage reset is what was dumping the
# signed-in session ("about:blank then cookies gone"); it is unnecessary when
# signed in (status/hours are address-independent and "Delivery unavailable" is
# already ignored) and it would also erase the 2-mile/5-mile address we set for
# the Uber One checks. Phase-1-only runs leave this off, so nothing changes there.
if ENABLE_UBER_ONE and _uberone is not None:
    try:
        import scraper as _scraper_mod
        _scraper_mod.PRESERVE_SESSION = True
    except Exception:
        pass

# Logging Setup
logger = logging.getLogger()
logger.setLevel(logging.INFO)
# Anchor the log file next to the .exe (frozen) or this script, so it is
# always written to a known, writable location.
_log_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
file_handler = logging.FileHandler(os.path.join(_log_dir, "scraper.log"))
file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logger.addHandler(file_handler)
console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(logging.Formatter("%(message)s"))
logger.addHandler(console_handler)
# Keep the granular load/verify trail (logger name "scraper.loadwatch") in the
# log FILE only - the console output stays exactly as it was.
console_handler.addFilter(lambda record: record.name != "scraper.loadwatch")

def app_base_dir():
    # Folder where the .exe (when frozen) or this script lives. Used to find a
    # bundled chromedriver.exe shipped next to the program.
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


# A running Chrome locks the whole "User Data" folder (even one background/tray
# process), so opening the real profile fails with "session not created / Chrome
# instance exited". To keep this hands-off for a non-tech team, the tool can close
# Chrome itself before the run. Disable by setting env UE_CLOSE_CHROME=0, in which
# case the user must close Chrome manually.
AUTO_CLOSE_CHROME = str(os.environ.get("UE_CLOSE_CHROME", "1")).strip().lower() \
    not in ("0", "false", "no", "off")
_auto_close_state = {"warned": False}


def _chrome_is_running():
    """True if any chrome.exe / Chrome process is alive (it would hold the lock)."""
    try:
        if sys.platform.startswith("win"):
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq chrome.exe"],
                                 capture_output=True, text=True, timeout=10)
            return "chrome.exe" in (out.stdout or "").lower()
        name = "Google Chrome" if sys.platform == "darwin" else "chrome"
        out = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True, timeout=10)
        return bool((out.stdout or "").strip())
    except Exception:
        return False


def _close_chrome():
    """Force-close Chrome (all windows + background) so its profile lock releases."""
    try:
        if sys.platform.startswith("win"):
            subprocess.run(["taskkill", "/F", "/IM", "chrome.exe", "/T"],
                           capture_output=True, text=True, timeout=25)
        else:
            name = "Google Chrome" if sys.platform == "darwin" else "chrome"
            subprocess.run(["pkill", "-9", "-x", name], capture_output=True, timeout=25)
    except Exception as e:
        logging.warning(f"could not auto-close Chrome: {e}")


def _ensure_profile_free():
    """Make sure the real profile is not locked by a running Chrome before launch."""
    if not _chrome_is_running():
        return
    if AUTO_CLOSE_CHROME:
        if not _auto_close_state["warned"]:
            logging.warning("=" * 70)
            logging.warning("Chrome is OPEN and locks your profile, so the tool can't use it.")
            logging.warning("Closing Chrome in 10 seconds - SAVE anything important now.")
            logging.warning("(Your tabs reopen when you start Chrome again. To turn this off,")
            logging.warning(" set the environment variable UE_CLOSE_CHROME=0 and close Chrome yourself.)")
            logging.warning("=" * 70)
            time.sleep(10)
            _auto_close_state["warned"] = True
        _close_chrome()
        time.sleep(4)   # let Windows release the SingletonLock on the profile folder
        if _chrome_is_running():
            logging.error("Chrome is still running after the close attempt.")
            logging.error("Please quit Chrome fully (tray icon -> Exit) and run again. Exiting.")
            raise SystemExit(3)
    else:
        logging.error("=" * 70)
        logging.error("Chrome is running and locks your profile.")
        logging.error("Close ALL Chrome windows (including the background/tray process:")
        logging.error("Chrome menu -> Settings -> System -> turn OFF 'Continue running")
        logging.error("background apps', or right-click the tray icon -> Exit), then run again.")
        logging.error("=" * 70)
        raise SystemExit(3)


def get_chrome_driver():
    options = Options()
    options.add_argument('--window-size=1440,900')
    options.add_argument('--disable-blink-features=AutomationControlled')
    options.add_argument('--no-sandbox')
    options.add_argument('--disable-dev-shm-usage')
    options.add_argument('--disable-gpu')
    # Profile selection:
    #   * Uber One ON  -> the team member's REAL Chrome profile, opened IN PLACE
    #     (their actual Uber login, extensions, etc.), selected by the e-mail in
    #     input.xlsx. Nothing is copied/moved, so Chrome does NOT show "verify it's
    #     you". REQUIREMENT: all Chrome windows must be CLOSED first (Chrome locks
    #     an open profile). Resolved once in the preflight into _REAL_PROFILE.
    #   * Uber One OFF -> a throwaway profile; Phase 1 behaves EXACTLY as before.
    _profile_dir = None
    _profile_subdir = None
    if ENABLE_UBER_ONE and _uberone is not None and _REAL_PROFILE.get("resolved"):
        _profile_dir = _REAL_PROFILE["user_data"]      # the REAL "User Data" folder
        _profile_subdir = _REAL_PROFILE["profile_dir"] # e.g. "Default" / "Profile 1"
    if not _profile_dir:
        _profile_dir = tempfile.mkdtemp(prefix="ue_chrome_")
    options.add_argument(f'--user-data-dir={_profile_dir}')
    if _profile_subdir:
        options.add_argument(f'--profile-directory={_profile_subdir}')
        logging.info(f"Chrome profile (real, in place): {os.path.join(_profile_dir, _profile_subdir)}")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option('useAutomationExtension', False)

    # Real profile is locked by any running Chrome -> free it before launching.
    if _profile_subdir:
        _ensure_profile_free()

    # Driver resolution order (this is what fixes the .exe "chrome error"):
    #   1) a chromedriver.exe shipped NEXT TO the program  -> nothing to download,
    #      works offline / on locked-down client machines, no version pin to break.
    #   2) Selenium Manager (Selenium >= 4.6) -> auto-matches whatever Chrome the
    #      client actually has installed. No hardcoded "148.0.7778" to go stale.
    driver = None
    local_driver = os.path.join(app_base_dir(), "chromedriver.exe")
    def _launch():
        if os.path.exists(local_driver):
            logging.info(f"Using bundled chromedriver: {local_driver}")
            return webdriver.Chrome(service=Service(local_driver), options=options)
        return webdriver.Chrome(options=options)

    # A locked/real profile throws one of these; all mean "the profile is in use".
    _LOCK_HINTS = ("already in use", "user data directory", "cannot create",
                   "failed to create", "devtoolsactiveport", "crashed",
                   "session not created", "chrome instance exited",
                   "exited abnormally", "cannot connect to chrome")
    try:
        driver = _launch()
    except Exception as e:
        msg = str(e).lower()
        looks_locked = any(h in msg for h in _LOCK_HINTS)
        if _profile_subdir and looks_locked:
            # Real profile is locked by a running Chrome -> close it and retry once.
            logging.warning("Chrome instance exited (profile locked by a running Chrome).")
            _ensure_profile_free()
            try:
                driver = _launch()
            except Exception as e2:
                logging.error("=" * 70)
                logging.error("Chrome still could not open your profile after closing Chrome.")
                logging.error("Please quit Chrome fully (tray icon -> Exit, and turn off")
                logging.error("'Continue running background apps'), then run again. Exiting.")
                logging.error("=" * 70)
                raise SystemExit(3)
        else:
            logging.error(f"Chrome failed to start ({e}); retrying via Selenium Manager...")
            driver = webdriver.Chrome(options=options)

    driver.set_page_load_timeout(60)
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
        "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    })
    return driver


# One-time cache of whether the signed-in session is actually logged in. Login
# persists across the driver's session-heal restarts (same profile), so we only
# confirm it once per program run.
_u1_login = {"checked": False, "ok": False}

# The REAL Chrome profile to open in place (loaded by the preflight, used by
# get_chrome_driver). 'email' is read from input.xlsx before the gate runs.
_REAL_PROFILE = {"resolved": False, "user_data": None, "profile_dir": None, "email": None}

# Column names in input.xlsx that may carry the Chrome-profile e-mail. Dedicated
# names win; the report-recipient 'email' is the last-resort fallback.
_UBER_EMAIL_ALIASES = ["uber_email", "login_email", "chrome_email", "account_email",
                       "profile_email", "uber email", "login email", "email"]


def _resolve_uber_email(df):
    """First non-empty e-mail from the best-matching column in input.xlsx."""
    cols = {str(c).strip().lower(): c for c in df.columns}
    for alias in _UBER_EMAIL_ALIASES:
        if alias in cols:
            for val in df[cols[alias]].astype(str):
                v = val.strip()
                if v and v.lower() != "nan" and "@" in v:
                    return v, cols[alias]
    return None, None


def preflight_login_gate(first_url=None):
    """BEFORE any scraping: make sure the dedicated Chrome profile is signed in to
    Uber Eats. Sign in ONCE; it is remembered for every future run.

    The login check opens the FIRST store URL from input.xlsx directly (so the
    browser starts on the real page, not the Uber homepage); a logged-out profile
    on a store URL is redirected to Uber's sign-in, which is detected as not-logged-in.

      1. Open the dedicated profile and check the Uber session.
      2. Already logged in -> start the run.
      3. Not logged in -> open the Uber sign-in page and WAIT (without disturbing
         the window) while the user signs in by hand. Any 'verify it's you' /
         OTP / captcha is handled by the user right here, once. The session is
         then saved in the profile, so later runs skip straight to scraping.
      4. Still not signed in after the wait -> exit cleanly WITHOUT scraping.
    Only runs when Uber One is enabled; a Phase-1-only run needs no login.
    """
    if not ENABLE_UBER_ONE or _uberone is None:
        return

    LOGIN_WAIT_SECS = 600    # how long to wait for the one-time manual sign-in (10 min)
    POLL = 5
    logging.info("Checking Uber Eats login before starting...")
    try:
        driver = get_chrome_driver()      # the dedicated, persistent Chrome profile
    except Exception as e:
        logging.error(f"Uber One is ON but Chrome could not start for the login check: {e}")
        logging.error("Exiting without scraping. (Set ENABLE_UBER_ONE = False to run Phase 1 only.)")
        sys.exit(2)

    try:
        if _uberone.ensure_login(driver, first_url):
            logging.info("Uber Eats: already logged in. Starting the run.")
            _u1_login["checked"] = True
            _u1_login["ok"] = True
            return

        logging.warning("=" * 70)
        logging.warning("NOT logged in to Uber Eats (first-time setup for this profile).")
        logging.warning("A Chrome window is open at the Uber Eats sign-in page.")
        logging.warning(f"Please SIGN IN there now - complete any 'verify it's you' / OTP step.")
        logging.warning(f"The tool will WAIT up to {LOGIN_WAIT_SECS // 60} minutes and will NOT")
        logging.warning("touch the window while you sign in. Scraping starts automatically once")
        logging.warning("you are signed in, and this profile stays logged in for every future run.")
        logging.warning("=" * 70)
        for target in ("https://www.ubereats.com/login", "https://www.ubereats.com/"):
            try:
                driver.get(target); break
            except Exception:
                continue

        waited = 0
        while waited < LOGIN_WAIT_SECS:
            time.sleep(POLL); waited += POLL
            # While the browser is still on Uber's sign-in / auth pages the user
            # hasn't finished - do NOT navigate (that would wipe their half-typed
            # login). Just keep waiting quietly.
            try:
                if _uberone.is_on_login_flow(driver):
                    if waited % 60 == 0:
                        logging.info(f"...still waiting for sign-in ({waited // 60} min elapsed)")
                    continue
            except Exception:
                pass
            # The browser has LEFT the auth flow -> now it is safe to confirm a
            # real session (re-opens the first store URL to verify).
            try:
                if _uberone.ensure_login(driver, first_url):
                    logging.info("Login detected. This profile is now remembered. Starting the run.")
                    _u1_login["checked"] = True
                    _u1_login["ok"] = True
                    return
            except Exception:
                pass
            if waited % 60 == 0:
                logging.info(f"...still waiting for sign-in ({waited // 60} min elapsed)")

        logging.error("Still not logged in after waiting. Nothing was scraped.")
        logging.error("Sign in to Uber Eats (uberone.py --login) and run again. Exiting.")
        sys.exit(2)
    finally:
        try: driver.quit()
        except Exception: pass
        time.sleep(3)   # let Chrome release the profile before the run reopens it


def enrich_with_uber_one(driver, url, row, a2_col, a5_col):
    """SINGLE-VISIT Uber One: add U1 Icon / 2mile / 5mile using the SAME driver
    and visit that Phase 1 just used. Returns a dict to merge into the payload.

    Runs AFTER the Phase 1 scrape of a store, on the same logged-in browser, so
    each store is handled once. Phase 1 logic is untouched. Fully
    failure-isolated: any problem just marks the three columns.
    """
    out = {'U1 Icon': '', '2mile': '', '5mile': ''}
    if not ENABLE_UBER_ONE or _uberone is None:
        return out

    # login is normally confirmed by the preflight gate; this is a safety net.
    if not _u1_login["checked"]:
        try:
            _u1_login["ok"] = _uberone.ensure_login(driver)
        except Exception:
            _u1_login["ok"] = False
        _u1_login["checked"] = True
    if not _u1_login["ok"]:
        out['2mile'] = out['5mile'] = 'Login required'
        return out

    a2 = str(row.get(a2_col, '')).strip() if a2_col else ''
    a5 = str(row.get(a5_col, '')).strip() if a5_col else ''
    try:
        driver.get('about:blank'); driver.get(url); time.sleep(5)
        has_u1 = _uberone.detect_uber_one(driver)
        out['U1 Icon'] = 'U1icon_present' if has_u1 else ''
        if not has_u1:
            out['2mile'] = out['5mile'] = 'No Uber One'
            return out
        if a2 and a2.lower() != 'nan':
            _uberone.set_delivery_location(driver, a2)
            out['2mile'] = _uberone.check_availability(driver)
        else:
            out['2mile'] = 'No address'
        time.sleep(random.uniform(3, 6))
        driver.get(url); time.sleep(5)
        if a5 and a5.lower() != 'nan':
            _uberone.set_delivery_location(driver, a5)
            out['5mile'] = _uberone.check_availability(driver)
        else:
            out['5mile'] = 'No address'
        logging.info(f"U1 [{str(url)[-40:]}]: icon={out['U1 Icon'] or '-'} | "
                     f"2mi={out['2mile']} | 5mi={out['5mile']}")
    except Exception as e:
        logging.error(f"Uber One check failed for {url}: {e}")
        if not out['2mile']: out['2mile'] = 'Error'
        if not out['5mile']: out['5mile'] = 'Error'
    return out


if __name__ == "__main__":
    # CRITICAL for a PyInstaller build: without freeze_support(), a frozen
    # Windows .exe can relaunch itself in a loop (the "exe freezes / opens
    # many windows" symptom). Must be the first line under __main__.
    multiprocessing.freeze_support()
    # Run from the folder the .exe lives in, so input.xlsx / output folder
    # are found no matter where the user launches it from.
    os.chdir(app_base_dir())

    input_file = "input.xlsx"
    if not os.path.exists(input_file):
        logging.error("input.xlsx not found!")
        sys.exit(1)

    input_df = pd.read_excel(input_file)

    # Zip column detection: your input sheet's zip header may not be spelled
    # exactly "zipcode" (could be "Zip Code", "ZIP", "zip_code", etc). A
    # hardcoded exact-name lookup silently returns "" for every row when the
    # header doesn't match, which sends every single store to "Unknown
    # Timezone" -- looks like a formatting bug but is actually a missed column.
    ZIP_COLUMN_ALIASES = ['zipcode', 'zip code', 'zip_code', 'zip', 'postal code', 'postalcode', 'postal_code']
    zip_column = None
    for col in input_df.columns:
        if str(col).strip().lower() in ZIP_COLUMN_ALIASES:
            zip_column = col
            break
    if zip_column is None:
        logging.warning(
            f"No zip/postal code column found (columns present: {list(input_df.columns)}). "
            "Every store will show as 'Unknown Timezone' until the input sheet has a "
            "recognizable zip column (zipcode / zip code / zip / postal code)."
        )

    # --- Duplicate-row protection (pre-scrape) ---
    # Dedup input.xlsx by the store's stable Uber Eats ID (from the URL), so a
    # store listed twice in the sheet (copy-paste error, etc.) is only ever
    # scraped once per run. Without this, Chrome visits + scrapes the same
    # store twice - wasted time even though excel_formatter.py's own dedup
    # passes would clean the OUTPUT file anyway. Rows with a blank/unparseable
    # website_url are left alone here (not collapsed against each other) and
    # get skipped individually inside the scrape loop as before.
    if 'website_url' in input_df.columns:
        input_df['_dedup_store_id'] = input_df['website_url'].apply(extract_store_id)
        has_id = input_df['_dedup_store_id'].ne('')
        id_rows = input_df[has_id]
        blank_rows = input_df[~has_id]

        dupe_mask = id_rows.duplicated(subset='_dedup_store_id', keep=False)
        if dupe_mask.any():
            dupe_urls = sorted(id_rows.loc[dupe_mask, 'website_url'].astype(str).unique())
            logging.warning(
                f"Found {int(dupe_mask.sum())} duplicate row(s) in input.xlsx by store ID - "
                f"keeping only the first occurrence of each. Duplicated URLs: {dupe_urls}"
            )

        before_rows = len(input_df)
        id_rows = id_rows.drop_duplicates(subset='_dedup_store_id', keep='first')
        input_df = pd.concat([id_rows, blank_rows]).sort_index().drop(columns='_dedup_store_id')
        after_rows = len(input_df)
        logging.info(
            f"Loaded {after_rows} row(s) from input.xlsx "
            f"({before_rows - after_rows} duplicate store row(s) removed)"
        )

    # Phase 2 (Uber One) address columns - detected tolerantly, like the zip column.
    def _find_addr_col(cols, names):
        for c in cols:
            if str(c).strip().lower() in names:
                return c
        return None
    a2_column = _find_addr_col(input_df.columns, {'address_2mile', '2mile', 'address 2mile', 'addr_2mile'})
    a5_column = _find_addr_col(input_df.columns, {'address_5mile', '5mile', 'address 5mile', 'addr_5mile'})
    if ENABLE_UBER_ONE and _uberone is not None and not a2_column and not a5_column:
        logging.warning("Uber One is ON but input.xlsx has no address_2mile / address_5mile "
                        "column - 2mile/5mile will read 'No address column'.")

    # Resolve WHICH real Chrome profile to open (by the sheet's e-mail), in place.
    if ENABLE_UBER_ONE and _uberone is not None:
        _ue_email, _ue_col = _resolve_uber_email(input_df)
        _REAL_PROFILE["email"] = _ue_email
        try:
            _ud, _pf = _uberone.resolve_real_profile(_ue_email)
            _REAL_PROFILE["user_data"] = _ud
            _REAL_PROFILE["profile_dir"] = _pf
            _REAL_PROFILE["resolved"] = True
            logging.info(f"Using your real Chrome profile '{_pf}'"
                         + (f" (matched e-mail {_ue_email} from column '{_ue_col}')" if _ue_email
                            else " (Default - no e-mail in input.xlsx)"))
            logging.info("NOTE: close ALL Chrome windows before the run - Chrome locks an open profile.")
        except Exception as e:
            logging.error("=" * 70)
            logging.error("Could not select your Chrome profile:")
            for line in str(e).splitlines():
                logging.error("  " + line)
            logging.error("Exiting without scraping.")
            logging.error("=" * 70)
            sys.exit(2)

    # Extract settings safely
    dynamic_recipient = str(input_df['email'].dropna().iloc[0]) if 'email' in input_df.columns else "recipient@gmail.com"
    total_expected_runs = int(input_df['runs'].iloc[0]) if 'runs' in input_df.columns else 1
    run_interval = int(input_df['interval'].iloc[0]) if 'interval' in input_df.columns else 0
    run_unit = str(input_df['unit'].iloc[0]).lower() if 'unit' in input_df.columns else "minutes"
    
    sleep_seconds = run_interval * (3600 if "hour" in run_unit else (1 if "second" in run_unit else 60))

    # --- ROBUSTNESS TUNING (anti stale-duplicate + auto-recovery) ---
    BASE_DELAY_SECS       = 3      # polite gap between stores on a clean pass
    DELAY_JITTER_SECS     = 2      # random extra gap so traffic isn't perfectly robotic
    # A browser restart wipes bot-clearance cookies -> new captcha. The location
    # reset in scraper.py fixes the common (stale-pin) case WITHOUT restarting,
    # so restarts are now a genuine last resort: only after this many stores in
    # a row could not be confirmed at all.
    MAX_CONSECUTIVE_FAILS = 6      # was 3; higher = far fewer sessions = far fewer captchas
    SESSION_COOLDOWN_SECS = 45     # longer pause lets the rate-limit window lapse before a fresh session
    RECOVERY_ROUNDS       = 2      # extra passes over ONLY the still-failing stores
    RECOVERY_WAIT_SECS    = 15     # let any rate-limit window pass before a recovery pass
    UNRESOLVED_STATUS     = "Temporarily Unavailable"  # client-safe label if a store truly never loads

    def build_row_payload(row, status_override=None):
        """Assemble a full export record for one input row (used by the final safety net)."""
        url = str(row.get('website_url', '')).strip()
        state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
        name = (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
                if '/store/' in url else 'Unknown Store')
        return {
            'Store_Status': status_override or "Closed",
            'Status_Note': "",
            'Rating': "", 'Review Count': "",
            'Tag 1': "", 'Tag 2': "", 'Tag 3': "", 'Tag 4': "", 'Tag 5': "", 'Tag 6': "", 'Tag 7': "",
            'All Tags': "", 'Address': "", 'Mobile': "", 'Timings': "",
            'U1 Icon': "", '2mile': "", '5mile': "",
            'Timezone': tz, 'State': state, 'Store Name': name,
            'Website_link': url, 'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
        }

    def scrape_one_row(driver, row, nav_attempts=3, pin_attempts=3, load_settle=5):
        """Scrape a single row. Returns (payload_or_None, resolved_bool).
        resolved=False means the intended store never loaded cleanly even after the
        scraper's own retries -> the caller queues it for a recovery pass instead of
        writing a stale/duplicate row."""
        url = str(row.get('website_url', '')).strip()
        if not url or url.lower() == 'nan':
            return None, True
        state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
        payload = scrape_ubereats_store_dynamically(
            driver, url, tz, nav_attempts=nav_attempts,
            pin_attempts=pin_attempts, load_settle=load_settle
        )
        payload.update({
            'Timezone': tz, 'State': state,
            'Store Name': (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
                           if '/store/' in url else 'Unknown Store'),
            'Website_link': url,
            'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
        })
        resolved = payload.get('Store_Status') != "Load Failed"

        # ---- SINGLE-VISIT Uber One: same driver, same visit, right after the
        # Phase 1 scrape of this store. Only when the store actually loaded, so
        # the Phase 1 read above is never disturbed. ----
        if resolved:
            try:
                payload.update(enrich_with_uber_one(driver, url, row, a2_column, a5_column))
            except Exception as e:
                logging.error(f"Uber One enrich error for {url}: {e}")

        return payload, resolved

    # ---- Verify Uber Eats login BEFORE scraping anything (client's request) ----
    # Open the FIRST store URL from the sheet directly for the login check.
    _first_url = next(
        (str(r.get('website_url', '')).strip()
         for _, r in input_df.iterrows()
         if str(r.get('website_url', '')).strip()
         and str(r.get('website_url', '')).strip().lower() != 'nan'),
        None)
    preflight_login_gate(_first_url)

    # --- THE MAIN LOOP ---
    for current_run in range(1, total_expected_runs + 1):
        logging.info(f"--- STARTING RUN [{current_run}/{total_expected_runs}] ---")
        driver = get_chrome_driver()
        results_by_key = {}   # store_id -> payload (ONE record per store; recovery overwrites)
        pending = []          # rows that still need a clean scrape
        consecutive_fails = 0

        # ---- PASS 1: every store, with browser-session self-healing ----
        try:
            for idx, row in input_df.iterrows():
                url = str(row.get('website_url', '')).strip()
                if not url or url.lower() == 'nan':
                    continue

                raw_name = url.split('/store/')[1].split('/')[0] if '/store/' in url else "Unknown Store"
                clean_name = html.unescape(unquote(raw_name).replace('-', ' ')).title()
                logging.info(f"Processing Row [{idx+1}]: {clean_name}")

                try:
                    payload, resolved = scrape_one_row(driver, row)
                except Exception as e:
                    logging.error(f"Failed to scrape {url}: {e}")
                    payload, resolved = None, False

                if payload is not None and resolved:
                    results_by_key[extract_store_id(url) or url] = payload
                    consecutive_fails = 0
                else:
                    pending.append(row)          # Load Failed OR hard exception -> retry later
                    consecutive_fails += 1

                # Session self-heal: repeated misses usually mean THIS Chrome session got
                # throttled / bot-walled. A fresh session (new temp profile + cookies)
                # almost always clears it.
                if consecutive_fails >= MAX_CONSECUTIVE_FAILS:
                    logging.warning("Repeated load failures - refreshing browser session...")
                    try: driver.quit()
                    except Exception: pass
                    time.sleep(SESSION_COOLDOWN_SECS)
                    driver = get_chrome_driver()
                    consecutive_fails = 0

                time.sleep(BASE_DELAY_SECS + random.uniform(0, DELAY_JITTER_SECS))
        finally:
            try: driver.quit()
            except Exception: pass

        # ---- RECOVERY PASSES: only the stragglers, fresh session, more patience ----
        for rnd in range(1, RECOVERY_ROUNDS + 1):
            if not pending:
                break
            logging.info(f"--- RECOVERY PASS {rnd}/{RECOVERY_ROUNDS}: retrying {len(pending)} store(s) ---")
            time.sleep(RECOVERY_WAIT_SECS)
            driver = get_chrome_driver()
            still_pending = []
            try:
                for row in pending:
                    url = str(row.get('website_url', '')).strip()
                    try:
                        payload, resolved = scrape_one_row(driver, row, nav_attempts=4, pin_attempts=4, load_settle=8)
                    except Exception as e:
                        logging.error(f"Recovery scrape error for {url}: {e}")
                        payload, resolved = None, False
                    if payload is not None and resolved:
                        results_by_key[extract_store_id(url) or url] = payload
                        logging.info(f"Recovered on retry: {url}")
                    else:
                        still_pending.append(row)
                    time.sleep(BASE_DELAY_SECS + random.uniform(1, DELAY_JITTER_SECS + 1))
            finally:
                try: driver.quit()
                except Exception: pass
            pending = still_pending

        # ---- FINAL SAFETY NET: never emit "Load Failed". Anything that still would
        #      not load after every retry + fresh session gets an honest, client-safe
        #      label AND is captured in the failed-store list, with the reason why. ----
        failed_stores = []
        for row in pending:
            url = str(row.get('website_url', '')).strip()
            if not url or url.lower() == 'nan':
                continue
            reason = get_failure_reason(url)
            logging.warning(f"Unresolved after all retries -> '{UNRESOLVED_STATUS}': {url}")
            results_by_key[extract_store_id(url) or url] = build_row_payload(row, status_override=UNRESOLVED_STATUS)
            raw = url.split('/store/')[1].split('/')[0] if '/store/' in url else "Unknown Store"
            failed_stores.append({
                "name": html.unescape(unquote(raw).replace('-', ' ')).title(),
                "zip": str(row.get(zip_column, '')) if zip_column else '',
                "url": url,
                "reason": reason,
            })

        master_records = list(results_by_key.values())

        # ---- RUN SUMMARY + FAILED-STORE LIST (log file) --------------------------
        # Every input row is accounted for: either scraped, or listed below with the
        # reason it could not be. Nothing is ever silently dropped or duplicated.
        total_rows = sum(
            1 for _, r in input_df.iterrows()
            if str(r.get('website_url', '')).strip()
            and str(r.get('website_url', '')).strip().lower() != 'nan'
        )
        n_failed = len(failed_stores)
        n_ok = len(master_records) - n_failed

        logging.info("=" * 70)
        logging.info(f"RUN SUMMARY [{current_run}/{total_expected_runs}]")
        logging.info(f"  Stores in input file : {total_rows}")
        logging.info(f"  Scraped successfully : {n_ok}")
        logging.info(f"  Not scraped          : {n_failed}")
        logging.info(f"  Rows in report       : {len(master_records)}")

        # Forced closures called out separately: these are stores the client can
        # actually act on today (someone switched the store off), unlike a store
        # that is simply outside its posted hours.
        forced = [r for r in master_records
                  if str(r.get('Store_Status', '')).strip().lower() == 'force closed']
        logging.info(f"  Force closed         : {len(forced)}")
        if forced:
            logging.warning("-" * 70)
            logging.warning(f"FORCE-CLOSED STORES ({len(forced)}) - page says not accepting orders:")
            for i, fr in enumerate(forced, 1):
                note = str(fr.get('Status_Note', '') or 'no status line read')
                logging.warning(f"  {i:>3}. {fr.get('Store Name', '?')}  ->  {note}")
                logging.warning(f"       url : {fr.get('Website_link', '')}")
        if total_rows and len(master_records) != total_rows:
            logging.error(f"  ROW COUNT MISMATCH - expected {total_rows}, got {len(master_records)}")

        if failed_stores:
            logging.warning("-" * 70)
            logging.warning(f"STORES NOT SCRAPED ({n_failed}) - listed with reason:")
            for i, fs in enumerate(failed_stores, 1):
                zip_part = f" | zip {fs['zip']}" if fs['zip'] else ""
                logging.warning(f"  {i:>3}. {fs['name']}{zip_part}")
                logging.warning(f"       url    : {fs['url']}")
                logging.warning(f"       reason : {fs['reason']}")
            logging.warning("-" * 70)
        else:
            logging.info("  Not-scraped list     : none - every store scraped cleanly")
        logging.info("=" * 70)

        # Uber One columns are filled per-store during the single visit (see
        # enrich_with_uber_one inside scrape_one_row). Safety-net rows that never
        # scraped carry blank Uber One columns, rendered as empty cells.
        if master_records:
            saved_file = format_and_export_excel(master_records)
            logging.info(f"Report saved: {saved_file}")
            deliver_report_via_email(saved_file, dynamic_recipient,
                                     store_count=len(master_records))

        if current_run < total_expected_runs:
            time.sleep(sleep_seconds)

    logging.info("All sessions complete.")
# #main.py
# import smtplib
# import logging
# import time
# import os
# import tempfile
# import html
# import platform
# import sys
# import multiprocessing
# import random
# import pandas as pd
# from urllib.parse import unquote
# from email.mime.text import MIMEText
# from email.mime.multipart import MIMEMultipart
# from email.mime.base import MIMEBase
# from email import encoders
# from email.header import Header

# # Selenium
# from selenium import webdriver
# from selenium.webdriver.chrome.service import Service
# from selenium.webdriver.chrome.options import Options
# from webdriver_manager.chrome import ChromeDriverManager

# # Local modules
# from config import SMTP_SERVER, SMTP_PORT, SENDER_EMAIL, SENDER_PASSWORD
# from scraper import scrape_ubereats_store_dynamically
# from excel_formatter import format_and_export_excel
# from excel_formatter import deliver_report_via_email
# from timezone_utils import determine_timezone_and_state, extract_store_id

# # Logging Setup
# logger = logging.getLogger()
# logger.setLevel(logging.INFO)
# # Anchor the log file next to the .exe (frozen) or this script, so it is
# # always written to a known, writable location.
# _log_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
# file_handler = logging.FileHandler(os.path.join(_log_dir, "scraper.log"))
# file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
# logger.addHandler(file_handler)
# console_handler = logging.StreamHandler(sys.stdout)
# console_handler.setFormatter(logging.Formatter("%(message)s"))
# logger.addHandler(console_handler)
# # Keep the granular load/verify trail (logger name "scraper.loadwatch") in the
# # log FILE only - the console output stays exactly as it was.
# console_handler.addFilter(lambda record: record.name != "scraper.loadwatch")

# def app_base_dir():
#     # Folder where the .exe (when frozen) or this script lives. Used to find a
#     # bundled chromedriver.exe shipped next to the program.
#     if getattr(sys, 'frozen', False):
#         return os.path.dirname(sys.executable)
#     return os.path.dirname(os.path.abspath(__file__))


# def get_chrome_driver():
#     options = Options()
#     options.add_argument('--window-size=1440,900')
#     options.add_argument('--disable-blink-features=AutomationControlled')
#     options.add_argument('--no-sandbox')
#     options.add_argument('--disable-dev-shm-usage')
#     options.add_argument('--disable-gpu')
#     options.add_argument(f'--user-data-dir={tempfile.mkdtemp(prefix="ue_chrome_")}')
#     options.add_experimental_option("excludeSwitches", ["enable-automation"])
#     options.add_experimental_option('useAutomationExtension', False)

#     # Driver resolution order (this is what fixes the .exe "chrome error"):
#     #   1) a chromedriver.exe shipped NEXT TO the program  -> nothing to download,
#     #      works offline / on locked-down client machines, no version pin to break.
#     #   2) Selenium Manager (Selenium >= 4.6) -> auto-matches whatever Chrome the
#     #      client actually has installed. No hardcoded "148.0.7778" to go stale.
#     driver = None
#     local_driver = os.path.join(app_base_dir(), "chromedriver.exe")
#     try:
#         if os.path.exists(local_driver):
#             logging.info(f"Using bundled chromedriver: {local_driver}")
#             driver = webdriver.Chrome(service=Service(local_driver), options=options)
#         else:
#             driver = webdriver.Chrome(options=options)
#     except Exception as e:
#         logging.error(f"Chrome failed to start ({e}); retrying via Selenium Manager...")
#         driver = webdriver.Chrome(options=options)

#     driver.set_page_load_timeout(60)
#     driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
#         "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
#     })
#     return driver

# if __name__ == "__main__":
#     # CRITICAL for a PyInstaller build: without freeze_support(), a frozen
#     # Windows .exe can relaunch itself in a loop (the "exe freezes / opens
#     # many windows" symptom). Must be the first line under __main__.
#     multiprocessing.freeze_support()
#     # Run from the folder the .exe lives in, so input.xlsx / output folder
#     # are found no matter where the user launches it from.
#     os.chdir(app_base_dir())

#     input_file = "input.xlsx"
#     if not os.path.exists(input_file):
#         logging.error("input.xlsx not found!")
#         sys.exit(1)

#     input_df = pd.read_excel(input_file)

#     # Zip column detection: your input sheet's zip header may not be spelled
#     # exactly "zipcode" (could be "Zip Code", "ZIP", "zip_code", etc). A
#     # hardcoded exact-name lookup silently returns "" for every row when the
#     # header doesn't match, which sends every single store to "Unknown
#     # Timezone" -- looks like a formatting bug but is actually a missed column.
#     ZIP_COLUMN_ALIASES = ['zipcode', 'zip code', 'zip_code', 'zip', 'postal code', 'postalcode', 'postal_code']
#     zip_column = None
#     for col in input_df.columns:
#         if str(col).strip().lower() in ZIP_COLUMN_ALIASES:
#             zip_column = col
#             break
#     if zip_column is None:
#         logging.warning(
#             f"No zip/postal code column found (columns present: {list(input_df.columns)}). "
#             "Every store will show as 'Unknown Timezone' until the input sheet has a "
#             "recognizable zip column (zipcode / zip code / zip / postal code)."
#         )

#     # --- Duplicate-row protection (pre-scrape) ---
#     # Dedup input.xlsx by the store's stable Uber Eats ID (from the URL), so a
#     # store listed twice in the sheet (copy-paste error, etc.) is only ever
#     # scraped once per run. Without this, Chrome visits + scrapes the same
#     # store twice - wasted time even though excel_formatter.py's own dedup
#     # passes would clean the OUTPUT file anyway. Rows with a blank/unparseable
#     # website_url are left alone here (not collapsed against each other) and
#     # get skipped individually inside the scrape loop as before.
#     if 'website_url' in input_df.columns:
#         input_df['_dedup_store_id'] = input_df['website_url'].apply(extract_store_id)
#         has_id = input_df['_dedup_store_id'].ne('')
#         id_rows = input_df[has_id]
#         blank_rows = input_df[~has_id]

#         dupe_mask = id_rows.duplicated(subset='_dedup_store_id', keep=False)
#         if dupe_mask.any():
#             dupe_urls = sorted(id_rows.loc[dupe_mask, 'website_url'].astype(str).unique())
#             logging.warning(
#                 f"Found {int(dupe_mask.sum())} duplicate row(s) in input.xlsx by store ID - "
#                 f"keeping only the first occurrence of each. Duplicated URLs: {dupe_urls}"
#             )

#         before_rows = len(input_df)
#         id_rows = id_rows.drop_duplicates(subset='_dedup_store_id', keep='first')
#         input_df = pd.concat([id_rows, blank_rows]).sort_index().drop(columns='_dedup_store_id')
#         after_rows = len(input_df)
#         logging.info(
#             f"Loaded {after_rows} row(s) from input.xlsx "
#             f"({before_rows - after_rows} duplicate store row(s) removed)"
#         )

#     # Extract settings safely
#     dynamic_recipient = str(input_df['email'].dropna().iloc[0]) if 'email' in input_df.columns else "recipient@gmail.com"
#     total_expected_runs = int(input_df['runs'].iloc[0]) if 'runs' in input_df.columns else 1
#     run_interval = int(input_df['interval'].iloc[0]) if 'interval' in input_df.columns else 0
#     run_unit = str(input_df['unit'].iloc[0]).lower() if 'unit' in input_df.columns else "minutes"
    
#     sleep_seconds = run_interval * (3600 if "hour" in run_unit else (1 if "second" in run_unit else 60))

#     # --- ROBUSTNESS TUNING (anti stale-duplicate + auto-recovery) ---
#     BASE_DELAY_SECS       = 3      # polite gap between stores on a clean pass
#     DELAY_JITTER_SECS     = 2      # random extra gap so traffic isn't perfectly robotic
#     # A browser restart wipes bot-clearance cookies -> new captcha. The location
#     # reset in scraper.py fixes the common (stale-pin) case WITHOUT restarting,
#     # so restarts are now a genuine last resort: only after this many stores in
#     # a row could not be confirmed at all.
#     MAX_CONSECUTIVE_FAILS = 6      # was 3; higher = far fewer sessions = far fewer captchas
#     SESSION_COOLDOWN_SECS = 45     # longer pause lets the rate-limit window lapse before a fresh session
#     RECOVERY_ROUNDS       = 2      # extra passes over ONLY the still-failing stores
#     RECOVERY_WAIT_SECS    = 15     # let any rate-limit window pass before a recovery pass
#     UNRESOLVED_STATUS     = "Temporarily Unavailable"  # client-safe label if a store truly never loads

#     def build_row_payload(row, status_override=None):
#         """Assemble a full export record for one input row (used by the final safety net)."""
#         url = str(row.get('website_url', '')).strip()
#         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
#         name = (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
#                 if '/store/' in url else 'Unknown Store')
#         return {
#             'Store_Status': status_override or "Closed",
#             'Rating': "", 'Review Count': "",
#             'Tag 1': "", 'Tag 2': "", 'Tag 3': "", 'Tag 4': "", 'Tag 5': "", 'Tag 6': "", 'Tag 7': "",
#             'All Tags': "", 'Address': "", 'Mobile': "", 'Timings': "",
#             'Timezone': tz, 'State': state, 'Store Name': name,
#             'Website_link': url, 'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
#         }

#     def scrape_one_row(driver, row, load_attempts=3, load_settle=5):
#         """Scrape a single row. Returns (payload_or_None, resolved_bool).
#         resolved=False means the intended store never loaded cleanly even after the
#         scraper's own retries -> the caller queues it for a recovery pass instead of
#         writing a stale/duplicate row."""
#         url = str(row.get('website_url', '')).strip()
#         if not url or url.lower() == 'nan':
#             return None, True
#         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
#         payload = scrape_ubereats_store_dynamically(
#             driver, url, tz, load_attempts=load_attempts, load_settle=load_settle
#         )
#         payload.update({
#             'Timezone': tz, 'State': state,
#             'Store Name': (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
#                            if '/store/' in url else 'Unknown Store'),
#             'Website_link': url,
#             'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
#         })
#         resolved = payload.get('Store_Status') != "Load Failed"
#         return payload, resolved

#     # --- THE MAIN LOOP ---
#     for current_run in range(1, total_expected_runs + 1):
#         logging.info(f"--- STARTING RUN [{current_run}/{total_expected_runs}] ---")
#         driver = get_chrome_driver()
#         results_by_key = {}   # store_id -> payload (ONE record per store; recovery overwrites)
#         pending = []          # rows that still need a clean scrape
#         consecutive_fails = 0

#         # ---- PASS 1: every store, with browser-session self-healing ----
#         try:
#             for idx, row in input_df.iterrows():
#                 url = str(row.get('website_url', '')).strip()
#                 if not url or url.lower() == 'nan':
#                     continue

#                 raw_name = url.split('/store/')[1].split('/')[0] if '/store/' in url else "Unknown Store"
#                 clean_name = html.unescape(unquote(raw_name).replace('-', ' ')).title()
#                 logging.info(f"Processing Row [{idx+1}]: {clean_name}")

#                 try:
#                     payload, resolved = scrape_one_row(driver, row)
#                 except Exception as e:
#                     logging.error(f"Failed to scrape {url}: {e}")
#                     payload, resolved = None, False

#                 if payload is not None and resolved:
#                     results_by_key[extract_store_id(url) or url] = payload
#                     consecutive_fails = 0
#                 else:
#                     pending.append(row)          # Load Failed OR hard exception -> retry later
#                     consecutive_fails += 1

#                 # Session self-heal: repeated misses usually mean THIS Chrome session got
#                 # throttled / bot-walled. A fresh session (new temp profile + cookies)
#                 # almost always clears it.
#                 if consecutive_fails >= MAX_CONSECUTIVE_FAILS:
#                     logging.warning("Repeated load failures - refreshing browser session...")
#                     try: driver.quit()
#                     except Exception: pass
#                     time.sleep(SESSION_COOLDOWN_SECS)
#                     driver = get_chrome_driver()
#                     consecutive_fails = 0

#                 time.sleep(BASE_DELAY_SECS + random.uniform(0, DELAY_JITTER_SECS))
#         finally:
#             try: driver.quit()
#             except Exception: pass

#         # ---- RECOVERY PASSES: only the stragglers, fresh session, more patience ----
#         for rnd in range(1, RECOVERY_ROUNDS + 1):
#             if not pending:
#                 break
#             logging.info(f"--- RECOVERY PASS {rnd}/{RECOVERY_ROUNDS}: retrying {len(pending)} store(s) ---")
#             time.sleep(RECOVERY_WAIT_SECS)
#             driver = get_chrome_driver()
#             still_pending = []
#             try:
#                 for row in pending:
#                     url = str(row.get('website_url', '')).strip()
#                     try:
#                         payload, resolved = scrape_one_row(driver, row, load_attempts=4, load_settle=8)
#                     except Exception as e:
#                         logging.error(f"Recovery scrape error for {url}: {e}")
#                         payload, resolved = None, False
#                     if payload is not None and resolved:
#                         results_by_key[extract_store_id(url) or url] = payload
#                         logging.info(f"Recovered on retry: {url}")
#                     else:
#                         still_pending.append(row)
#                     time.sleep(BASE_DELAY_SECS + random.uniform(1, DELAY_JITTER_SECS + 1))
#             finally:
#                 try: driver.quit()
#                 except Exception: pass
#             pending = still_pending

#         # ---- FINAL SAFETY NET: never emit "Load Failed". Anything that still would not
#         #      load after every retry + fresh session gets an honest, client-safe label.
#         #      In practice this is empty, or a store that genuinely is unreachable. ----
#         for row in pending:
#             url = str(row.get('website_url', '')).strip()
#             if not url or url.lower() == 'nan':
#                 continue
#             logging.warning(f"Unresolved after all retries -> '{UNRESOLVED_STATUS}': {url}")
#             results_by_key[extract_store_id(url) or url] = build_row_payload(row, status_override=UNRESOLVED_STATUS)

#         master_records = list(results_by_key.values())

#         if master_records:
#             saved_file = format_and_export_excel(master_records)
#             logging.info(f"Report saved: {saved_file}")
#             deliver_report_via_email(saved_file, dynamic_recipient)

#         if current_run < total_expected_runs:
#             time.sleep(sleep_seconds)

#     logging.info("All sessions complete.")











































# #main.py working till store pauseddd
# import smtplib
# import logging
# import time
# import os
# import tempfile
# import html
# import platform
# import sys
# import multiprocessing
# import random
# import pandas as pd
# from urllib.parse import unquote
# from email.mime.text import MIMEText
# from email.mime.multipart import MIMEMultipart
# from email.mime.base import MIMEBase
# from email import encoders
# from email.header import Header

# # Selenium
# from selenium import webdriver
# from selenium.webdriver.chrome.service import Service
# from selenium.webdriver.chrome.options import Options
# from webdriver_manager.chrome import ChromeDriverManager

# # Local modules
# from config import SMTP_SERVER, SMTP_PORT, SENDER_EMAIL, SENDER_PASSWORD
# from scraper import scrape_ubereats_store_dynamically, get_failure_reason
# from excel_formatter import format_and_export_excel
# from excel_formatter import deliver_report_via_email
# from timezone_utils import determine_timezone_and_state, extract_store_id

# # Logging Setup
# logger = logging.getLogger()
# logger.setLevel(logging.INFO)
# # Anchor the log file next to the .exe (frozen) or this script, so it is
# # always written to a known, writable location.
# _log_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
# file_handler = logging.FileHandler(os.path.join(_log_dir, "scraper.log"))
# file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
# logger.addHandler(file_handler)
# console_handler = logging.StreamHandler(sys.stdout)
# console_handler.setFormatter(logging.Formatter("%(message)s"))
# logger.addHandler(console_handler)
# # Keep the granular load/verify trail (logger name "scraper.loadwatch") in the
# # log FILE only - the console output stays exactly as it was.
# console_handler.addFilter(lambda record: record.name != "scraper.loadwatch")

# def app_base_dir():
#     # Folder where the .exe (when frozen) or this script lives. Used to find a
#     # bundled chromedriver.exe shipped next to the program.
#     if getattr(sys, 'frozen', False):
#         return os.path.dirname(sys.executable)
#     return os.path.dirname(os.path.abspath(__file__))


# def get_chrome_driver():
#     options = Options()
#     options.add_argument('--window-size=1440,900')
#     options.add_argument('--disable-blink-features=AutomationControlled')
#     options.add_argument('--no-sandbox')
#     options.add_argument('--disable-dev-shm-usage')
#     options.add_argument('--disable-gpu')
#     options.add_argument(f'--user-data-dir={tempfile.mkdtemp(prefix="ue_chrome_")}')
#     options.add_experimental_option("excludeSwitches", ["enable-automation"])
#     options.add_experimental_option('useAutomationExtension', False)

#     # Driver resolution order (this is what fixes the .exe "chrome error"):
#     #   1) a chromedriver.exe shipped NEXT TO the program  -> nothing to download,
#     #      works offline / on locked-down client machines, no version pin to break.
#     #   2) Selenium Manager (Selenium >= 4.6) -> auto-matches whatever Chrome the
#     #      client actually has installed. No hardcoded "148.0.7778" to go stale.
#     driver = None
#     local_driver = os.path.join(app_base_dir(), "chromedriver.exe")
#     try:
#         if os.path.exists(local_driver):
#             logging.info(f"Using bundled chromedriver: {local_driver}")
#             driver = webdriver.Chrome(service=Service(local_driver), options=options)
#         else:
#             driver = webdriver.Chrome(options=options)
#     except Exception as e:
#         logging.error(f"Chrome failed to start ({e}); retrying via Selenium Manager...")
#         driver = webdriver.Chrome(options=options)

#     driver.set_page_load_timeout(60)
#     driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
#         "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
#     })
#     return driver

# if __name__ == "__main__":
#     # CRITICAL for a PyInstaller build: without freeze_support(), a frozen
#     # Windows .exe can relaunch itself in a loop (the "exe freezes / opens
#     # many windows" symptom). Must be the first line under __main__.
#     multiprocessing.freeze_support()
#     # Run from the folder the .exe lives in, so input.xlsx / output folder
#     # are found no matter where the user launches it from.
#     os.chdir(app_base_dir())

#     input_file = "input.xlsx"
#     if not os.path.exists(input_file):
#         logging.error("input.xlsx not found!")
#         sys.exit(1)

#     input_df = pd.read_excel(input_file)

#     # Zip column detection: your input sheet's zip header may not be spelled
#     # exactly "zipcode" (could be "Zip Code", "ZIP", "zip_code", etc). A
#     # hardcoded exact-name lookup silently returns "" for every row when the
#     # header doesn't match, which sends every single store to "Unknown
#     # Timezone" -- looks like a formatting bug but is actually a missed column.
#     ZIP_COLUMN_ALIASES = ['zipcode', 'zip code', 'zip_code', 'zip', 'postal code', 'postalcode', 'postal_code']
#     zip_column = None
#     for col in input_df.columns:
#         if str(col).strip().lower() in ZIP_COLUMN_ALIASES:
#             zip_column = col
#             break
#     if zip_column is None:
#         logging.warning(
#             f"No zip/postal code column found (columns present: {list(input_df.columns)}). "
#             "Every store will show as 'Unknown Timezone' until the input sheet has a "
#             "recognizable zip column (zipcode / zip code / zip / postal code)."
#         )

#     # --- Duplicate-row protection (pre-scrape) ---
#     # Dedup input.xlsx by the store's stable Uber Eats ID (from the URL), so a
#     # store listed twice in the sheet (copy-paste error, etc.) is only ever
#     # scraped once per run. Without this, Chrome visits + scrapes the same
#     # store twice - wasted time even though excel_formatter.py's own dedup
#     # passes would clean the OUTPUT file anyway. Rows with a blank/unparseable
#     # website_url are left alone here (not collapsed against each other) and
#     # get skipped individually inside the scrape loop as before.
#     if 'website_url' in input_df.columns:
#         input_df['_dedup_store_id'] = input_df['website_url'].apply(extract_store_id)
#         has_id = input_df['_dedup_store_id'].ne('')
#         id_rows = input_df[has_id]
#         blank_rows = input_df[~has_id]

#         dupe_mask = id_rows.duplicated(subset='_dedup_store_id', keep=False)
#         if dupe_mask.any():
#             dupe_urls = sorted(id_rows.loc[dupe_mask, 'website_url'].astype(str).unique())
#             logging.warning(
#                 f"Found {int(dupe_mask.sum())} duplicate row(s) in input.xlsx by store ID - "
#                 f"keeping only the first occurrence of each. Duplicated URLs: {dupe_urls}"
#             )

#         before_rows = len(input_df)
#         id_rows = id_rows.drop_duplicates(subset='_dedup_store_id', keep='first')
#         input_df = pd.concat([id_rows, blank_rows]).sort_index().drop(columns='_dedup_store_id')
#         after_rows = len(input_df)
#         logging.info(
#             f"Loaded {after_rows} row(s) from input.xlsx "
#             f"({before_rows - after_rows} duplicate store row(s) removed)"
#         )

#     # Extract settings safely
#     dynamic_recipient = str(input_df['email'].dropna().iloc[0]) if 'email' in input_df.columns else "recipient@gmail.com"
#     total_expected_runs = int(input_df['runs'].iloc[0]) if 'runs' in input_df.columns else 1
#     run_interval = int(input_df['interval'].iloc[0]) if 'interval' in input_df.columns else 0
#     run_unit = str(input_df['unit'].iloc[0]).lower() if 'unit' in input_df.columns else "minutes"
    
#     sleep_seconds = run_interval * (3600 if "hour" in run_unit else (1 if "second" in run_unit else 60))

#     # --- ROBUSTNESS TUNING (anti stale-duplicate + auto-recovery) ---
#     BASE_DELAY_SECS       = 3      # polite gap between stores on a clean pass
#     DELAY_JITTER_SECS     = 2      # random extra gap so traffic isn't perfectly robotic
#     # A browser restart wipes bot-clearance cookies -> new captcha. The location
#     # reset in scraper.py fixes the common (stale-pin) case WITHOUT restarting,
#     # so restarts are now a genuine last resort: only after this many stores in
#     # a row could not be confirmed at all.
#     MAX_CONSECUTIVE_FAILS = 6      # was 3; higher = far fewer sessions = far fewer captchas
#     SESSION_COOLDOWN_SECS = 45     # longer pause lets the rate-limit window lapse before a fresh session
#     RECOVERY_ROUNDS       = 2      # extra passes over ONLY the still-failing stores
#     RECOVERY_WAIT_SECS    = 15     # let any rate-limit window pass before a recovery pass
#     UNRESOLVED_STATUS     = "Temporarily Unavailable"  # client-safe label if a store truly never loads

#     def build_row_payload(row, status_override=None):
#         """Assemble a full export record for one input row (used by the final safety net)."""
#         url = str(row.get('website_url', '')).strip()
#         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
#         name = (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
#                 if '/store/' in url else 'Unknown Store')
#         return {
#             'Store_Status': status_override or "Closed",
#             'Status_Note': "",
#             'Rating': "", 'Review Count': "",
#             'Tag 1': "", 'Tag 2': "", 'Tag 3': "", 'Tag 4': "", 'Tag 5': "", 'Tag 6': "", 'Tag 7': "",
#             'All Tags': "", 'Address': "", 'Mobile': "", 'Timings': "",
#             'Timezone': tz, 'State': state, 'Store Name': name,
#             'Website_link': url, 'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
#         }

#     def scrape_one_row(driver, row, nav_attempts=3, pin_attempts=3, load_settle=5):
#         """Scrape a single row. Returns (payload_or_None, resolved_bool).
#         resolved=False means the intended store never loaded cleanly even after the
#         scraper's own retries -> the caller queues it for a recovery pass instead of
#         writing a stale/duplicate row."""
#         url = str(row.get('website_url', '')).strip()
#         if not url or url.lower() == 'nan':
#             return None, True
#         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
#         payload = scrape_ubereats_store_dynamically(
#             driver, url, tz, nav_attempts=nav_attempts,
#             pin_attempts=pin_attempts, load_settle=load_settle
#         )
#         payload.update({
#             'Timezone': tz, 'State': state,
#             'Store Name': (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
#                            if '/store/' in url else 'Unknown Store'),
#             'Website_link': url,
#             'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
#         })
#         resolved = payload.get('Store_Status') != "Load Failed"
#         return payload, resolved

#     # --- THE MAIN LOOP ---
#     for current_run in range(1, total_expected_runs + 1):
#         logging.info(f"--- STARTING RUN [{current_run}/{total_expected_runs}] ---")
#         driver = get_chrome_driver()
#         results_by_key = {}   # store_id -> payload (ONE record per store; recovery overwrites)
#         pending = []          # rows that still need a clean scrape
#         consecutive_fails = 0

#         # ---- PASS 1: every store, with browser-session self-healing ----
#         try:
#             for idx, row in input_df.iterrows():
#                 url = str(row.get('website_url', '')).strip()
#                 if not url or url.lower() == 'nan':
#                     continue

#                 raw_name = url.split('/store/')[1].split('/')[0] if '/store/' in url else "Unknown Store"
#                 clean_name = html.unescape(unquote(raw_name).replace('-', ' ')).title()
#                 logging.info(f"Processing Row [{idx+1}]: {clean_name}")

#                 try:
#                     payload, resolved = scrape_one_row(driver, row)
#                 except Exception as e:
#                     logging.error(f"Failed to scrape {url}: {e}")
#                     payload, resolved = None, False

#                 if payload is not None and resolved:
#                     results_by_key[extract_store_id(url) or url] = payload
#                     consecutive_fails = 0
#                 else:
#                     pending.append(row)          # Load Failed OR hard exception -> retry later
#                     consecutive_fails += 1

#                 # Session self-heal: repeated misses usually mean THIS Chrome session got
#                 # throttled / bot-walled. A fresh session (new temp profile + cookies)
#                 # almost always clears it.
#                 if consecutive_fails >= MAX_CONSECUTIVE_FAILS:
#                     logging.warning("Repeated load failures - refreshing browser session...")
#                     try: driver.quit()
#                     except Exception: pass
#                     time.sleep(SESSION_COOLDOWN_SECS)
#                     driver = get_chrome_driver()
#                     consecutive_fails = 0

#                 time.sleep(BASE_DELAY_SECS + random.uniform(0, DELAY_JITTER_SECS))
#         finally:
#             try: driver.quit()
#             except Exception: pass

#         # ---- RECOVERY PASSES: only the stragglers, fresh session, more patience ----
#         for rnd in range(1, RECOVERY_ROUNDS + 1):
#             if not pending:
#                 break
#             logging.info(f"--- RECOVERY PASS {rnd}/{RECOVERY_ROUNDS}: retrying {len(pending)} store(s) ---")
#             time.sleep(RECOVERY_WAIT_SECS)
#             driver = get_chrome_driver()
#             still_pending = []
#             try:
#                 for row in pending:
#                     url = str(row.get('website_url', '')).strip()
#                     try:
#                         payload, resolved = scrape_one_row(driver, row, nav_attempts=4, pin_attempts=4, load_settle=8)
#                     except Exception as e:
#                         logging.error(f"Recovery scrape error for {url}: {e}")
#                         payload, resolved = None, False
#                     if payload is not None and resolved:
#                         results_by_key[extract_store_id(url) or url] = payload
#                         logging.info(f"Recovered on retry: {url}")
#                     else:
#                         still_pending.append(row)
#                     time.sleep(BASE_DELAY_SECS + random.uniform(1, DELAY_JITTER_SECS + 1))
#             finally:
#                 try: driver.quit()
#                 except Exception: pass
#             pending = still_pending

#         # ---- FINAL SAFETY NET: never emit "Load Failed". Anything that still would
#         #      not load after every retry + fresh session gets an honest, client-safe
#         #      label AND is captured in the failed-store list, with the reason why. ----
#         failed_stores = []
#         for row in pending:
#             url = str(row.get('website_url', '')).strip()
#             if not url or url.lower() == 'nan':
#                 continue
#             reason = get_failure_reason(url)
#             logging.warning(f"Unresolved after all retries -> '{UNRESOLVED_STATUS}': {url}")
#             results_by_key[extract_store_id(url) or url] = build_row_payload(row, status_override=UNRESOLVED_STATUS)
#             raw = url.split('/store/')[1].split('/')[0] if '/store/' in url else "Unknown Store"
#             failed_stores.append({
#                 "name": html.unescape(unquote(raw).replace('-', ' ')).title(),
#                 "zip": str(row.get(zip_column, '')) if zip_column else '',
#                 "url": url,
#                 "reason": reason,
#             })

#         master_records = list(results_by_key.values())

#         # ---- RUN SUMMARY + FAILED-STORE LIST (log file) --------------------------
#         # Every input row is accounted for: either scraped, or listed below with the
#         # reason it could not be. Nothing is ever silently dropped or duplicated.
#         total_rows = sum(
#             1 for _, r in input_df.iterrows()
#             if str(r.get('website_url', '')).strip()
#             and str(r.get('website_url', '')).strip().lower() != 'nan'
#         )
#         n_failed = len(failed_stores)
#         n_ok = len(master_records) - n_failed

#         logging.info("=" * 70)
#         logging.info(f"RUN SUMMARY [{current_run}/{total_expected_runs}]")
#         logging.info(f"  Stores in input file : {total_rows}")
#         logging.info(f"  Scraped successfully : {n_ok}")
#         logging.info(f"  Not scraped          : {n_failed}")
#         logging.info(f"  Rows in report       : {len(master_records)}")

#         # Forced closures called out separately: these are stores the client can
#         # actually act on today (someone switched the store off), unlike a store
#         # that is simply outside its posted hours.
#         forced = [r for r in master_records
#                   if str(r.get('Store_Status', '')).strip().lower() == 'force closed']
#         logging.info(f"  Force closed         : {len(forced)}")
#         if forced:
#             logging.warning("-" * 70)
#             logging.warning(f"FORCE-CLOSED STORES ({len(forced)}) - page says not accepting orders:")
#             for i, fr in enumerate(forced, 1):
#                 note = str(fr.get('Status_Note', '') or 'no status line read')
#                 logging.warning(f"  {i:>3}. {fr.get('Store Name', '?')}  ->  {note}")
#                 logging.warning(f"       url : {fr.get('Website_link', '')}")
#         if total_rows and len(master_records) != total_rows:
#             logging.error(f"  ROW COUNT MISMATCH - expected {total_rows}, got {len(master_records)}")

#         if failed_stores:
#             logging.warning("-" * 70)
#             logging.warning(f"STORES NOT SCRAPED ({n_failed}) - listed with reason:")
#             for i, fs in enumerate(failed_stores, 1):
#                 zip_part = f" | zip {fs['zip']}" if fs['zip'] else ""
#                 logging.warning(f"  {i:>3}. {fs['name']}{zip_part}")
#                 logging.warning(f"       url    : {fs['url']}")
#                 logging.warning(f"       reason : {fs['reason']}")
#             logging.warning("-" * 70)
#         else:
#             logging.info("  Not-scraped list     : none - every store scraped cleanly")
#         logging.info("=" * 70)

#         if master_records:
#             saved_file = format_and_export_excel(master_records)
#             logging.info(f"Report saved: {saved_file}")
#             deliver_report_via_email(saved_file, dynamic_recipient,
#                                      store_count=len(master_records))

#         if current_run < total_expected_runs:
#             time.sleep(sleep_seconds)

#     logging.info("All sessions complete.")
# # #main.py
# # import smtplib
# # import logging
# # import time
# # import os
# # import tempfile
# # import html
# # import platform
# # import sys
# # import multiprocessing
# # import random
# # import pandas as pd
# # from urllib.parse import unquote
# # from email.mime.text import MIMEText
# # from email.mime.multipart import MIMEMultipart
# # from email.mime.base import MIMEBase
# # from email import encoders
# # from email.header import Header

# # # Selenium
# # from selenium import webdriver
# # from selenium.webdriver.chrome.service import Service
# # from selenium.webdriver.chrome.options import Options
# # from webdriver_manager.chrome import ChromeDriverManager

# # # Local modules
# # from config import SMTP_SERVER, SMTP_PORT, SENDER_EMAIL, SENDER_PASSWORD
# # from scraper import scrape_ubereats_store_dynamically
# # from excel_formatter import format_and_export_excel
# # from excel_formatter import deliver_report_via_email
# # from timezone_utils import determine_timezone_and_state, extract_store_id

# # # Logging Setup
# # logger = logging.getLogger()
# # logger.setLevel(logging.INFO)
# # # Anchor the log file next to the .exe (frozen) or this script, so it is
# # # always written to a known, writable location.
# # _log_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
# # file_handler = logging.FileHandler(os.path.join(_log_dir, "scraper.log"))
# # file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
# # logger.addHandler(file_handler)
# # console_handler = logging.StreamHandler(sys.stdout)
# # console_handler.setFormatter(logging.Formatter("%(message)s"))
# # logger.addHandler(console_handler)
# # # Keep the granular load/verify trail (logger name "scraper.loadwatch") in the
# # # log FILE only - the console output stays exactly as it was.
# # console_handler.addFilter(lambda record: record.name != "scraper.loadwatch")

# # def app_base_dir():
# #     # Folder where the .exe (when frozen) or this script lives. Used to find a
# #     # bundled chromedriver.exe shipped next to the program.
# #     if getattr(sys, 'frozen', False):
# #         return os.path.dirname(sys.executable)
# #     return os.path.dirname(os.path.abspath(__file__))


# # def get_chrome_driver():
# #     options = Options()
# #     options.add_argument('--window-size=1440,900')
# #     options.add_argument('--disable-blink-features=AutomationControlled')
# #     options.add_argument('--no-sandbox')
# #     options.add_argument('--disable-dev-shm-usage')
# #     options.add_argument('--disable-gpu')
# #     options.add_argument(f'--user-data-dir={tempfile.mkdtemp(prefix="ue_chrome_")}')
# #     options.add_experimental_option("excludeSwitches", ["enable-automation"])
# #     options.add_experimental_option('useAutomationExtension', False)

# #     # Driver resolution order (this is what fixes the .exe "chrome error"):
# #     #   1) a chromedriver.exe shipped NEXT TO the program  -> nothing to download,
# #     #      works offline / on locked-down client machines, no version pin to break.
# #     #   2) Selenium Manager (Selenium >= 4.6) -> auto-matches whatever Chrome the
# #     #      client actually has installed. No hardcoded "148.0.7778" to go stale.
# #     driver = None
# #     local_driver = os.path.join(app_base_dir(), "chromedriver.exe")
# #     try:
# #         if os.path.exists(local_driver):
# #             logging.info(f"Using bundled chromedriver: {local_driver}")
# #             driver = webdriver.Chrome(service=Service(local_driver), options=options)
# #         else:
# #             driver = webdriver.Chrome(options=options)
# #     except Exception as e:
# #         logging.error(f"Chrome failed to start ({e}); retrying via Selenium Manager...")
# #         driver = webdriver.Chrome(options=options)

# #     driver.set_page_load_timeout(60)
# #     driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
# #         "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
# #     })
# #     return driver

# # if __name__ == "__main__":
# #     # CRITICAL for a PyInstaller build: without freeze_support(), a frozen
# #     # Windows .exe can relaunch itself in a loop (the "exe freezes / opens
# #     # many windows" symptom). Must be the first line under __main__.
# #     multiprocessing.freeze_support()
# #     # Run from the folder the .exe lives in, so input.xlsx / output folder
# #     # are found no matter where the user launches it from.
# #     os.chdir(app_base_dir())

# #     input_file = "input.xlsx"
# #     if not os.path.exists(input_file):
# #         logging.error("input.xlsx not found!")
# #         sys.exit(1)

# #     input_df = pd.read_excel(input_file)

# #     # Zip column detection: your input sheet's zip header may not be spelled
# #     # exactly "zipcode" (could be "Zip Code", "ZIP", "zip_code", etc). A
# #     # hardcoded exact-name lookup silently returns "" for every row when the
# #     # header doesn't match, which sends every single store to "Unknown
# #     # Timezone" -- looks like a formatting bug but is actually a missed column.
# #     ZIP_COLUMN_ALIASES = ['zipcode', 'zip code', 'zip_code', 'zip', 'postal code', 'postalcode', 'postal_code']
# #     zip_column = None
# #     for col in input_df.columns:
# #         if str(col).strip().lower() in ZIP_COLUMN_ALIASES:
# #             zip_column = col
# #             break
# #     if zip_column is None:
# #         logging.warning(
# #             f"No zip/postal code column found (columns present: {list(input_df.columns)}). "
# #             "Every store will show as 'Unknown Timezone' until the input sheet has a "
# #             "recognizable zip column (zipcode / zip code / zip / postal code)."
# #         )

# #     # --- Duplicate-row protection (pre-scrape) ---
# #     # Dedup input.xlsx by the store's stable Uber Eats ID (from the URL), so a
# #     # store listed twice in the sheet (copy-paste error, etc.) is only ever
# #     # scraped once per run. Without this, Chrome visits + scrapes the same
# #     # store twice - wasted time even though excel_formatter.py's own dedup
# #     # passes would clean the OUTPUT file anyway. Rows with a blank/unparseable
# #     # website_url are left alone here (not collapsed against each other) and
# #     # get skipped individually inside the scrape loop as before.
# #     if 'website_url' in input_df.columns:
# #         input_df['_dedup_store_id'] = input_df['website_url'].apply(extract_store_id)
# #         has_id = input_df['_dedup_store_id'].ne('')
# #         id_rows = input_df[has_id]
# #         blank_rows = input_df[~has_id]

# #         dupe_mask = id_rows.duplicated(subset='_dedup_store_id', keep=False)
# #         if dupe_mask.any():
# #             dupe_urls = sorted(id_rows.loc[dupe_mask, 'website_url'].astype(str).unique())
# #             logging.warning(
# #                 f"Found {int(dupe_mask.sum())} duplicate row(s) in input.xlsx by store ID - "
# #                 f"keeping only the first occurrence of each. Duplicated URLs: {dupe_urls}"
# #             )

# #         before_rows = len(input_df)
# #         id_rows = id_rows.drop_duplicates(subset='_dedup_store_id', keep='first')
# #         input_df = pd.concat([id_rows, blank_rows]).sort_index().drop(columns='_dedup_store_id')
# #         after_rows = len(input_df)
# #         logging.info(
# #             f"Loaded {after_rows} row(s) from input.xlsx "
# #             f"({before_rows - after_rows} duplicate store row(s) removed)"
# #         )

# #     # Extract settings safely
# #     dynamic_recipient = str(input_df['email'].dropna().iloc[0]) if 'email' in input_df.columns else "recipient@gmail.com"
# #     total_expected_runs = int(input_df['runs'].iloc[0]) if 'runs' in input_df.columns else 1
# #     run_interval = int(input_df['interval'].iloc[0]) if 'interval' in input_df.columns else 0
# #     run_unit = str(input_df['unit'].iloc[0]).lower() if 'unit' in input_df.columns else "minutes"
    
# #     sleep_seconds = run_interval * (3600 if "hour" in run_unit else (1 if "second" in run_unit else 60))

# #     # --- ROBUSTNESS TUNING (anti stale-duplicate + auto-recovery) ---
# #     BASE_DELAY_SECS       = 3      # polite gap between stores on a clean pass
# #     DELAY_JITTER_SECS     = 2      # random extra gap so traffic isn't perfectly robotic
# #     # A browser restart wipes bot-clearance cookies -> new captcha. The location
# #     # reset in scraper.py fixes the common (stale-pin) case WITHOUT restarting,
# #     # so restarts are now a genuine last resort: only after this many stores in
# #     # a row could not be confirmed at all.
# #     MAX_CONSECUTIVE_FAILS = 6      # was 3; higher = far fewer sessions = far fewer captchas
# #     SESSION_COOLDOWN_SECS = 45     # longer pause lets the rate-limit window lapse before a fresh session
# #     RECOVERY_ROUNDS       = 2      # extra passes over ONLY the still-failing stores
# #     RECOVERY_WAIT_SECS    = 15     # let any rate-limit window pass before a recovery pass
# #     UNRESOLVED_STATUS     = "Temporarily Unavailable"  # client-safe label if a store truly never loads

# #     def build_row_payload(row, status_override=None):
# #         """Assemble a full export record for one input row (used by the final safety net)."""
# #         url = str(row.get('website_url', '')).strip()
# #         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
# #         name = (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
# #                 if '/store/' in url else 'Unknown Store')
# #         return {
# #             'Store_Status': status_override or "Closed",
# #             'Rating': "", 'Review Count': "",
# #             'Tag 1': "", 'Tag 2': "", 'Tag 3': "", 'Tag 4': "", 'Tag 5': "", 'Tag 6': "", 'Tag 7': "",
# #             'All Tags': "", 'Address': "", 'Mobile': "", 'Timings': "",
# #             'Timezone': tz, 'State': state, 'Store Name': name,
# #             'Website_link': url, 'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
# #         }

# #     def scrape_one_row(driver, row, load_attempts=3, load_settle=5):
# #         """Scrape a single row. Returns (payload_or_None, resolved_bool).
# #         resolved=False means the intended store never loaded cleanly even after the
# #         scraper's own retries -> the caller queues it for a recovery pass instead of
# #         writing a stale/duplicate row."""
# #         url = str(row.get('website_url', '')).strip()
# #         if not url or url.lower() == 'nan':
# #             return None, True
# #         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
# #         payload = scrape_ubereats_store_dynamically(
# #             driver, url, tz, load_attempts=load_attempts, load_settle=load_settle
# #         )
# #         payload.update({
# #             'Timezone': tz, 'State': state,
# #             'Store Name': (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
# #                            if '/store/' in url else 'Unknown Store'),
# #             'Website_link': url,
# #             'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
# #         })
# #         resolved = payload.get('Store_Status') != "Load Failed"
# #         return payload, resolved

# #     # --- THE MAIN LOOP ---
# #     for current_run in range(1, total_expected_runs + 1):
# #         logging.info(f"--- STARTING RUN [{current_run}/{total_expected_runs}] ---")
# #         driver = get_chrome_driver()
# #         results_by_key = {}   # store_id -> payload (ONE record per store; recovery overwrites)
# #         pending = []          # rows that still need a clean scrape
# #         consecutive_fails = 0

# #         # ---- PASS 1: every store, with browser-session self-healing ----
# #         try:
# #             for idx, row in input_df.iterrows():
# #                 url = str(row.get('website_url', '')).strip()
# #                 if not url or url.lower() == 'nan':
# #                     continue

# #                 raw_name = url.split('/store/')[1].split('/')[0] if '/store/' in url else "Unknown Store"
# #                 clean_name = html.unescape(unquote(raw_name).replace('-', ' ')).title()
# #                 logging.info(f"Processing Row [{idx+1}]: {clean_name}")

# #                 try:
# #                     payload, resolved = scrape_one_row(driver, row)
# #                 except Exception as e:
# #                     logging.error(f"Failed to scrape {url}: {e}")
# #                     payload, resolved = None, False

# #                 if payload is not None and resolved:
# #                     results_by_key[extract_store_id(url) or url] = payload
# #                     consecutive_fails = 0
# #                 else:
# #                     pending.append(row)          # Load Failed OR hard exception -> retry later
# #                     consecutive_fails += 1

# #                 # Session self-heal: repeated misses usually mean THIS Chrome session got
# #                 # throttled / bot-walled. A fresh session (new temp profile + cookies)
# #                 # almost always clears it.
# #                 if consecutive_fails >= MAX_CONSECUTIVE_FAILS:
# #                     logging.warning("Repeated load failures - refreshing browser session...")
# #                     try: driver.quit()
# #                     except Exception: pass
# #                     time.sleep(SESSION_COOLDOWN_SECS)
# #                     driver = get_chrome_driver()
# #                     consecutive_fails = 0

# #                 time.sleep(BASE_DELAY_SECS + random.uniform(0, DELAY_JITTER_SECS))
# #         finally:
# #             try: driver.quit()
# #             except Exception: pass

# #         # ---- RECOVERY PASSES: only the stragglers, fresh session, more patience ----
# #         for rnd in range(1, RECOVERY_ROUNDS + 1):
# #             if not pending:
# #                 break
# #             logging.info(f"--- RECOVERY PASS {rnd}/{RECOVERY_ROUNDS}: retrying {len(pending)} store(s) ---")
# #             time.sleep(RECOVERY_WAIT_SECS)
# #             driver = get_chrome_driver()
# #             still_pending = []
# #             try:
# #                 for row in pending:
# #                     url = str(row.get('website_url', '')).strip()
# #                     try:
# #                         payload, resolved = scrape_one_row(driver, row, load_attempts=4, load_settle=8)
# #                     except Exception as e:
# #                         logging.error(f"Recovery scrape error for {url}: {e}")
# #                         payload, resolved = None, False
# #                     if payload is not None and resolved:
# #                         results_by_key[extract_store_id(url) or url] = payload
# #                         logging.info(f"Recovered on retry: {url}")
# #                     else:
# #                         still_pending.append(row)
# #                     time.sleep(BASE_DELAY_SECS + random.uniform(1, DELAY_JITTER_SECS + 1))
# #             finally:
# #                 try: driver.quit()
# #                 except Exception: pass
# #             pending = still_pending

# #         # ---- FINAL SAFETY NET: never emit "Load Failed". Anything that still would not
# #         #      load after every retry + fresh session gets an honest, client-safe label.
# #         #      In practice this is empty, or a store that genuinely is unreachable. ----
# #         for row in pending:
# #             url = str(row.get('website_url', '')).strip()
# #             if not url or url.lower() == 'nan':
# #                 continue
# #             logging.warning(f"Unresolved after all retries -> '{UNRESOLVED_STATUS}': {url}")
# #             results_by_key[extract_store_id(url) or url] = build_row_payload(row, status_override=UNRESOLVED_STATUS)

# #         master_records = list(results_by_key.values())

# #         if master_records:
# #             saved_file = format_and_export_excel(master_records)
# #             logging.info(f"Report saved: {saved_file}")
# #             deliver_report_via_email(saved_file, dynamic_recipient)

# #         if current_run < total_expected_runs:
# #             time.sleep(sleep_seconds)

# #     logging.info("All sessions complete.")

























# # #main.py all good 
# # import smtplib
# # import logging
# # import time
# # import os
# # import tempfile
# # import html
# # import platform
# # import sys
# # import multiprocessing
# # import random
# # import pandas as pd
# # from urllib.parse import unquote
# # from email.mime.text import MIMEText
# # from email.mime.multipart import MIMEMultipart
# # from email.mime.base import MIMEBase
# # from email import encoders
# # from email.header import Header

# # # Selenium
# # from selenium import webdriver
# # from selenium.webdriver.chrome.service import Service
# # from selenium.webdriver.chrome.options import Options
# # from webdriver_manager.chrome import ChromeDriverManager

# # # Local modules
# # from config import SMTP_SERVER, SMTP_PORT, SENDER_EMAIL, SENDER_PASSWORD
# # from scraper import scrape_ubereats_store_dynamically, get_failure_reason
# # from excel_formatter import format_and_export_excel
# # from excel_formatter import deliver_report_via_email
# # from timezone_utils import determine_timezone_and_state, extract_store_id

# # # Logging Setup
# # logger = logging.getLogger()
# # logger.setLevel(logging.INFO)
# # # Anchor the log file next to the .exe (frozen) or this script, so it is
# # # always written to a known, writable location.
# # _log_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
# # file_handler = logging.FileHandler(os.path.join(_log_dir, "scraper.log"))
# # file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
# # logger.addHandler(file_handler)
# # console_handler = logging.StreamHandler(sys.stdout)
# # console_handler.setFormatter(logging.Formatter("%(message)s"))
# # logger.addHandler(console_handler)
# # # Keep the granular load/verify trail (logger name "scraper.loadwatch") in the
# # # log FILE only - the console output stays exactly as it was.
# # console_handler.addFilter(lambda record: record.name != "scraper.loadwatch")

# # def app_base_dir():
# #     # Folder where the .exe (when frozen) or this script lives. Used to find a
# #     # bundled chromedriver.exe shipped next to the program.
# #     if getattr(sys, 'frozen', False):
# #         return os.path.dirname(sys.executable)
# #     return os.path.dirname(os.path.abspath(__file__))


# # def get_chrome_driver():
# #     options = Options()
# #     options.add_argument('--window-size=1440,900')
# #     options.add_argument('--disable-blink-features=AutomationControlled')
# #     options.add_argument('--no-sandbox')
# #     options.add_argument('--disable-dev-shm-usage')
# #     options.add_argument('--disable-gpu')
# #     options.add_argument(f'--user-data-dir={tempfile.mkdtemp(prefix="ue_chrome_")}')
# #     options.add_experimental_option("excludeSwitches", ["enable-automation"])
# #     options.add_experimental_option('useAutomationExtension', False)

# #     # Driver resolution order (this is what fixes the .exe "chrome error"):
# #     #   1) a chromedriver.exe shipped NEXT TO the program  -> nothing to download,
# #     #      works offline / on locked-down client machines, no version pin to break.
# #     #   2) Selenium Manager (Selenium >= 4.6) -> auto-matches whatever Chrome the
# #     #      client actually has installed. No hardcoded "148.0.7778" to go stale.
# #     driver = None
# #     local_driver = os.path.join(app_base_dir(), "chromedriver.exe")
# #     try:
# #         if os.path.exists(local_driver):
# #             logging.info(f"Using bundled chromedriver: {local_driver}")
# #             driver = webdriver.Chrome(service=Service(local_driver), options=options)
# #         else:
# #             driver = webdriver.Chrome(options=options)
# #     except Exception as e:
# #         logging.error(f"Chrome failed to start ({e}); retrying via Selenium Manager...")
# #         driver = webdriver.Chrome(options=options)

# #     driver.set_page_load_timeout(60)
# #     driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
# #         "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
# #     })
# #     return driver

# # if __name__ == "__main__":
# #     # CRITICAL for a PyInstaller build: without freeze_support(), a frozen
# #     # Windows .exe can relaunch itself in a loop (the "exe freezes / opens
# #     # many windows" symptom). Must be the first line under __main__.
# #     multiprocessing.freeze_support()
# #     # Run from the folder the .exe lives in, so input.xlsx / output folder
# #     # are found no matter where the user launches it from.
# #     os.chdir(app_base_dir())

# #     input_file = "input.xlsx"
# #     if not os.path.exists(input_file):
# #         logging.error("input.xlsx not found!")
# #         sys.exit(1)

# #     input_df = pd.read_excel(input_file)

# #     # Zip column detection: your input sheet's zip header may not be spelled
# #     # exactly "zipcode" (could be "Zip Code", "ZIP", "zip_code", etc). A
# #     # hardcoded exact-name lookup silently returns "" for every row when the
# #     # header doesn't match, which sends every single store to "Unknown
# #     # Timezone" -- looks like a formatting bug but is actually a missed column.
# #     ZIP_COLUMN_ALIASES = ['zipcode', 'zip code', 'zip_code', 'zip', 'postal code', 'postalcode', 'postal_code']
# #     zip_column = None
# #     for col in input_df.columns:
# #         if str(col).strip().lower() in ZIP_COLUMN_ALIASES:
# #             zip_column = col
# #             break
# #     if zip_column is None:
# #         logging.warning(
# #             f"No zip/postal code column found (columns present: {list(input_df.columns)}). "
# #             "Every store will show as 'Unknown Timezone' until the input sheet has a "
# #             "recognizable zip column (zipcode / zip code / zip / postal code)."
# #         )

# #     # --- Duplicate-row protection (pre-scrape) ---
# #     # Dedup input.xlsx by the store's stable Uber Eats ID (from the URL), so a
# #     # store listed twice in the sheet (copy-paste error, etc.) is only ever
# #     # scraped once per run. Without this, Chrome visits + scrapes the same
# #     # store twice - wasted time even though excel_formatter.py's own dedup
# #     # passes would clean the OUTPUT file anyway. Rows with a blank/unparseable
# #     # website_url are left alone here (not collapsed against each other) and
# #     # get skipped individually inside the scrape loop as before.
# #     if 'website_url' in input_df.columns:
# #         input_df['_dedup_store_id'] = input_df['website_url'].apply(extract_store_id)
# #         has_id = input_df['_dedup_store_id'].ne('')
# #         id_rows = input_df[has_id]
# #         blank_rows = input_df[~has_id]

# #         dupe_mask = id_rows.duplicated(subset='_dedup_store_id', keep=False)
# #         if dupe_mask.any():
# #             dupe_urls = sorted(id_rows.loc[dupe_mask, 'website_url'].astype(str).unique())
# #             logging.warning(
# #                 f"Found {int(dupe_mask.sum())} duplicate row(s) in input.xlsx by store ID - "
# #                 f"keeping only the first occurrence of each. Duplicated URLs: {dupe_urls}"
# #             )

# #         before_rows = len(input_df)
# #         id_rows = id_rows.drop_duplicates(subset='_dedup_store_id', keep='first')
# #         input_df = pd.concat([id_rows, blank_rows]).sort_index().drop(columns='_dedup_store_id')
# #         after_rows = len(input_df)
# #         logging.info(
# #             f"Loaded {after_rows} row(s) from input.xlsx "
# #             f"({before_rows - after_rows} duplicate store row(s) removed)"
# #         )

# #     # Extract settings safely
# #     dynamic_recipient = str(input_df['email'].dropna().iloc[0]) if 'email' in input_df.columns else "recipient@gmail.com"
# #     total_expected_runs = int(input_df['runs'].iloc[0]) if 'runs' in input_df.columns else 1
# #     run_interval = int(input_df['interval'].iloc[0]) if 'interval' in input_df.columns else 0
# #     run_unit = str(input_df['unit'].iloc[0]).lower() if 'unit' in input_df.columns else "minutes"
    
# #     sleep_seconds = run_interval * (3600 if "hour" in run_unit else (1 if "second" in run_unit else 60))

# #     # --- ROBUSTNESS TUNING (anti stale-duplicate + auto-recovery) ---
# #     BASE_DELAY_SECS       = 3      # polite gap between stores on a clean pass
# #     DELAY_JITTER_SECS     = 2      # random extra gap so traffic isn't perfectly robotic
# #     # A browser restart wipes bot-clearance cookies -> new captcha. The location
# #     # reset in scraper.py fixes the common (stale-pin) case WITHOUT restarting,
# #     # so restarts are now a genuine last resort: only after this many stores in
# #     # a row could not be confirmed at all.
# #     MAX_CONSECUTIVE_FAILS = 6      # was 3; higher = far fewer sessions = far fewer captchas
# #     SESSION_COOLDOWN_SECS = 45     # longer pause lets the rate-limit window lapse before a fresh session
# #     RECOVERY_ROUNDS       = 2      # extra passes over ONLY the still-failing stores
# #     RECOVERY_WAIT_SECS    = 15     # let any rate-limit window pass before a recovery pass
# #     UNRESOLVED_STATUS     = "Temporarily Unavailable"  # client-safe label if a store truly never loads

# #     def build_row_payload(row, status_override=None):
# #         """Assemble a full export record for one input row (used by the final safety net)."""
# #         url = str(row.get('website_url', '')).strip()
# #         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
# #         name = (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
# #                 if '/store/' in url else 'Unknown Store')
# #         return {
# #             'Store_Status': status_override or "Closed",
# #             'Status_Note': "",
# #             'Rating': "", 'Review Count': "",
# #             'Tag 1': "", 'Tag 2': "", 'Tag 3': "", 'Tag 4': "", 'Tag 5': "", 'Tag 6': "", 'Tag 7': "",
# #             'All Tags': "", 'Address': "", 'Mobile': "", 'Timings': "",
# #             'Timezone': tz, 'State': state, 'Store Name': name,
# #             'Website_link': url, 'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
# #         }

# #     def scrape_one_row(driver, row, nav_attempts=3, pin_attempts=3, load_settle=5):
# #         """Scrape a single row. Returns (payload_or_None, resolved_bool).
# #         resolved=False means the intended store never loaded cleanly even after the
# #         scraper's own retries -> the caller queues it for a recovery pass instead of
# #         writing a stale/duplicate row."""
# #         url = str(row.get('website_url', '')).strip()
# #         if not url or url.lower() == 'nan':
# #             return None, True
# #         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
# #         payload = scrape_ubereats_store_dynamically(
# #             driver, url, tz, nav_attempts=nav_attempts,
# #             pin_attempts=pin_attempts, load_settle=load_settle
# #         )
# #         payload.update({
# #             'Timezone': tz, 'State': state,
# #             'Store Name': (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
# #                            if '/store/' in url else 'Unknown Store'),
# #             'Website_link': url,
# #             'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
# #         })
# #         resolved = payload.get('Store_Status') != "Load Failed"
# #         return payload, resolved

# #     # --- THE MAIN LOOP ---
# #     for current_run in range(1, total_expected_runs + 1):
# #         logging.info(f"--- STARTING RUN [{current_run}/{total_expected_runs}] ---")
# #         driver = get_chrome_driver()
# #         results_by_key = {}   # store_id -> payload (ONE record per store; recovery overwrites)
# #         pending = []          # rows that still need a clean scrape
# #         consecutive_fails = 0

# #         # ---- PASS 1: every store, with browser-session self-healing ----
# #         try:
# #             for idx, row in input_df.iterrows():
# #                 url = str(row.get('website_url', '')).strip()
# #                 if not url or url.lower() == 'nan':
# #                     continue

# #                 raw_name = url.split('/store/')[1].split('/')[0] if '/store/' in url else "Unknown Store"
# #                 clean_name = html.unescape(unquote(raw_name).replace('-', ' ')).title()
# #                 logging.info(f"Processing Row [{idx+1}]: {clean_name}")

# #                 try:
# #                     payload, resolved = scrape_one_row(driver, row)
# #                 except Exception as e:
# #                     logging.error(f"Failed to scrape {url}: {e}")
# #                     payload, resolved = None, False

# #                 if payload is not None and resolved:
# #                     results_by_key[extract_store_id(url) or url] = payload
# #                     consecutive_fails = 0
# #                 else:
# #                     pending.append(row)          # Load Failed OR hard exception -> retry later
# #                     consecutive_fails += 1

# #                 # Session self-heal: repeated misses usually mean THIS Chrome session got
# #                 # throttled / bot-walled. A fresh session (new temp profile + cookies)
# #                 # almost always clears it.
# #                 if consecutive_fails >= MAX_CONSECUTIVE_FAILS:
# #                     logging.warning("Repeated load failures - refreshing browser session...")
# #                     try: driver.quit()
# #                     except Exception: pass
# #                     time.sleep(SESSION_COOLDOWN_SECS)
# #                     driver = get_chrome_driver()
# #                     consecutive_fails = 0

# #                 time.sleep(BASE_DELAY_SECS + random.uniform(0, DELAY_JITTER_SECS))
# #         finally:
# #             try: driver.quit()
# #             except Exception: pass

# #         # ---- RECOVERY PASSES: only the stragglers, fresh session, more patience ----
# #         for rnd in range(1, RECOVERY_ROUNDS + 1):
# #             if not pending:
# #                 break
# #             logging.info(f"--- RECOVERY PASS {rnd}/{RECOVERY_ROUNDS}: retrying {len(pending)} store(s) ---")
# #             time.sleep(RECOVERY_WAIT_SECS)
# #             driver = get_chrome_driver()
# #             still_pending = []
# #             try:
# #                 for row in pending:
# #                     url = str(row.get('website_url', '')).strip()
# #                     try:
# #                         payload, resolved = scrape_one_row(driver, row, nav_attempts=4, pin_attempts=4, load_settle=8)
# #                     except Exception as e:
# #                         logging.error(f"Recovery scrape error for {url}: {e}")
# #                         payload, resolved = None, False
# #                     if payload is not None and resolved:
# #                         results_by_key[extract_store_id(url) or url] = payload
# #                         logging.info(f"Recovered on retry: {url}")
# #                     else:
# #                         still_pending.append(row)
# #                     time.sleep(BASE_DELAY_SECS + random.uniform(1, DELAY_JITTER_SECS + 1))
# #             finally:
# #                 try: driver.quit()
# #                 except Exception: pass
# #             pending = still_pending

# #         # ---- FINAL SAFETY NET: never emit "Load Failed". Anything that still would
# #         #      not load after every retry + fresh session gets an honest, client-safe
# #         #      label AND is captured in the failed-store list, with the reason why. ----
# #         failed_stores = []
# #         for row in pending:
# #             url = str(row.get('website_url', '')).strip()
# #             if not url or url.lower() == 'nan':
# #                 continue
# #             reason = get_failure_reason(url)
# #             logging.warning(f"Unresolved after all retries -> '{UNRESOLVED_STATUS}': {url}")
# #             results_by_key[extract_store_id(url) or url] = build_row_payload(row, status_override=UNRESOLVED_STATUS)
# #             raw = url.split('/store/')[1].split('/')[0] if '/store/' in url else "Unknown Store"
# #             failed_stores.append({
# #                 "name": html.unescape(unquote(raw).replace('-', ' ')).title(),
# #                 "zip": str(row.get(zip_column, '')) if zip_column else '',
# #                 "url": url,
# #                 "reason": reason,
# #             })

# #         master_records = list(results_by_key.values())

# #         # ---- RUN SUMMARY + FAILED-STORE LIST (log file) --------------------------
# #         # Every input row is accounted for: either scraped, or listed below with the
# #         # reason it could not be. Nothing is ever silently dropped or duplicated.
# #         total_rows = sum(
# #             1 for _, r in input_df.iterrows()
# #             if str(r.get('website_url', '')).strip()
# #             and str(r.get('website_url', '')).strip().lower() != 'nan'
# #         )
# #         n_failed = len(failed_stores)
# #         n_ok = len(master_records) - n_failed

# #         logging.info("=" * 70)
# #         logging.info(f"RUN SUMMARY [{current_run}/{total_expected_runs}]")
# #         logging.info(f"  Stores in input file : {total_rows}")
# #         logging.info(f"  Scraped successfully : {n_ok}")
# #         logging.info(f"  Not scraped          : {n_failed}")
# #         logging.info(f"  Rows in report       : {len(master_records)}")

# #         # Forced closures called out separately: these are stores the client can
# #         # actually act on today (someone switched the store off), unlike a store
# #         # that is simply outside its posted hours.
# #         forced = [r for r in master_records
# #                   if str(r.get('Store_Status', '')).strip().lower() == 'force closed']
# #         logging.info(f"  Force closed         : {len(forced)}")
# #         if forced:
# #             logging.warning("-" * 70)
# #             logging.warning(f"FORCE-CLOSED STORES ({len(forced)}) - page says not accepting orders:")
# #             for i, fr in enumerate(forced, 1):
# #                 note = str(fr.get('Status_Note', '') or 'no status line read')
# #                 logging.warning(f"  {i:>3}. {fr.get('Store Name', '?')}  ->  {note}")
# #                 logging.warning(f"       url : {fr.get('Website_link', '')}")
# #         if total_rows and len(master_records) != total_rows:
# #             logging.error(f"  ROW COUNT MISMATCH - expected {total_rows}, got {len(master_records)}")

# #         if failed_stores:
# #             logging.warning("-" * 70)
# #             logging.warning(f"STORES NOT SCRAPED ({n_failed}) - listed with reason:")
# #             for i, fs in enumerate(failed_stores, 1):
# #                 zip_part = f" | zip {fs['zip']}" if fs['zip'] else ""
# #                 logging.warning(f"  {i:>3}. {fs['name']}{zip_part}")
# #                 logging.warning(f"       url    : {fs['url']}")
# #                 logging.warning(f"       reason : {fs['reason']}")
# #             logging.warning("-" * 70)
# #         else:
# #             logging.info("  Not-scraped list     : none - every store scraped cleanly")
# #         logging.info("=" * 70)

# #         if master_records:
# #             saved_file = format_and_export_excel(master_records)
# #             logging.info(f"Report saved: {saved_file}")
# #             deliver_report_via_email(saved_file, dynamic_recipient)

# #         if current_run < total_expected_runs:
# #             time.sleep(sleep_seconds)

# #     logging.info("All sessions complete.")
# # # #main.py
# # # import smtplib
# # # import logging
# # # import time
# # # import os
# # # import tempfile
# # # import html
# # # import platform
# # # import sys
# # # import multiprocessing
# # # import random
# # # import pandas as pd
# # # from urllib.parse import unquote
# # # from email.mime.text import MIMEText
# # # from email.mime.multipart import MIMEMultipart
# # # from email.mime.base import MIMEBase
# # # from email import encoders
# # # from email.header import Header

# # # # Selenium
# # # from selenium import webdriver
# # # from selenium.webdriver.chrome.service import Service
# # # from selenium.webdriver.chrome.options import Options
# # # from webdriver_manager.chrome import ChromeDriverManager

# # # # Local modules
# # # from config import SMTP_SERVER, SMTP_PORT, SENDER_EMAIL, SENDER_PASSWORD
# # # from scraper import scrape_ubereats_store_dynamically
# # # from excel_formatter import format_and_export_excel
# # # from excel_formatter import deliver_report_via_email
# # # from timezone_utils import determine_timezone_and_state, extract_store_id

# # # # Logging Setup
# # # logger = logging.getLogger()
# # # logger.setLevel(logging.INFO)
# # # # Anchor the log file next to the .exe (frozen) or this script, so it is
# # # # always written to a known, writable location.
# # # _log_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
# # # file_handler = logging.FileHandler(os.path.join(_log_dir, "scraper.log"))
# # # file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
# # # logger.addHandler(file_handler)
# # # console_handler = logging.StreamHandler(sys.stdout)
# # # console_handler.setFormatter(logging.Formatter("%(message)s"))
# # # logger.addHandler(console_handler)
# # # # Keep the granular load/verify trail (logger name "scraper.loadwatch") in the
# # # # log FILE only - the console output stays exactly as it was.
# # # console_handler.addFilter(lambda record: record.name != "scraper.loadwatch")

# # # def app_base_dir():
# # #     # Folder where the .exe (when frozen) or this script lives. Used to find a
# # #     # bundled chromedriver.exe shipped next to the program.
# # #     if getattr(sys, 'frozen', False):
# # #         return os.path.dirname(sys.executable)
# # #     return os.path.dirname(os.path.abspath(__file__))


# # # def get_chrome_driver():
# # #     options = Options()
# # #     options.add_argument('--window-size=1440,900')
# # #     options.add_argument('--disable-blink-features=AutomationControlled')
# # #     options.add_argument('--no-sandbox')
# # #     options.add_argument('--disable-dev-shm-usage')
# # #     options.add_argument('--disable-gpu')
# # #     options.add_argument(f'--user-data-dir={tempfile.mkdtemp(prefix="ue_chrome_")}')
# # #     options.add_experimental_option("excludeSwitches", ["enable-automation"])
# # #     options.add_experimental_option('useAutomationExtension', False)

# # #     # Driver resolution order (this is what fixes the .exe "chrome error"):
# # #     #   1) a chromedriver.exe shipped NEXT TO the program  -> nothing to download,
# # #     #      works offline / on locked-down client machines, no version pin to break.
# # #     #   2) Selenium Manager (Selenium >= 4.6) -> auto-matches whatever Chrome the
# # #     #      client actually has installed. No hardcoded "148.0.7778" to go stale.
# # #     driver = None
# # #     local_driver = os.path.join(app_base_dir(), "chromedriver.exe")
# # #     try:
# # #         if os.path.exists(local_driver):
# # #             logging.info(f"Using bundled chromedriver: {local_driver}")
# # #             driver = webdriver.Chrome(service=Service(local_driver), options=options)
# # #         else:
# # #             driver = webdriver.Chrome(options=options)
# # #     except Exception as e:
# # #         logging.error(f"Chrome failed to start ({e}); retrying via Selenium Manager...")
# # #         driver = webdriver.Chrome(options=options)

# # #     driver.set_page_load_timeout(60)
# # #     driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
# # #         "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
# # #     })
# # #     return driver

# # # if __name__ == "__main__":
# # #     # CRITICAL for a PyInstaller build: without freeze_support(), a frozen
# # #     # Windows .exe can relaunch itself in a loop (the "exe freezes / opens
# # #     # many windows" symptom). Must be the first line under __main__.
# # #     multiprocessing.freeze_support()
# # #     # Run from the folder the .exe lives in, so input.xlsx / output folder
# # #     # are found no matter where the user launches it from.
# # #     os.chdir(app_base_dir())

# # #     input_file = "input.xlsx"
# # #     if not os.path.exists(input_file):
# # #         logging.error("input.xlsx not found!")
# # #         sys.exit(1)

# # #     input_df = pd.read_excel(input_file)

# # #     # Zip column detection: your input sheet's zip header may not be spelled
# # #     # exactly "zipcode" (could be "Zip Code", "ZIP", "zip_code", etc). A
# # #     # hardcoded exact-name lookup silently returns "" for every row when the
# # #     # header doesn't match, which sends every single store to "Unknown
# # #     # Timezone" -- looks like a formatting bug but is actually a missed column.
# # #     ZIP_COLUMN_ALIASES = ['zipcode', 'zip code', 'zip_code', 'zip', 'postal code', 'postalcode', 'postal_code']
# # #     zip_column = None
# # #     for col in input_df.columns:
# # #         if str(col).strip().lower() in ZIP_COLUMN_ALIASES:
# # #             zip_column = col
# # #             break
# # #     if zip_column is None:
# # #         logging.warning(
# # #             f"No zip/postal code column found (columns present: {list(input_df.columns)}). "
# # #             "Every store will show as 'Unknown Timezone' until the input sheet has a "
# # #             "recognizable zip column (zipcode / zip code / zip / postal code)."
# # #         )

# # #     # --- Duplicate-row protection (pre-scrape) ---
# # #     # Dedup input.xlsx by the store's stable Uber Eats ID (from the URL), so a
# # #     # store listed twice in the sheet (copy-paste error, etc.) is only ever
# # #     # scraped once per run. Without this, Chrome visits + scrapes the same
# # #     # store twice - wasted time even though excel_formatter.py's own dedup
# # #     # passes would clean the OUTPUT file anyway. Rows with a blank/unparseable
# # #     # website_url are left alone here (not collapsed against each other) and
# # #     # get skipped individually inside the scrape loop as before.
# # #     if 'website_url' in input_df.columns:
# # #         input_df['_dedup_store_id'] = input_df['website_url'].apply(extract_store_id)
# # #         has_id = input_df['_dedup_store_id'].ne('')
# # #         id_rows = input_df[has_id]
# # #         blank_rows = input_df[~has_id]

# # #         dupe_mask = id_rows.duplicated(subset='_dedup_store_id', keep=False)
# # #         if dupe_mask.any():
# # #             dupe_urls = sorted(id_rows.loc[dupe_mask, 'website_url'].astype(str).unique())
# # #             logging.warning(
# # #                 f"Found {int(dupe_mask.sum())} duplicate row(s) in input.xlsx by store ID - "
# # #                 f"keeping only the first occurrence of each. Duplicated URLs: {dupe_urls}"
# # #             )

# # #         before_rows = len(input_df)
# # #         id_rows = id_rows.drop_duplicates(subset='_dedup_store_id', keep='first')
# # #         input_df = pd.concat([id_rows, blank_rows]).sort_index().drop(columns='_dedup_store_id')
# # #         after_rows = len(input_df)
# # #         logging.info(
# # #             f"Loaded {after_rows} row(s) from input.xlsx "
# # #             f"({before_rows - after_rows} duplicate store row(s) removed)"
# # #         )

# # #     # Extract settings safely
# # #     dynamic_recipient = str(input_df['email'].dropna().iloc[0]) if 'email' in input_df.columns else "recipient@gmail.com"
# # #     total_expected_runs = int(input_df['runs'].iloc[0]) if 'runs' in input_df.columns else 1
# # #     run_interval = int(input_df['interval'].iloc[0]) if 'interval' in input_df.columns else 0
# # #     run_unit = str(input_df['unit'].iloc[0]).lower() if 'unit' in input_df.columns else "minutes"
    
# # #     sleep_seconds = run_interval * (3600 if "hour" in run_unit else (1 if "second" in run_unit else 60))

# # #     # --- ROBUSTNESS TUNING (anti stale-duplicate + auto-recovery) ---
# # #     BASE_DELAY_SECS       = 3      # polite gap between stores on a clean pass
# # #     DELAY_JITTER_SECS     = 2      # random extra gap so traffic isn't perfectly robotic
# # #     # A browser restart wipes bot-clearance cookies -> new captcha. The location
# # #     # reset in scraper.py fixes the common (stale-pin) case WITHOUT restarting,
# # #     # so restarts are now a genuine last resort: only after this many stores in
# # #     # a row could not be confirmed at all.
# # #     MAX_CONSECUTIVE_FAILS = 6      # was 3; higher = far fewer sessions = far fewer captchas
# # #     SESSION_COOLDOWN_SECS = 45     # longer pause lets the rate-limit window lapse before a fresh session
# # #     RECOVERY_ROUNDS       = 2      # extra passes over ONLY the still-failing stores
# # #     RECOVERY_WAIT_SECS    = 15     # let any rate-limit window pass before a recovery pass
# # #     UNRESOLVED_STATUS     = "Temporarily Unavailable"  # client-safe label if a store truly never loads

# # #     def build_row_payload(row, status_override=None):
# # #         """Assemble a full export record for one input row (used by the final safety net)."""
# # #         url = str(row.get('website_url', '')).strip()
# # #         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
# # #         name = (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
# # #                 if '/store/' in url else 'Unknown Store')
# # #         return {
# # #             'Store_Status': status_override or "Closed",
# # #             'Rating': "", 'Review Count': "",
# # #             'Tag 1': "", 'Tag 2': "", 'Tag 3': "", 'Tag 4': "", 'Tag 5': "", 'Tag 6': "", 'Tag 7': "",
# # #             'All Tags': "", 'Address': "", 'Mobile': "", 'Timings': "",
# # #             'Timezone': tz, 'State': state, 'Store Name': name,
# # #             'Website_link': url, 'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
# # #         }

# # #     def scrape_one_row(driver, row, load_attempts=3, load_settle=5):
# # #         """Scrape a single row. Returns (payload_or_None, resolved_bool).
# # #         resolved=False means the intended store never loaded cleanly even after the
# # #         scraper's own retries -> the caller queues it for a recovery pass instead of
# # #         writing a stale/duplicate row."""
# # #         url = str(row.get('website_url', '')).strip()
# # #         if not url or url.lower() == 'nan':
# # #             return None, True
# # #         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
# # #         payload = scrape_ubereats_store_dynamically(
# # #             driver, url, tz, load_attempts=load_attempts, load_settle=load_settle
# # #         )
# # #         payload.update({
# # #             'Timezone': tz, 'State': state,
# # #             'Store Name': (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
# # #                            if '/store/' in url else 'Unknown Store'),
# # #             'Website_link': url,
# # #             'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
# # #         })
# # #         resolved = payload.get('Store_Status') != "Load Failed"
# # #         return payload, resolved

# # #     # --- THE MAIN LOOP ---
# # #     for current_run in range(1, total_expected_runs + 1):
# # #         logging.info(f"--- STARTING RUN [{current_run}/{total_expected_runs}] ---")
# # #         driver = get_chrome_driver()
# # #         results_by_key = {}   # store_id -> payload (ONE record per store; recovery overwrites)
# # #         pending = []          # rows that still need a clean scrape
# # #         consecutive_fails = 0

# # #         # ---- PASS 1: every store, with browser-session self-healing ----
# # #         try:
# # #             for idx, row in input_df.iterrows():
# # #                 url = str(row.get('website_url', '')).strip()
# # #                 if not url or url.lower() == 'nan':
# # #                     continue

# # #                 raw_name = url.split('/store/')[1].split('/')[0] if '/store/' in url else "Unknown Store"
# # #                 clean_name = html.unescape(unquote(raw_name).replace('-', ' ')).title()
# # #                 logging.info(f"Processing Row [{idx+1}]: {clean_name}")

# # #                 try:
# # #                     payload, resolved = scrape_one_row(driver, row)
# # #                 except Exception as e:
# # #                     logging.error(f"Failed to scrape {url}: {e}")
# # #                     payload, resolved = None, False

# # #                 if payload is not None and resolved:
# # #                     results_by_key[extract_store_id(url) or url] = payload
# # #                     consecutive_fails = 0
# # #                 else:
# # #                     pending.append(row)          # Load Failed OR hard exception -> retry later
# # #                     consecutive_fails += 1

# # #                 # Session self-heal: repeated misses usually mean THIS Chrome session got
# # #                 # throttled / bot-walled. A fresh session (new temp profile + cookies)
# # #                 # almost always clears it.
# # #                 if consecutive_fails >= MAX_CONSECUTIVE_FAILS:
# # #                     logging.warning("Repeated load failures - refreshing browser session...")
# # #                     try: driver.quit()
# # #                     except Exception: pass
# # #                     time.sleep(SESSION_COOLDOWN_SECS)
# # #                     driver = get_chrome_driver()
# # #                     consecutive_fails = 0

# # #                 time.sleep(BASE_DELAY_SECS + random.uniform(0, DELAY_JITTER_SECS))
# # #         finally:
# # #             try: driver.quit()
# # #             except Exception: pass

# # #         # ---- RECOVERY PASSES: only the stragglers, fresh session, more patience ----
# # #         for rnd in range(1, RECOVERY_ROUNDS + 1):
# # #             if not pending:
# # #                 break
# # #             logging.info(f"--- RECOVERY PASS {rnd}/{RECOVERY_ROUNDS}: retrying {len(pending)} store(s) ---")
# # #             time.sleep(RECOVERY_WAIT_SECS)
# # #             driver = get_chrome_driver()
# # #             still_pending = []
# # #             try:
# # #                 for row in pending:
# # #                     url = str(row.get('website_url', '')).strip()
# # #                     try:
# # #                         payload, resolved = scrape_one_row(driver, row, load_attempts=4, load_settle=8)
# # #                     except Exception as e:
# # #                         logging.error(f"Recovery scrape error for {url}: {e}")
# # #                         payload, resolved = None, False
# # #                     if payload is not None and resolved:
# # #                         results_by_key[extract_store_id(url) or url] = payload
# # #                         logging.info(f"Recovered on retry: {url}")
# # #                     else:
# # #                         still_pending.append(row)
# # #                     time.sleep(BASE_DELAY_SECS + random.uniform(1, DELAY_JITTER_SECS + 1))
# # #             finally:
# # #                 try: driver.quit()
# # #                 except Exception: pass
# # #             pending = still_pending

# # #         # ---- FINAL SAFETY NET: never emit "Load Failed". Anything that still would not
# # #         #      load after every retry + fresh session gets an honest, client-safe label.
# # #         #      In practice this is empty, or a store that genuinely is unreachable. ----
# # #         for row in pending:
# # #             url = str(row.get('website_url', '')).strip()
# # #             if not url or url.lower() == 'nan':
# # #                 continue
# # #             logging.warning(f"Unresolved after all retries -> '{UNRESOLVED_STATUS}': {url}")
# # #             results_by_key[extract_store_id(url) or url] = build_row_payload(row, status_override=UNRESOLVED_STATUS)

# # #         master_records = list(results_by_key.values())

# # #         if master_records:
# # #             saved_file = format_and_export_excel(master_records)
# # #             logging.info(f"Report saved: {saved_file}")
# # #             deliver_report_via_email(saved_file, dynamic_recipient)

# # #         if current_run < total_expected_runs:
# # #             time.sleep(sleep_seconds)

# # #     logging.info("All sessions complete.")





















# # # #main.py part of forced closed to add
# # # import smtplib
# # # import logging
# # # import time
# # # import os
# # # import tempfile
# # # import html
# # # import platform
# # # import sys
# # # import multiprocessing
# # # import random
# # # import pandas as pd
# # # from urllib.parse import unquote
# # # from email.mime.text import MIMEText
# # # from email.mime.multipart import MIMEMultipart
# # # from email.mime.base import MIMEBase
# # # from email import encoders
# # # from email.header import Header

# # # # Selenium
# # # from selenium import webdriver
# # # from selenium.webdriver.chrome.service import Service
# # # from selenium.webdriver.chrome.options import Options
# # # from webdriver_manager.chrome import ChromeDriverManager

# # # # Local modules
# # # from config import SMTP_SERVER, SMTP_PORT, SENDER_EMAIL, SENDER_PASSWORD
# # # from scraper import scrape_ubereats_store_dynamically, get_failure_reason
# # # from excel_formatter import format_and_export_excel
# # # from excel_formatter import deliver_report_via_email
# # # from timezone_utils import determine_timezone_and_state, extract_store_id

# # # # Logging Setup
# # # logger = logging.getLogger()
# # # logger.setLevel(logging.INFO)
# # # # Anchor the log file next to the .exe (frozen) or this script, so it is
# # # # always written to a known, writable location.
# # # _log_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
# # # file_handler = logging.FileHandler(os.path.join(_log_dir, "scraper.log"))
# # # file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
# # # logger.addHandler(file_handler)
# # # console_handler = logging.StreamHandler(sys.stdout)
# # # console_handler.setFormatter(logging.Formatter("%(message)s"))
# # # logger.addHandler(console_handler)
# # # # Keep the granular load/verify trail (logger name "scraper.loadwatch") in the
# # # # log FILE only - the console output stays exactly as it was.
# # # console_handler.addFilter(lambda record: record.name != "scraper.loadwatch")

# # # def app_base_dir():
# # #     # Folder where the .exe (when frozen) or this script lives. Used to find a
# # #     # bundled chromedriver.exe shipped next to the program.
# # #     if getattr(sys, 'frozen', False):
# # #         return os.path.dirname(sys.executable)
# # #     return os.path.dirname(os.path.abspath(__file__))


# # # def get_chrome_driver():
# # #     options = Options()
# # #     options.add_argument('--window-size=1440,900')
# # #     options.add_argument('--disable-blink-features=AutomationControlled')
# # #     options.add_argument('--no-sandbox')
# # #     options.add_argument('--disable-dev-shm-usage')
# # #     options.add_argument('--disable-gpu')
# # #     options.add_argument(f'--user-data-dir={tempfile.mkdtemp(prefix="ue_chrome_")}')
# # #     options.add_experimental_option("excludeSwitches", ["enable-automation"])
# # #     options.add_experimental_option('useAutomationExtension', False)

# # #     # Driver resolution order (this is what fixes the .exe "chrome error"):
# # #     #   1) a chromedriver.exe shipped NEXT TO the program  -> nothing to download,
# # #     #      works offline / on locked-down client machines, no version pin to break.
# # #     #   2) Selenium Manager (Selenium >= 4.6) -> auto-matches whatever Chrome the
# # #     #      client actually has installed. No hardcoded "148.0.7778" to go stale.
# # #     driver = None
# # #     local_driver = os.path.join(app_base_dir(), "chromedriver.exe")
# # #     try:
# # #         if os.path.exists(local_driver):
# # #             logging.info(f"Using bundled chromedriver: {local_driver}")
# # #             driver = webdriver.Chrome(service=Service(local_driver), options=options)
# # #         else:
# # #             driver = webdriver.Chrome(options=options)
# # #     except Exception as e:
# # #         logging.error(f"Chrome failed to start ({e}); retrying via Selenium Manager...")
# # #         driver = webdriver.Chrome(options=options)

# # #     driver.set_page_load_timeout(60)
# # #     driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
# # #         "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
# # #     })
# # #     return driver

# # # if __name__ == "__main__":
# # #     # CRITICAL for a PyInstaller build: without freeze_support(), a frozen
# # #     # Windows .exe can relaunch itself in a loop (the "exe freezes / opens
# # #     # many windows" symptom). Must be the first line under __main__.
# # #     multiprocessing.freeze_support()
# # #     # Run from the folder the .exe lives in, so input.xlsx / output folder
# # #     # are found no matter where the user launches it from.
# # #     os.chdir(app_base_dir())

# # #     input_file = "input.xlsx"
# # #     if not os.path.exists(input_file):
# # #         logging.error("input.xlsx not found!")
# # #         sys.exit(1)

# # #     input_df = pd.read_excel(input_file)

# # #     # Zip column detection: your input sheet's zip header may not be spelled
# # #     # exactly "zipcode" (could be "Zip Code", "ZIP", "zip_code", etc). A
# # #     # hardcoded exact-name lookup silently returns "" for every row when the
# # #     # header doesn't match, which sends every single store to "Unknown
# # #     # Timezone" -- looks like a formatting bug but is actually a missed column.
# # #     ZIP_COLUMN_ALIASES = ['zipcode', 'zip code', 'zip_code', 'zip', 'postal code', 'postalcode', 'postal_code']
# # #     zip_column = None
# # #     for col in input_df.columns:
# # #         if str(col).strip().lower() in ZIP_COLUMN_ALIASES:
# # #             zip_column = col
# # #             break
# # #     if zip_column is None:
# # #         logging.warning(
# # #             f"No zip/postal code column found (columns present: {list(input_df.columns)}). "
# # #             "Every store will show as 'Unknown Timezone' until the input sheet has a "
# # #             "recognizable zip column (zipcode / zip code / zip / postal code)."
# # #         )

# # #     # --- Duplicate-row protection (pre-scrape) ---
# # #     # Dedup input.xlsx by the store's stable Uber Eats ID (from the URL), so a
# # #     # store listed twice in the sheet (copy-paste error, etc.) is only ever
# # #     # scraped once per run. Without this, Chrome visits + scrapes the same
# # #     # store twice - wasted time even though excel_formatter.py's own dedup
# # #     # passes would clean the OUTPUT file anyway. Rows with a blank/unparseable
# # #     # website_url are left alone here (not collapsed against each other) and
# # #     # get skipped individually inside the scrape loop as before.
# # #     if 'website_url' in input_df.columns:
# # #         input_df['_dedup_store_id'] = input_df['website_url'].apply(extract_store_id)
# # #         has_id = input_df['_dedup_store_id'].ne('')
# # #         id_rows = input_df[has_id]
# # #         blank_rows = input_df[~has_id]

# # #         dupe_mask = id_rows.duplicated(subset='_dedup_store_id', keep=False)
# # #         if dupe_mask.any():
# # #             dupe_urls = sorted(id_rows.loc[dupe_mask, 'website_url'].astype(str).unique())
# # #             logging.warning(
# # #                 f"Found {int(dupe_mask.sum())} duplicate row(s) in input.xlsx by store ID - "
# # #                 f"keeping only the first occurrence of each. Duplicated URLs: {dupe_urls}"
# # #             )

# # #         before_rows = len(input_df)
# # #         id_rows = id_rows.drop_duplicates(subset='_dedup_store_id', keep='first')
# # #         input_df = pd.concat([id_rows, blank_rows]).sort_index().drop(columns='_dedup_store_id')
# # #         after_rows = len(input_df)
# # #         logging.info(
# # #             f"Loaded {after_rows} row(s) from input.xlsx "
# # #             f"({before_rows - after_rows} duplicate store row(s) removed)"
# # #         )

# # #     # Extract settings safely
# # #     dynamic_recipient = str(input_df['email'].dropna().iloc[0]) if 'email' in input_df.columns else "recipient@gmail.com"
# # #     total_expected_runs = int(input_df['runs'].iloc[0]) if 'runs' in input_df.columns else 1
# # #     run_interval = int(input_df['interval'].iloc[0]) if 'interval' in input_df.columns else 0
# # #     run_unit = str(input_df['unit'].iloc[0]).lower() if 'unit' in input_df.columns else "minutes"
    
# # #     sleep_seconds = run_interval * (3600 if "hour" in run_unit else (1 if "second" in run_unit else 60))

# # #     # --- ROBUSTNESS TUNING (anti stale-duplicate + auto-recovery) ---
# # #     BASE_DELAY_SECS       = 3      # polite gap between stores on a clean pass
# # #     DELAY_JITTER_SECS     = 2      # random extra gap so traffic isn't perfectly robotic
# # #     # A browser restart wipes bot-clearance cookies -> new captcha. The location
# # #     # reset in scraper.py fixes the common (stale-pin) case WITHOUT restarting,
# # #     # so restarts are now a genuine last resort: only after this many stores in
# # #     # a row could not be confirmed at all.
# # #     MAX_CONSECUTIVE_FAILS = 6      # was 3; higher = far fewer sessions = far fewer captchas
# # #     SESSION_COOLDOWN_SECS = 45     # longer pause lets the rate-limit window lapse before a fresh session
# # #     RECOVERY_ROUNDS       = 2      # extra passes over ONLY the still-failing stores
# # #     RECOVERY_WAIT_SECS    = 15     # let any rate-limit window pass before a recovery pass
# # #     UNRESOLVED_STATUS     = "Temporarily Unavailable"  # client-safe label if a store truly never loads

# # #     def build_row_payload(row, status_override=None):
# # #         """Assemble a full export record for one input row (used by the final safety net)."""
# # #         url = str(row.get('website_url', '')).strip()
# # #         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
# # #         name = (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
# # #                 if '/store/' in url else 'Unknown Store')
# # #         return {
# # #             'Store_Status': status_override or "Closed",
# # #             'Rating': "", 'Review Count': "",
# # #             'Tag 1': "", 'Tag 2': "", 'Tag 3': "", 'Tag 4': "", 'Tag 5': "", 'Tag 6': "", 'Tag 7': "",
# # #             'All Tags': "", 'Address': "", 'Mobile': "", 'Timings': "",
# # #             'Timezone': tz, 'State': state, 'Store Name': name,
# # #             'Website_link': url, 'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
# # #         }

# # #     def scrape_one_row(driver, row, nav_attempts=3, pin_attempts=3, load_settle=5):
# # #         """Scrape a single row. Returns (payload_or_None, resolved_bool).
# # #         resolved=False means the intended store never loaded cleanly even after the
# # #         scraper's own retries -> the caller queues it for a recovery pass instead of
# # #         writing a stale/duplicate row."""
# # #         url = str(row.get('website_url', '')).strip()
# # #         if not url or url.lower() == 'nan':
# # #             return None, True
# # #         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
# # #         payload = scrape_ubereats_store_dynamically(
# # #             driver, url, tz, nav_attempts=nav_attempts,
# # #             pin_attempts=pin_attempts, load_settle=load_settle
# # #         )
# # #         payload.update({
# # #             'Timezone': tz, 'State': state,
# # #             'Store Name': (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
# # #                            if '/store/' in url else 'Unknown Store'),
# # #             'Website_link': url,
# # #             'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
# # #         })
# # #         resolved = payload.get('Store_Status') != "Load Failed"
# # #         return payload, resolved

# # #     # --- THE MAIN LOOP ---
# # #     for current_run in range(1, total_expected_runs + 1):
# # #         logging.info(f"--- STARTING RUN [{current_run}/{total_expected_runs}] ---")
# # #         driver = get_chrome_driver()
# # #         results_by_key = {}   # store_id -> payload (ONE record per store; recovery overwrites)
# # #         pending = []          # rows that still need a clean scrape
# # #         consecutive_fails = 0

# # #         # ---- PASS 1: every store, with browser-session self-healing ----
# # #         try:
# # #             for idx, row in input_df.iterrows():
# # #                 url = str(row.get('website_url', '')).strip()
# # #                 if not url or url.lower() == 'nan':
# # #                     continue

# # #                 raw_name = url.split('/store/')[1].split('/')[0] if '/store/' in url else "Unknown Store"
# # #                 clean_name = html.unescape(unquote(raw_name).replace('-', ' ')).title()
# # #                 logging.info(f"Processing Row [{idx+1}]: {clean_name}")

# # #                 try:
# # #                     payload, resolved = scrape_one_row(driver, row)
# # #                 except Exception as e:
# # #                     logging.error(f"Failed to scrape {url}: {e}")
# # #                     payload, resolved = None, False

# # #                 if payload is not None and resolved:
# # #                     results_by_key[extract_store_id(url) or url] = payload
# # #                     consecutive_fails = 0
# # #                 else:
# # #                     pending.append(row)          # Load Failed OR hard exception -> retry later
# # #                     consecutive_fails += 1

# # #                 # Session self-heal: repeated misses usually mean THIS Chrome session got
# # #                 # throttled / bot-walled. A fresh session (new temp profile + cookies)
# # #                 # almost always clears it.
# # #                 if consecutive_fails >= MAX_CONSECUTIVE_FAILS:
# # #                     logging.warning("Repeated load failures - refreshing browser session...")
# # #                     try: driver.quit()
# # #                     except Exception: pass
# # #                     time.sleep(SESSION_COOLDOWN_SECS)
# # #                     driver = get_chrome_driver()
# # #                     consecutive_fails = 0

# # #                 time.sleep(BASE_DELAY_SECS + random.uniform(0, DELAY_JITTER_SECS))
# # #         finally:
# # #             try: driver.quit()
# # #             except Exception: pass

# # #         # ---- RECOVERY PASSES: only the stragglers, fresh session, more patience ----
# # #         for rnd in range(1, RECOVERY_ROUNDS + 1):
# # #             if not pending:
# # #                 break
# # #             logging.info(f"--- RECOVERY PASS {rnd}/{RECOVERY_ROUNDS}: retrying {len(pending)} store(s) ---")
# # #             time.sleep(RECOVERY_WAIT_SECS)
# # #             driver = get_chrome_driver()
# # #             still_pending = []
# # #             try:
# # #                 for row in pending:
# # #                     url = str(row.get('website_url', '')).strip()
# # #                     try:
# # #                         payload, resolved = scrape_one_row(driver, row, nav_attempts=4, pin_attempts=4, load_settle=8)
# # #                     except Exception as e:
# # #                         logging.error(f"Recovery scrape error for {url}: {e}")
# # #                         payload, resolved = None, False
# # #                     if payload is not None and resolved:
# # #                         results_by_key[extract_store_id(url) or url] = payload
# # #                         logging.info(f"Recovered on retry: {url}")
# # #                     else:
# # #                         still_pending.append(row)
# # #                     time.sleep(BASE_DELAY_SECS + random.uniform(1, DELAY_JITTER_SECS + 1))
# # #             finally:
# # #                 try: driver.quit()
# # #                 except Exception: pass
# # #             pending = still_pending

# # #         # ---- FINAL SAFETY NET: never emit "Load Failed". Anything that still would
# # #         #      not load after every retry + fresh session gets an honest, client-safe
# # #         #      label AND is captured in the failed-store list, with the reason why. ----
# # #         failed_stores = []
# # #         for row in pending:
# # #             url = str(row.get('website_url', '')).strip()
# # #             if not url or url.lower() == 'nan':
# # #                 continue
# # #             reason = get_failure_reason(url)
# # #             logging.warning(f"Unresolved after all retries -> '{UNRESOLVED_STATUS}': {url}")
# # #             results_by_key[extract_store_id(url) or url] = build_row_payload(row, status_override=UNRESOLVED_STATUS)
# # #             raw = url.split('/store/')[1].split('/')[0] if '/store/' in url else "Unknown Store"
# # #             failed_stores.append({
# # #                 "name": html.unescape(unquote(raw).replace('-', ' ')).title(),
# # #                 "zip": str(row.get(zip_column, '')) if zip_column else '',
# # #                 "url": url,
# # #                 "reason": reason,
# # #             })

# # #         master_records = list(results_by_key.values())

# # #         # ---- RUN SUMMARY + FAILED-STORE LIST (log file) --------------------------
# # #         # Every input row is accounted for: either scraped, or listed below with the
# # #         # reason it could not be. Nothing is ever silently dropped or duplicated.
# # #         total_rows = sum(
# # #             1 for _, r in input_df.iterrows()
# # #             if str(r.get('website_url', '')).strip()
# # #             and str(r.get('website_url', '')).strip().lower() != 'nan'
# # #         )
# # #         n_failed = len(failed_stores)
# # #         n_ok = len(master_records) - n_failed

# # #         logging.info("=" * 70)
# # #         logging.info(f"RUN SUMMARY [{current_run}/{total_expected_runs}]")
# # #         logging.info(f"  Stores in input file : {total_rows}")
# # #         logging.info(f"  Scraped successfully : {n_ok}")
# # #         logging.info(f"  Not scraped          : {n_failed}")
# # #         logging.info(f"  Rows in report       : {len(master_records)}")
# # #         if total_rows and len(master_records) != total_rows:
# # #             logging.error(f"  ROW COUNT MISMATCH - expected {total_rows}, got {len(master_records)}")

# # #         if failed_stores:
# # #             logging.warning("-" * 70)
# # #             logging.warning(f"STORES NOT SCRAPED ({n_failed}) - listed with reason:")
# # #             for i, fs in enumerate(failed_stores, 1):
# # #                 zip_part = f" | zip {fs['zip']}" if fs['zip'] else ""
# # #                 logging.warning(f"  {i:>3}. {fs['name']}{zip_part}")
# # #                 logging.warning(f"       url    : {fs['url']}")
# # #                 logging.warning(f"       reason : {fs['reason']}")
# # #             logging.warning("-" * 70)
# # #         else:
# # #             logging.info("  Not-scraped list     : none - every store scraped cleanly")
# # #         logging.info("=" * 70)

# # #         if master_records:
# # #             saved_file = format_and_export_excel(master_records)
# # #             logging.info(f"Report saved: {saved_file}")
# # #             deliver_report_via_email(saved_file, dynamic_recipient)

# # #         if current_run < total_expected_runs:
# # #             time.sleep(sleep_seconds)

# # #     logging.info("All sessions complete.")
# # # # #main.py
# # # # import smtplib
# # # # import logging
# # # # import time
# # # # import os
# # # # import tempfile
# # # # import html
# # # # import platform
# # # # import sys
# # # # import multiprocessing
# # # # import random
# # # # import pandas as pd
# # # # from urllib.parse import unquote
# # # # from email.mime.text import MIMEText
# # # # from email.mime.multipart import MIMEMultipart
# # # # from email.mime.base import MIMEBase
# # # # from email import encoders
# # # # from email.header import Header

# # # # # Selenium
# # # # from selenium import webdriver
# # # # from selenium.webdriver.chrome.service import Service
# # # # from selenium.webdriver.chrome.options import Options
# # # # from webdriver_manager.chrome import ChromeDriverManager

# # # # # Local modules
# # # # from config import SMTP_SERVER, SMTP_PORT, SENDER_EMAIL, SENDER_PASSWORD
# # # # from scraper import scrape_ubereats_store_dynamically
# # # # from excel_formatter import format_and_export_excel
# # # # from excel_formatter import deliver_report_via_email
# # # # from timezone_utils import determine_timezone_and_state, extract_store_id

# # # # # Logging Setup
# # # # logger = logging.getLogger()
# # # # logger.setLevel(logging.INFO)
# # # # # Anchor the log file next to the .exe (frozen) or this script, so it is
# # # # # always written to a known, writable location.
# # # # _log_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
# # # # file_handler = logging.FileHandler(os.path.join(_log_dir, "scraper.log"))
# # # # file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
# # # # logger.addHandler(file_handler)
# # # # console_handler = logging.StreamHandler(sys.stdout)
# # # # console_handler.setFormatter(logging.Formatter("%(message)s"))
# # # # logger.addHandler(console_handler)
# # # # # Keep the granular load/verify trail (logger name "scraper.loadwatch") in the
# # # # # log FILE only - the console output stays exactly as it was.
# # # # console_handler.addFilter(lambda record: record.name != "scraper.loadwatch")

# # # # def app_base_dir():
# # # #     # Folder where the .exe (when frozen) or this script lives. Used to find a
# # # #     # bundled chromedriver.exe shipped next to the program.
# # # #     if getattr(sys, 'frozen', False):
# # # #         return os.path.dirname(sys.executable)
# # # #     return os.path.dirname(os.path.abspath(__file__))


# # # # def get_chrome_driver():
# # # #     options = Options()
# # # #     options.add_argument('--window-size=1440,900')
# # # #     options.add_argument('--disable-blink-features=AutomationControlled')
# # # #     options.add_argument('--no-sandbox')
# # # #     options.add_argument('--disable-dev-shm-usage')
# # # #     options.add_argument('--disable-gpu')
# # # #     options.add_argument(f'--user-data-dir={tempfile.mkdtemp(prefix="ue_chrome_")}')
# # # #     options.add_experimental_option("excludeSwitches", ["enable-automation"])
# # # #     options.add_experimental_option('useAutomationExtension', False)

# # # #     # Driver resolution order (this is what fixes the .exe "chrome error"):
# # # #     #   1) a chromedriver.exe shipped NEXT TO the program  -> nothing to download,
# # # #     #      works offline / on locked-down client machines, no version pin to break.
# # # #     #   2) Selenium Manager (Selenium >= 4.6) -> auto-matches whatever Chrome the
# # # #     #      client actually has installed. No hardcoded "148.0.7778" to go stale.
# # # #     driver = None
# # # #     local_driver = os.path.join(app_base_dir(), "chromedriver.exe")
# # # #     try:
# # # #         if os.path.exists(local_driver):
# # # #             logging.info(f"Using bundled chromedriver: {local_driver}")
# # # #             driver = webdriver.Chrome(service=Service(local_driver), options=options)
# # # #         else:
# # # #             driver = webdriver.Chrome(options=options)
# # # #     except Exception as e:
# # # #         logging.error(f"Chrome failed to start ({e}); retrying via Selenium Manager...")
# # # #         driver = webdriver.Chrome(options=options)

# # # #     driver.set_page_load_timeout(60)
# # # #     driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
# # # #         "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
# # # #     })
# # # #     return driver

# # # # if __name__ == "__main__":
# # # #     # CRITICAL for a PyInstaller build: without freeze_support(), a frozen
# # # #     # Windows .exe can relaunch itself in a loop (the "exe freezes / opens
# # # #     # many windows" symptom). Must be the first line under __main__.
# # # #     multiprocessing.freeze_support()
# # # #     # Run from the folder the .exe lives in, so input.xlsx / output folder
# # # #     # are found no matter where the user launches it from.
# # # #     os.chdir(app_base_dir())

# # # #     input_file = "input.xlsx"
# # # #     if not os.path.exists(input_file):
# # # #         logging.error("input.xlsx not found!")
# # # #         sys.exit(1)

# # # #     input_df = pd.read_excel(input_file)

# # # #     # Zip column detection: your input sheet's zip header may not be spelled
# # # #     # exactly "zipcode" (could be "Zip Code", "ZIP", "zip_code", etc). A
# # # #     # hardcoded exact-name lookup silently returns "" for every row when the
# # # #     # header doesn't match, which sends every single store to "Unknown
# # # #     # Timezone" -- looks like a formatting bug but is actually a missed column.
# # # #     ZIP_COLUMN_ALIASES = ['zipcode', 'zip code', 'zip_code', 'zip', 'postal code', 'postalcode', 'postal_code']
# # # #     zip_column = None
# # # #     for col in input_df.columns:
# # # #         if str(col).strip().lower() in ZIP_COLUMN_ALIASES:
# # # #             zip_column = col
# # # #             break
# # # #     if zip_column is None:
# # # #         logging.warning(
# # # #             f"No zip/postal code column found (columns present: {list(input_df.columns)}). "
# # # #             "Every store will show as 'Unknown Timezone' until the input sheet has a "
# # # #             "recognizable zip column (zipcode / zip code / zip / postal code)."
# # # #         )

# # # #     # --- Duplicate-row protection (pre-scrape) ---
# # # #     # Dedup input.xlsx by the store's stable Uber Eats ID (from the URL), so a
# # # #     # store listed twice in the sheet (copy-paste error, etc.) is only ever
# # # #     # scraped once per run. Without this, Chrome visits + scrapes the same
# # # #     # store twice - wasted time even though excel_formatter.py's own dedup
# # # #     # passes would clean the OUTPUT file anyway. Rows with a blank/unparseable
# # # #     # website_url are left alone here (not collapsed against each other) and
# # # #     # get skipped individually inside the scrape loop as before.
# # # #     if 'website_url' in input_df.columns:
# # # #         input_df['_dedup_store_id'] = input_df['website_url'].apply(extract_store_id)
# # # #         has_id = input_df['_dedup_store_id'].ne('')
# # # #         id_rows = input_df[has_id]
# # # #         blank_rows = input_df[~has_id]

# # # #         dupe_mask = id_rows.duplicated(subset='_dedup_store_id', keep=False)
# # # #         if dupe_mask.any():
# # # #             dupe_urls = sorted(id_rows.loc[dupe_mask, 'website_url'].astype(str).unique())
# # # #             logging.warning(
# # # #                 f"Found {int(dupe_mask.sum())} duplicate row(s) in input.xlsx by store ID - "
# # # #                 f"keeping only the first occurrence of each. Duplicated URLs: {dupe_urls}"
# # # #             )

# # # #         before_rows = len(input_df)
# # # #         id_rows = id_rows.drop_duplicates(subset='_dedup_store_id', keep='first')
# # # #         input_df = pd.concat([id_rows, blank_rows]).sort_index().drop(columns='_dedup_store_id')
# # # #         after_rows = len(input_df)
# # # #         logging.info(
# # # #             f"Loaded {after_rows} row(s) from input.xlsx "
# # # #             f"({before_rows - after_rows} duplicate store row(s) removed)"
# # # #         )

# # # #     # Extract settings safely
# # # #     dynamic_recipient = str(input_df['email'].dropna().iloc[0]) if 'email' in input_df.columns else "recipient@gmail.com"
# # # #     total_expected_runs = int(input_df['runs'].iloc[0]) if 'runs' in input_df.columns else 1
# # # #     run_interval = int(input_df['interval'].iloc[0]) if 'interval' in input_df.columns else 0
# # # #     run_unit = str(input_df['unit'].iloc[0]).lower() if 'unit' in input_df.columns else "minutes"
    
# # # #     sleep_seconds = run_interval * (3600 if "hour" in run_unit else (1 if "second" in run_unit else 60))

# # # #     # --- ROBUSTNESS TUNING (anti stale-duplicate + auto-recovery) ---
# # # #     BASE_DELAY_SECS       = 3      # polite gap between stores on a clean pass
# # # #     DELAY_JITTER_SECS     = 2      # random extra gap so traffic isn't perfectly robotic
# # # #     # A browser restart wipes bot-clearance cookies -> new captcha. The location
# # # #     # reset in scraper.py fixes the common (stale-pin) case WITHOUT restarting,
# # # #     # so restarts are now a genuine last resort: only after this many stores in
# # # #     # a row could not be confirmed at all.
# # # #     MAX_CONSECUTIVE_FAILS = 6      # was 3; higher = far fewer sessions = far fewer captchas
# # # #     SESSION_COOLDOWN_SECS = 45     # longer pause lets the rate-limit window lapse before a fresh session
# # # #     RECOVERY_ROUNDS       = 2      # extra passes over ONLY the still-failing stores
# # # #     RECOVERY_WAIT_SECS    = 15     # let any rate-limit window pass before a recovery pass
# # # #     UNRESOLVED_STATUS     = "Temporarily Unavailable"  # client-safe label if a store truly never loads

# # # #     def build_row_payload(row, status_override=None):
# # # #         """Assemble a full export record for one input row (used by the final safety net)."""
# # # #         url = str(row.get('website_url', '')).strip()
# # # #         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
# # # #         name = (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
# # # #                 if '/store/' in url else 'Unknown Store')
# # # #         return {
# # # #             'Store_Status': status_override or "Closed",
# # # #             'Rating': "", 'Review Count': "",
# # # #             'Tag 1': "", 'Tag 2': "", 'Tag 3': "", 'Tag 4': "", 'Tag 5': "", 'Tag 6': "", 'Tag 7': "",
# # # #             'All Tags': "", 'Address': "", 'Mobile': "", 'Timings': "",
# # # #             'Timezone': tz, 'State': state, 'Store Name': name,
# # # #             'Website_link': url, 'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
# # # #         }

# # # #     def scrape_one_row(driver, row, load_attempts=3, load_settle=5):
# # # #         """Scrape a single row. Returns (payload_or_None, resolved_bool).
# # # #         resolved=False means the intended store never loaded cleanly even after the
# # # #         scraper's own retries -> the caller queues it for a recovery pass instead of
# # # #         writing a stale/duplicate row."""
# # # #         url = str(row.get('website_url', '')).strip()
# # # #         if not url or url.lower() == 'nan':
# # # #             return None, True
# # # #         state, tz = determine_timezone_and_state(row.get(zip_column, '') if zip_column else '')
# # # #         payload = scrape_ubereats_store_dynamically(
# # # #             driver, url, tz, load_attempts=load_attempts, load_settle=load_settle
# # # #         )
# # # #         payload.update({
# # # #             'Timezone': tz, 'State': state,
# # # #             'Store Name': (html.unescape(unquote(url.split('/store/')[1].split('/')[0])).title().replace('-', ' ')
# # # #                            if '/store/' in url else 'Unknown Store'),
# # # #             'Website_link': url,
# # # #             'Zipcode': str(row.get(zip_column, '')) if zip_column else ''
# # # #         })
# # # #         resolved = payload.get('Store_Status') != "Load Failed"
# # # #         return payload, resolved

# # # #     # --- THE MAIN LOOP ---
# # # #     for current_run in range(1, total_expected_runs + 1):
# # # #         logging.info(f"--- STARTING RUN [{current_run}/{total_expected_runs}] ---")
# # # #         driver = get_chrome_driver()
# # # #         results_by_key = {}   # store_id -> payload (ONE record per store; recovery overwrites)
# # # #         pending = []          # rows that still need a clean scrape
# # # #         consecutive_fails = 0

# # # #         # ---- PASS 1: every store, with browser-session self-healing ----
# # # #         try:
# # # #             for idx, row in input_df.iterrows():
# # # #                 url = str(row.get('website_url', '')).strip()
# # # #                 if not url or url.lower() == 'nan':
# # # #                     continue

# # # #                 raw_name = url.split('/store/')[1].split('/')[0] if '/store/' in url else "Unknown Store"
# # # #                 clean_name = html.unescape(unquote(raw_name).replace('-', ' ')).title()
# # # #                 logging.info(f"Processing Row [{idx+1}]: {clean_name}")

# # # #                 try:
# # # #                     payload, resolved = scrape_one_row(driver, row)
# # # #                 except Exception as e:
# # # #                     logging.error(f"Failed to scrape {url}: {e}")
# # # #                     payload, resolved = None, False

# # # #                 if payload is not None and resolved:
# # # #                     results_by_key[extract_store_id(url) or url] = payload
# # # #                     consecutive_fails = 0
# # # #                 else:
# # # #                     pending.append(row)          # Load Failed OR hard exception -> retry later
# # # #                     consecutive_fails += 1

# # # #                 # Session self-heal: repeated misses usually mean THIS Chrome session got
# # # #                 # throttled / bot-walled. A fresh session (new temp profile + cookies)
# # # #                 # almost always clears it.
# # # #                 if consecutive_fails >= MAX_CONSECUTIVE_FAILS:
# # # #                     logging.warning("Repeated load failures - refreshing browser session...")
# # # #                     try: driver.quit()
# # # #                     except Exception: pass
# # # #                     time.sleep(SESSION_COOLDOWN_SECS)
# # # #                     driver = get_chrome_driver()
# # # #                     consecutive_fails = 0

# # # #                 time.sleep(BASE_DELAY_SECS + random.uniform(0, DELAY_JITTER_SECS))
# # # #         finally:
# # # #             try: driver.quit()
# # # #             except Exception: pass

# # # #         # ---- RECOVERY PASSES: only the stragglers, fresh session, more patience ----
# # # #         for rnd in range(1, RECOVERY_ROUNDS + 1):
# # # #             if not pending:
# # # #                 break
# # # #             logging.info(f"--- RECOVERY PASS {rnd}/{RECOVERY_ROUNDS}: retrying {len(pending)} store(s) ---")
# # # #             time.sleep(RECOVERY_WAIT_SECS)
# # # #             driver = get_chrome_driver()
# # # #             still_pending = []
# # # #             try:
# # # #                 for row in pending:
# # # #                     url = str(row.get('website_url', '')).strip()
# # # #                     try:
# # # #                         payload, resolved = scrape_one_row(driver, row, load_attempts=4, load_settle=8)
# # # #                     except Exception as e:
# # # #                         logging.error(f"Recovery scrape error for {url}: {e}")
# # # #                         payload, resolved = None, False
# # # #                     if payload is not None and resolved:
# # # #                         results_by_key[extract_store_id(url) or url] = payload
# # # #                         logging.info(f"Recovered on retry: {url}")
# # # #                     else:
# # # #                         still_pending.append(row)
# # # #                     time.sleep(BASE_DELAY_SECS + random.uniform(1, DELAY_JITTER_SECS + 1))
# # # #             finally:
# # # #                 try: driver.quit()
# # # #                 except Exception: pass
# # # #             pending = still_pending

# # # #         # ---- FINAL SAFETY NET: never emit "Load Failed". Anything that still would not
# # # #         #      load after every retry + fresh session gets an honest, client-safe label.
# # # #         #      In practice this is empty, or a store that genuinely is unreachable. ----
# # # #         for row in pending:
# # # #             url = str(row.get('website_url', '')).strip()
# # # #             if not url or url.lower() == 'nan':
# # # #                 continue
# # # #             logging.warning(f"Unresolved after all retries -> '{UNRESOLVED_STATUS}': {url}")
# # # #             results_by_key[extract_store_id(url) or url] = build_row_payload(row, status_override=UNRESOLVED_STATUS)

# # # #         master_records = list(results_by_key.values())

# # # #         if master_records:
# # # #             saved_file = format_and_export_excel(master_records)
# # # #             logging.info(f"Report saved: {saved_file}")
# # # #             deliver_report_via_email(saved_file, dynamic_recipient)

# # # #         if current_run < total_expected_runs:
# # # #             time.sleep(sleep_seconds)

# # # #     logging.info("All sessions complete.")
