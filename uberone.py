#uberone.py
"""
UBER EATS — EXTENDED (Phase 2): signed-in Uber One availability check.

STANDALONE. It does NOT import or modify main.py / scraper.py / excel_formatter.py.
It only reuses two PURE helpers (read-only) from the existing project:
    timezone_utils.extract_store_id, determine_timezone_and_state
so the approved Phase-1 code is left completely untouched.

WHAT IT DOES, per store row in input.xlsx:
    1. open the store on a Chrome profile that is ALREADY logged in to Uber Eats
    2. check for the Uber One icon  -> column  U1 Icon   ("U1icon_present" / "")
    3. set delivery location = address_2mile, reload, look for an estimated
       delivery-time line -> column  2mile   ("Available" / "Not Available")
    4. set delivery location = address_5mile, same -> column  5mile
    5. next store

WHY A DEDICATED, LOGGED-IN PROFILE
    Uber One status and the delivery-time line only render when signed in. Phase 1
    used a throwaway profile (mkdtemp) that is never logged in - useless here. This
    script points Chrome at a PERSISTENT profile folder (CHROME_PROFILE_DIR) that
    you log into ONCE by hand; every later run reuses those cookies.

FIRST-TIME SETUP (do this once)
    python uberone.py --login
    -> Chrome opens on ubereats.com in the dedicated profile. Sign in manually
       (solve any OTP/captcha), confirm you can see your account, then close it.
    From then on:  python uberone.py   (uses the saved session)

ACCOUNT RISK
    This drives a logged-in account and changes its delivery address many times per
    run. Uber may flag/suspend such an account. Run it on a dedicated account the
    client accepts that risk for. Pacing lowers the risk; it does not remove it.

SELECTORS
    Uber's location dialog uses rotating hashed CSS classes, so every selector
    below is text-anchored / structural and there are SEVERAL fallbacks per step.
    The exact live flow is confirmed on the first test run - each step logs what it
    saw to uberone.log, which is the place to look when a step misses.
"""

import os
import re
import sys
import json
import time
import random
import logging
import argparse
import tempfile
from datetime import datetime

import pandas as pd
from selenium import webdriver
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.edge.service import Service as EdgeService
from selenium.webdriver.edge.options import Options as EdgeOptions
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

# read-only reuse of pure helpers from the approved code (no edits to those files)
from timezone_utils import extract_store_id, determine_timezone_and_state

# =============================================================================
# CONFIG
# =============================================================================
# -----------------------------------------------------------------------------
# BROWSER SELECTION - resolved at RUNTIME, never baked into the .exe.
#
# This ships as a frozen .exe, so the source cannot be edited after packaging.
# The browser is therefore decided each run, in this order (first that applies):
#   1.  --browser chrome|edge          (command-line flag)
#   2.  UE_BROWSER environment variable
#   3.  settings.ini placed NEXT TO the .exe:   [browser]\n name = chrome
#   4.  DEFAULT_BROWSER below, and if that browser is not installed the launcher
#       automatically falls back to the other one.
#
# Default is Chrome: it is the portable choice for a later move to cloud / Mac
# (Edge headless on Linux is a pain), while a Windows PC without Chrome silently
# falls back to Edge, which is always present. So the same .exe "just works" on a
# Mac, a cloud box, or any of the 20+ Windows machines with no per-machine edit.
# -----------------------------------------------------------------------------
DEFAULT_BROWSER = "chrome"        # "chrome" | "edge"

PROFILE_ROOT = (os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
                else os.path.dirname(os.path.abspath(__file__)))


def _app_dir():
    return PROFILE_ROOT


def resolve_browser(cli_value=None):
    """Decide the PREFERRED browser at runtime (see order above)."""
    if cli_value and cli_value.strip().lower() in ("chrome", "edge"):
        return cli_value.strip().lower()
    env = os.environ.get("UE_BROWSER", "").strip().lower()
    if env in ("chrome", "edge"):
        return env
    try:
        import configparser
        ini = os.path.join(_app_dir(), "settings.ini")
        if os.path.exists(ini):
            cp = configparser.ConfigParser()
            cp.read(ini)
            v = cp.get("browser", "name", fallback="").strip().lower()
            if v in ("chrome", "edge"):
                return v
    except Exception:
        pass
    return DEFAULT_BROWSER


def profile_dir_for(browser):
    """One persistent, logged-in profile folder per browser, next to the program
    (so switching browsers never mixes a Chrome session into Edge)."""
    return os.path.join(_app_dir(), f"ue_profile_{browser}")


# =============================================================================
# REAL CHROME PROFILE (loaded IN PLACE, selected by the sheet's e-mail)
# =============================================================================
# The tool opens the team member's ACTUAL Chrome profile - the one already signed
# in to Uber Eats, with their extensions etc. - by pointing Chrome straight at the
# real "User Data" folder and the matching profile sub-folder. Nothing is copied
# or moved, so Chrome does NOT show "verify it's you". The only requirement is that
# all Chrome windows are CLOSED first (Chrome locks a profile that is open).
#
# The e-mail -> folder map comes from "User Data\Local State" (profile.info_cache),
# where each profile records the Google account (user_name) it is signed in to.
# =============================================================================

def find_chrome_user_data_dir():
    """Locate Chrome's real 'User Data' folder for the current OS, or None."""
    home = os.path.expanduser("~")
    plat = sys.platform
    if plat.startswith("win"):
        local = os.environ.get("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
        candidates = [os.path.join(local, "Google", "Chrome", "User Data")]
    elif plat == "darwin":
        candidates = [os.path.join(home, "Library", "Application Support", "Google", "Chrome")]
    else:
        candidates = [os.path.join(home, ".config", "google-chrome"),
                      os.path.join(home, ".config", "chromium")]
    for c in candidates:
        if os.path.isdir(c):
            return c
    return None


def list_profile_emails(user_data_dir):
    """Return {email_lower: profile_folder_name} from Local State's info_cache."""
    out = {}
    try:
        with open(os.path.join(user_data_dir, "Local State"), "r",
                  encoding="utf-8", errors="ignore") as f:
            ls = json.load(f)
        cache = ls.get("profile", {}).get("info_cache", {}) or {}
        for folder, info in cache.items():
            email = (info.get("user_name") or "").strip().lower()
            if email:
                out[email] = folder
    except Exception as e:
        log.warning(f"could not read Chrome Local State: {e}")
    return out


def find_profile_for_email(user_data_dir, email):
    """Return (profile_folder_or_None, {email: folder} mapping)."""
    mapping = list_profile_emails(user_data_dir)
    return mapping.get((email or "").strip().lower()), mapping


def resolve_real_profile(email):
    """Return (real_user_data_dir, profile_folder) for the Chrome profile matching
    `email`, to be opened IN PLACE. Blank e-mail -> the 'Default' profile.
    Raises RuntimeError with actionable guidance when it cannot be resolved.
    """
    user_data = find_chrome_user_data_dir()
    if not user_data:
        raise RuntimeError("Could not find Chrome's 'User Data' folder on this PC. "
                           "Is Google Chrome installed for this Windows user?")
    email = (email or "").strip()
    if not email:
        return user_data, "Default"
    folder, mapping = find_profile_for_email(user_data, email)
    if not folder:
        known = ", ".join(sorted(mapping.keys())) if mapping else \
            "(none - no Chrome profile is signed in with a Google account)"
        raise RuntimeError(
            f"No Chrome profile on this PC is signed in with '{email}'.\n"
            f"       Chrome profiles found: {known}\n"
            f"       Fix: open Chrome, pick the profile logged in to Uber Eats, make sure\n"
            f"       it is signed in to Chrome with '{email}' (Settings - You and Google),\n"
            f"       put a matching e-mail in input.xlsx, or leave it blank to use Default.")
    return user_data, folder

INPUT_FILE   = "input.xlsx"
STORE_URL_COL = "website_url"
ADDR_2MI_COL  = "address_2mile"
ADDR_5MI_COL  = "address_5mile"

PAGE_LOAD_TIMEOUT = 60
SETTLE_SECS       = 5        # after a navigation / reload
BETWEEN_STORES    = (6, 11)  # random polite gap (seconds) between stores
BETWEEN_ADDR      = (3, 6)   # gap between the 2-mile and 5-mile checks

# "Available" is defined by the client as: the reloaded page shows an ESTIMATED
# DELIVERY TIME. So the signal is strictly a minutes-based ETA - nothing vaguer.
# "Schedule delivery for later" is deliberately NOT counted: it is the option
# shown when order-now delivery is not offered, i.e. the opposite of available.
_DELIVERY_ESTIMATE_PATTERNS = [
    re.compile(r'\b\d{1,3}\s*[-–]\s*\d{1,3}\s*min\b', re.I),          # "25 - 40 min"
    re.compile(r'\bearliest arrival[^\n]{0,20}\d{1,3}\s*min\b', re.I),# "Earliest arrival 35 min"
    re.compile(r'\b\d{1,3}\s*min\b', re.I),                           # "35 min"
]
# Text that means the address is out of range / not served.
_NOT_AVAILABLE_MARKERS = (
    "not available", "no longer available", "out of range",
    "too far", "doesn't deliver here", "does not deliver",
    "not delivering to", "no stores", "nothing available",
)

# ---- logging -----------------------------------------------------------------
_log_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) \
    else os.path.dirname(os.path.abspath(__file__))

# Module logger only. We do NOT configure the root logger at import time - that
# would hijack logging when main.py imports this module (duplicate console lines
# + a stray uberone.log). When run standalone, _setup_standalone_logging() wires
# the handlers; when imported, log records propagate to whatever main.py set up
# (so Phase-2 messages land in scraper.log alongside everything else).
log = logging.getLogger("ue.uberone")


def _setup_standalone_logging():
    """Attach file+console handlers - only when this module is run on its own."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = logging.FileHandler(os.path.join(_log_dir, "uberone.log"))
    fh.setFormatter(fmt)
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(ch)


# =============================================================================
# DRIVER  (dedicated, persistent, logged-in profile)
# =============================================================================
def _launch(browser, headless):
    """Launch ONE browser. Raises if it (or its driver) can't start."""
    is_edge = browser == "edge"
    profile = profile_dir_for(browser)
    os.makedirs(profile, exist_ok=True)

    opts = EdgeOptions() if is_edge else ChromeOptions()
    opts.add_argument(f"--user-data-dir={profile}")     # <- login persistence
    opts.add_argument("--profile-directory=Default")
    opts.add_argument("--window-size=1440,1000")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    if headless:
        opts.add_argument("--headless=new")

    # A driver bundled next to the program wins (offline / locked-down PCs);
    # otherwise Selenium Manager fetches the matching driver automatically.
    driver_name = "msedgedriver.exe" if is_edge else "chromedriver.exe"
    local_driver = os.path.join(_app_dir(), driver_name)
    Launcher = webdriver.Edge if is_edge else webdriver.Chrome
    ServiceCls = EdgeService if is_edge else ChromeService
    if os.path.exists(local_driver):
        return Launcher(service=ServiceCls(local_driver), options=opts), profile
    return Launcher(options=opts), profile


def build_driver(preferred=None, headless=False):
    """Start the PREFERRED browser; if it isn't installed, fall back to the other.

    Returns (driver, browser_used). This is what makes one frozen .exe work
    unchanged on a Mac, a cloud box, or a Windows PC that has only Edge - it
    detects what's actually present instead of failing.

    The fallback only triggers when the preferred browser cannot start at all
    (not installed). A browser that starts but simply isn't logged in is NOT a
    fallback case - ensure_login() handles that and asks for a one-time --login.
    """
    preferred = (preferred or resolve_browser()).strip().lower()
    order = [preferred, "edge" if preferred == "chrome" else "chrome"]

    last_err = None
    for browser in order:
        try:
            driver, profile = _launch(browser, headless)
            if browser != preferred:
                log.warning(f"'{preferred}' unavailable; fell back to '{browser}'.")
            log.info(f"driver started: {browser} | profile={profile}")
            driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
            try:
                driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
                    "source": "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"
                })
            except Exception:
                pass
            return driver, browser
        except Exception as e:
            last_err = e
            log.error(f"could not start {browser}: {e}")
    raise RuntimeError(f"No usable browser (tried {order}). Last error: {last_err}")


# The "Log in" / "Sign up" controls Uber Eats renders ONLY when signed out.
# Their presence on a loaded page is the authoritative 'logged out' signal - that
# is exactly what separates the two header states: signed-out shows these buttons;
# signed-in shows a real delivery address + cart instead. Matched as actual header
# controls (exact button/link text), NOT loose body text, so the words "log in"
# sitting in a footer or marketing block can never cause a false 'logged out'.
_LOGIN_CTA_XPATHS = (
    "//a[normalize-space(.)='Log in']",
    "//button[normalize-space(.)='Log in']",
    "//a[normalize-space(.)='Sign up']",
    "//button[normalize-space(.)='Sign up']",
    "//a[normalize-space(.)='Sign in']",
    "//button[normalize-space(.)='Sign in']",
    "//*[@data-testid='login-button']",
    "//*[@data-testid='signup-button']",
    "//a[contains(@href,'/login')]",
)


def _has_login_cta(driver):
    """True if a VISIBLE 'Log in' / 'Sign up' control is on the page (= signed OUT).

    Visibility is required so a hidden /login link inside a collapsed menu (which
    can exist even while signed in) does not count.
    """
    for xp in _LOGIN_CTA_XPATHS:
        try:
            for el in driver.find_elements(By.XPATH, xp):
                try:
                    if el.is_displayed():
                        return True
                except Exception:
                    return True   # found the control; if visibility is unreadable, treat as present
        except Exception:
            continue
    return False


# URL fragments that mean the browser is sitting on Uber's sign-in / auth flow.
# This is GROUND TRUTH: when a logged-out profile opens a login-gated page, Uber
# redirects here (observed: https://auth.uber.com/v2/?next_url=...login-redirect).
_AUTH_URL_MARKERS = ("auth.uber.com", "accounts.uber.com", "login-redirect",
                     "/login", "signin")


def is_on_login_flow(driver):
    """True while the browser is on Uber's sign-in / auth pages."""
    try:
        cur = (driver.current_url or "").lower()
    except Exception:
        return False
    return any(m in cur for m in _AUTH_URL_MARKERS)


def _has_account_marker(driver):
    """POSITIVE proof of a signed-in session (not merely the absence of a CTA).

    Strongest signal: a 'Sign out' / 'Log out' control exists only when signed in.
    Backed up by an account/profile/cart element in the header.
    """
    try:
        body = (driver.find_element(By.TAG_NAME, "body").text or "").lower()
    except Exception:
        body = ""
    if "sign out" in body or "log out" in body:
        return True
    try:
        if driver.find_elements(
            By.CSS_SELECTOR,
            "[data-testid*='account' i], [aria-label*='account' i], "
            "[aria-label*='profile' i], [data-testid*='cart' i]"):
            return True
    except Exception:
        pass
    return False


def is_logged_in(driver):
    """True ONLY with POSITIVE proof of a real signed-in session.

    Order of checks (strict - a false 'logged in' is what broke the run):
      1. URL is on the auth/sign-in flow  -> NOT logged in (ground truth)
      2. page is blank / failed           -> NOT logged in
      3. visible 'Log in' / 'Sign up' CTA -> NOT logged in
      4. an account marker is present     -> logged in
      5. none of the above (ambiguous)    -> NOT logged in  (so the tool prompts
                                             for a manual sign-in instead of
                                             starting and failing on auth)
    """
    if is_on_login_flow(driver):
        log.info("login check: on auth.uber.com sign-in flow -> NOT logged in")
        return False
    try:
        body = (driver.find_element(By.TAG_NAME, "body").text or "").strip()
    except Exception:
        return False
    if not body:
        return False                      # blank / failed page: cannot claim a session
    if _has_login_cta(driver):
        log.info("login check: 'Log in'/'Sign up' present -> NOT logged in")
        return False
    if _has_account_marker(driver):
        log.info("login check: account/sign-out marker present -> logged in")
        return True
    log.info("login check: no positive session proof -> treating as NOT logged in")
    return False


def ensure_login(driver, url=None):
    """Confirm a REAL signed-in session. Returns bool.

    Checks on `url` when given (the first store URL from the sheet, so the browser
    starts straight on the real page); otherwise on the normal Uber Eats homepage.
    Never navigates to /account or the accounts/sign-in page. is_logged_in() treats
    an auth.uber.com URL (a logged-out store page redirects there) and a visible
    'Log in'/'Sign up' as NOT logged in, and requires a positive account marker to
    confirm a session.
    """
    target = url if (url and str(url).strip().lower() not in ("", "nan")) \
        else "https://www.ubereats.com/"
    try:
        driver.get(target)
        time.sleep(SETTLE_SECS)
    except Exception:
        pass
    if is_logged_in(driver):
        log.info("Session is logged in.")
        return True
    log.warning("Session is NOT logged in - sign in by hand "
                "(the tool will wait), or run `python uberone.py --login` first.")
    return False


# =============================================================================
# UBER ONE ICON
# =============================================================================
def detect_uber_one(driver):
    """True if the Uber One badge is present near the header/address bar.

    The badge (screenshot 1) is a small circular Uber One mark shown next to the
    delivery-address bar when the signed-in member has Uber One. It is matched by
    its Uber One wording / aria-label / test-id / image alt - text-anchored so the
    rotating hashed classes do not matter.
    """
    try:
        if driver.find_elements(By.CSS_SELECTOR,
                "[data-testid*='uber-one' i], [data-testid*='uberone' i], "
                "[aria-label*='uber one' i], img[alt*='Uber One' i], "
                "svg[aria-label*='Uber One' i]"):
            return True
        if driver.find_elements(By.XPATH,
                "//*[contains(translate(normalize-space(.),"
                "'UBERONE','uberone'),'uber one')][string-length(normalize-space(.))<40]"):
            return True
    except Exception as e:
        log.info(f"uber-one detect note: {e}")
    return False


def _click_first(driver, selectors, wait=6):
    for how, sel in selectors:
        try:
            el = WebDriverWait(driver, wait).until(EC.element_to_be_clickable((how, sel)))
            if el.is_displayed():
                driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
                driver.execute_script("arguments[0].click();", el)
                log.info(f"clicked via {sel[:60]}")
                return True
        except Exception:
            continue
    return False


def _first_visible(driver, selectors):
    for how, sel in selectors:
        for e in driver.find_elements(how, sel):
            try:
                if e.is_displayed():
                    return e
            except Exception:
                continue
    return None


# =============================================================================
# SET DELIVERY LOCATION  (exact flow from the client's screenshots)
#
#   1. click the delivery ADDRESS BAR in the header        (screenshot 2)
#   2. the "Addresses" dialog opens; type into "Search for
#      an address"                                          (screenshot 3)
#   3. pick the FIRST suggestion                            (screenshot 4)
#   4. "Choose your building" dialog -> click "Other"       (screenshot 5)
#   5. "Address info" dialog -> fill the required
#      "Additional address information" -> click Save       (screenshot 6)
#   6. the page reloads at the new location
# Each step has several fallbacks; anything Uber may skip (e.g. the building
# dialog for an already-saved address) is optional and simply passed over.
# =============================================================================
_ADDR_BAR_SELECTORS = [
    (By.CSS_SELECTOR, "[data-testid='delivery-address-button']"),
    (By.CSS_SELECTOR, "[data-testid*='address' i]"),
    # header button showing the current address + "Now" and the "·" separator
    (By.XPATH, "//header//button[contains(.,'·') and contains(.,'Now')]"),
    (By.XPATH, "//button[contains(.,'·') and (contains(.,'Now') or contains(.,'Ave') or contains(.,'St'))]"),
    (By.XPATH, "//header//button[.//*[name()='svg']][1]"),
]
_ADDR_SEARCH_INPUT = [
    (By.CSS_SELECTOR, "input[placeholder*='Search for an address' i]"),
    (By.CSS_SELECTOR, "input[placeholder*='address' i]"),
    (By.XPATH, "//div[@role='dialog']//input[@type='text']"),
    (By.CSS_SELECTOR, "input[type='text']"),
]
_SUGGESTION_SELECTORS = [
    (By.CSS_SELECTOR, "div[role='dialog'] [role='option']"),
    (By.CSS_SELECTOR, "[role='option']"),
    (By.XPATH, "//div[@role='dialog']//ul//li"),
    (By.XPATH, "//div[@role='listbox']//*[@role='option']"),
]
_OTHER_SELECTORS = [
    (By.XPATH, "//div[@role='dialog']//button[normalize-space()='Other']"),
    (By.XPATH, "//button[.//*[normalize-space()='Other']]"),
    (By.XPATH, "//*[normalize-space(text())='Other']/ancestor-or-self::button[1]"),
    (By.XPATH, "//*[normalize-space(text())='Other']"),
]
_ADDR_INFO_REQUIRED = [
    (By.CSS_SELECTOR, "input[placeholder*='Street address' i]"),
    (By.CSS_SELECTOR, "textarea[placeholder*='Street address' i]"),
    (By.CSS_SELECTOR, "input[placeholder*='building name' i]"),
    (By.XPATH, "//*[contains(text(),'Additional address')]/following::input[1]"),
    (By.XPATH, "//*[contains(text(),'Additional address')]/following::textarea[1]"),
]
_SAVE_SELECTORS = [
    (By.XPATH, "//div[@role='dialog']//button[normalize-space()='Save']"),
    (By.XPATH, "//button[normalize-space()='Save']"),
    (By.XPATH, "//button[contains(.,'Save')]"),
]


def set_delivery_location(driver, address):
    """Run the 6-step location flow for `address`. Returns True if it completed.

    Whether the store actually DELIVERS there is decided afterwards by
    check_availability(); this function only sets the location.
    """
    try:
        # 1. open the address bar
        if not _click_first(driver, _ADDR_BAR_SELECTORS):
            log.warning("could not open the address bar")
            return False
        time.sleep(1.5)

        # 2. type the address into the Addresses search box
        inp = _first_visible(driver, _ADDR_SEARCH_INPUT)
        if inp is None:
            log.warning("address search box not found")
            return False
        try:
            inp.clear()
        except Exception:
            pass
        inp.click()
        inp.send_keys(address)
        time.sleep(3)   # let autocomplete populate

        # 3. pick the FIRST suggestion
        opt = _first_visible(driver, _SUGGESTION_SELECTORS)
        if opt is not None:
            driver.execute_script("arguments[0].click();", opt)
            log.info("picked first suggestion")
        else:
            inp.send_keys(Keys.ENTER)
            log.info("no suggestion list; pressed ENTER")
        time.sleep(2.5)

        # 4. "Choose your building" -> Other   (optional; skipped for saved addr)
        if _click_first(driver, _OTHER_SELECTORS, wait=4):
            log.info("selected building type 'Other'")
            time.sleep(1.2)

        # 5. "Address info": the additional-info field is marked required, so fill
        #    it (reusing the address) before Save, or Save may stay disabled.
        req = _first_visible(driver, _ADDR_INFO_REQUIRED)
        if req is not None:
            try:
                req.clear()
            except Exception:
                pass
            req.send_keys(address)
            log.info("filled required address-info field")
            time.sleep(0.5)

        if not _click_first(driver, _SAVE_SELECTORS, wait=6):
            log.warning("Save button not found/clicked")

        time.sleep(SETTLE_SECS)   # page reloads at the new location
        return True
    except Exception as e:
        log.warning(f"set_delivery_location failed for {address!r}: {e}")
        return False


def check_availability(driver):
    """After a location is set, decide Available / Not Available.

    Available  = an estimated delivery-time line is present ("25 - 40 min", etc.).
    Not Available = an explicit out-of-range / not-served message, OR no delivery
                    estimate anywhere on the page.
    """
    try:
        body = driver.find_element(By.TAG_NAME, "body").text
    except Exception:
        body = ""
    low = body.lower()

    for marker in _NOT_AVAILABLE_MARKERS:
        if marker in low:
            log.info(f"availability: Not Available (marker '{marker}')")
            return "Not Available"

    for rx in _DELIVERY_ESTIMATE_PATTERNS:
        if rx.search(body):
            log.info(f"availability: Available (matched /{rx.pattern}/)")
            return "Available"

    log.info("availability: Not Available (no delivery estimate found)")
    return "Not Available"


# =============================================================================
# PER-STORE
# =============================================================================
def process_store(driver, row):
    url = str(row.get(STORE_URL_COL, "")).strip()
    a2  = str(row.get(ADDR_2MI_COL, "")).strip()
    a5  = str(row.get(ADDR_5MI_COL, "")).strip()
    zipc = ""
    for k in row.keys():
        if str(k).strip().lower() in ("zipcode", "zip", "zip code", "postal code"):
            zipc = str(row.get(k, "")).strip()
            break
    state, tz = determine_timezone_and_state(zipc) if zipc else ("Unknown State", "Unknown Timezone")

    result = {
        "Store Name": (url.split("/store/")[1].split("/")[0].replace("-", " ").title()
                       if "/store/" in url else "Unknown Store"),
        "State": state, "Timezone": tz, "Website_link": url,
        "U1 Icon": "", "2mile": "", "5mile": "",
    }
    if not url or url.lower() == "nan":
        return result

    log.info(f"--- store: {result['Store Name']} ---")
    driver.get("about:blank")
    driver.get(url)
    time.sleep(SETTLE_SECS)

    # Uber One badge decides both the U1 Icon column AND whether the 2mi/5mi
    # checks run: per the client's flow, the address-bar / availability check is
    # only meaningful when the store shows Uber One. No badge -> the store isn't
    # an Uber One store, so the radius columns are marked accordingly, no clicks.
    has_u1 = detect_uber_one(driver)
    result["U1 Icon"] = "U1icon_present" if has_u1 else ""

    if not has_u1:
        result["2mile"] = result["5mile"] = "No Uber One"
        log.info("no Uber One badge -> skipping 2mi/5mi checks")
        return result

    if a2 and a2.lower() != "nan":
        log.info(f"2-mile check: {a2}")
        set_delivery_location(driver, a2)
        result["2mile"] = check_availability(driver)
    else:
        result["2mile"] = "No address"

    time.sleep(random.uniform(*BETWEEN_ADDR))

    # reload the store fresh before the 5-mile change so we start clean
    driver.get(url)
    time.sleep(SETTLE_SECS)
    if a5 and a5.lower() != "nan":
        log.info(f"5-mile check: {a5}")
        set_delivery_location(driver, a5)
        result["5mile"] = check_availability(driver)
    else:
        result["5mile"] = "No address"

    log.info(f"result: U1={result['U1 Icon'] or '-'} | 2mi={result['2mile']} | 5mi={result['5mile']}")
    return result


# =============================================================================
# OUTPUT
# =============================================================================
def write_output(records):
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    cols = ["Store Name", "State", "Timezone", "U1 Icon", "2mile", "5mile", "Website_link"]
    df = pd.DataFrame(records, columns=cols)

    folder = f"uberone {datetime.now():%d-%m-%y}"
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"uberone_{datetime.now():%d-%m-%Y_%I-%M-%S_%p}.xlsx")
    df.to_excel(path, index=False)

    wb = load_workbook(path); ws = wb.active
    thin = Border(*[Side(style="thin", color="D9D9D9")]*4)
    head = PatternFill("solid", fgColor="1F4E79")
    ok   = PatternFill("solid", fgColor="C6EFCE")   # green  = Available
    no   = PatternFill("solid", fgColor="F7B6B6")   # red    = Not Available
    widths = {"Store Name":30,"State":14,"Timezone":10,"U1 Icon":16,"2mile":14,"5mile":14,"Website_link":16}
    for i, name in enumerate(cols, 1):
        c = ws.cell(row=1, column=i); c.fill = head
        c.font = Font(name="Segoe UI", bold=True, color="FFFFFF")
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = widths.get(name, 14)
    ws.row_dimensions[1].height = 24
    ci_2, ci_5 = cols.index("2mile")+1, cols.index("5mile")+1
    for r in range(2, ws.max_row+1):
        for i in range(1, len(cols)+1):
            cell = ws.cell(row=r, column=i)
            cell.border = thin
            cell.alignment = Alignment(horizontal="center" if i in (ci_2,ci_5,4) else "left",
                                       vertical="center", wrap_text=True)
        for ci in (ci_2, ci_5):
            v = str(ws.cell(row=r, column=ci).value or "")
            if v == "Available":     ws.cell(row=r, column=ci).fill = ok
            elif v == "Not Available": ws.cell(row=r, column=ci).fill = no
    ws.freeze_panes = "A2"
    wb.save(path)
    return path


# =============================================================================
# MAIN
# =============================================================================
def main():
    _setup_standalone_logging()   # standalone run -> its own file+console handlers
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true",
                    help="open the browser to sign in to Uber Eats once, then exit")
    ap.add_argument("--browser", choices=["chrome", "edge"], default=None,
                    help="force the browser for this run (overrides settings.ini / env)")
    args = ap.parse_args()

    if getattr(sys, "frozen", False):
        os.chdir(os.path.dirname(sys.executable))
    else:
        os.chdir(os.path.dirname(os.path.abspath(__file__)))

    preferred = resolve_browser(args.browser)
    log.info(f"preferred browser: {preferred}")

    if args.login:
        d, used = build_driver(preferred=preferred, headless=False)
        d.get("https://www.ubereats.com/")
        print(f"\n[{used}] Sign in to Uber Eats in the window that opened, then press ENTER here.")
        try:
            input()
        except EOFError:
            time.sleep(120)
        print("logged in:", is_logged_in(d))
        d.quit()
        return

    if not os.path.exists(INPUT_FILE):
        log.error(f"{INPUT_FILE} not found"); sys.exit(1)
    df = pd.read_excel(INPUT_FILE)
    if STORE_URL_COL not in df.columns:
        log.error(f"input needs a '{STORE_URL_COL}' column"); sys.exit(1)

    driver, _used = build_driver(preferred=preferred, headless=False)
    try:
        if not ensure_login(driver):
            sys.exit(2)
        records = []
        for idx, row in df.iterrows():
            if not str(row.get(STORE_URL_COL, "")).strip():
                continue
            try:
                records.append(process_store(driver, row))
            except Exception as e:
                log.error(f"row {idx} failed: {e}")
            time.sleep(random.uniform(*BETWEEN_STORES))
    finally:
        try: driver.quit()
        except Exception: pass

    if records:
        out = write_output(records)
        log.info(f"saved: {out}")
    log.info("done.")


if __name__ == "__main__":
    main()