"""
================================================================================
  Montgomery County TX - Odyssey Probate Case Scraper
  Client: Chris Rojas
================================================================================

  Pipeline:
  1. Navigate to odyssey.mctx.org Civil & Probate Case Records
  2. Search by Date Filed range
  3. Paginate through all results, collect case links
  4. Open each case detail page
  5. Extract: case number, case type, filing date, parties (applicant/decedent),
     addresses, attorney info, date of death
  6. Store in SQLite
  7. SILK-themed Tkinter GUI

  Requirements:
    pip install playwright
    playwright install chromium

================================================================================
"""

import sys
import re
import queue
import sqlite3
import threading
import time
import tkinter as tk
try:
    import requests
except ImportError:
    print("pip install requests")
    requests = None  # type: ignore[assignment]
from tkinter import ttk, scrolledtext, messagebox, filedialog
from datetime import datetime, timedelta
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("pip install playwright && playwright install chromium")
    sys.exit(1)

# ============================================================================
# SILK Theme (inlined)
# ============================================================================
BG = "#1a1a2e"
BG2 = "#16213e"
BG3 = "#0f0f23"
FG = "#e0e0e0"
FG_DIM = "#808080"
ACCENT = "#0f3460"
BTN = "#533483"
BTN_HOVER = "#6a42a0"
BTN_DISABLED = "#333355"
ALERT = "#e94560"
SUCCESS = "#4ecca3"
WARN = "#ffcc00"
FONT = ("Consolas", 10)
FONT_BOLD = ("Consolas", 10, "bold")
FONT_TITLE = ("Consolas", 14, "bold")
FONT_SMALL = ("Consolas", 9)
FONT_LOG = ("Consolas", 9)


def apply_silk_theme(root):
    root.configure(bg=BG)
    style = ttk.Style()
    style.theme_use("clam")
    style.configure("TFrame", background=BG)
    style.configure("TLabel", background=BG, foreground=FG, font=FONT)
    style.configure("TLabelframe", background=BG, foreground=FG)
    style.configure("TLabelframe.Label", background=BG, foreground=FG, font=FONT_BOLD)
    style.configure("TButton", background=BTN, foreground=FG, font=FONT_BOLD,
                     borderwidth=0, padding=6)
    style.map("TButton", background=[("active", BTN_HOVER), ("disabled", BTN_DISABLED)])
    style.configure("Green.TButton", background=SUCCESS)
    style.map("Green.TButton", background=[("active", "#3dbb8a"), ("disabled", BTN_DISABLED)])
    style.configure("Red.TButton", background=ALERT)
    style.map("Red.TButton", background=[("active", "#d13350"), ("disabled", BTN_DISABLED)])
    style.configure("TCheckbutton", background=BG, foreground=FG, font=FONT)
    style.configure("Horizontal.TProgressbar", troughcolor=BG2, background=SUCCESS, thickness=22)
    style.configure("TNotebook", background=BG, borderwidth=0)
    style.configure("TNotebook.Tab", background=BG2, foreground=FG, padding=[12, 6], font=FONT_BOLD)
    style.map("TNotebook.Tab", background=[("selected", BTN)])
    style.configure("Treeview", background=BG2, foreground=FG, fieldbackground=BG2, font=FONT_SMALL)
    style.configure("Treeview.Heading", background=ACCENT, foreground=FG, font=FONT_BOLD)
    style.map("Treeview", background=[("selected", BTN)])
    style.configure("TEntry", fieldbackground=BG2, foreground=FG, font=FONT)
    style.configure("TCombobox", fieldbackground=BG2, foreground=FG, font=FONT)
    style.map("TCombobox", fieldbackground=[("readonly", BG2)])


# ============================================================================
# Paths
# ============================================================================
APP_DIR = Path(__file__).parent
DB_PATH = APP_DIR / "database" / "montgomery_odyssey_mctx_org_probate.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

BASE_URL = "https://odyssey.mctx.org"
SEARCH_URL = f"{BASE_URL}/County/Search.aspx?ID=200"


# ============================================================================
# Database Manager
# ============================================================================
class DatabaseManager:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS probate_cases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_number TEXT UNIQUE NOT NULL,
                case_id TEXT,
                case_type TEXT DEFAULT '',
                case_status TEXT DEFAULT '',
                filing_date TEXT DEFAULT '',
                applicant_first_name TEXT DEFAULT '',
                applicant_last_name TEXT DEFAULT '',
                applicant_address TEXT DEFAULT '',
                applicant_gender TEXT DEFAULT '',
                applicant_attorney TEXT DEFAULT '',
                applicant_attorney_phone TEXT DEFAULT '',
                decedent_first_name TEXT DEFAULT '',
                decedent_last_name TEXT DEFAULT '',
                decedent_address TEXT DEFAULT '',
                decedent_gender TEXT DEFAULT '',
                decedent_dod TEXT DEFAULT '',
                case_title TEXT DEFAULT '',
                detail_url TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)
        conn.commit()
        # Migration: add MCAD lookup columns if they don't exist yet
        migrations = [
            "ALTER TABLE probate_cases ADD COLUMN property_street TEXT DEFAULT ''",
            "ALTER TABLE probate_cases ADD COLUMN property_city   TEXT DEFAULT ''",
            "ALTER TABLE probate_cases ADD COLUMN property_state  TEXT DEFAULT ''",
            "ALTER TABLE probate_cases ADD COLUMN property_zip    TEXT DEFAULT ''",
            "ALTER TABLE probate_cases ADD COLUMN mailing_street  TEXT DEFAULT ''",
            "ALTER TABLE probate_cases ADD COLUMN mailing_city    TEXT DEFAULT ''",
            "ALTER TABLE probate_cases ADD COLUMN mailing_state   TEXT DEFAULT ''",
            "ALTER TABLE probate_cases ADD COLUMN mailing_zip     TEXT DEFAULT ''",
            "ALTER TABLE probate_cases ADD COLUMN mcad_lookup_attempted INTEGER DEFAULT 0",
        ]
        for sql in migrations:
            try:
                conn.execute(sql)
            except sqlite3.OperationalError:
                pass  # Column already exists
        conn.commit()
        conn.close()

    def insert_case(self, **kwargs):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("""
                INSERT OR IGNORE INTO probate_cases
                (case_number, case_id, case_type, case_status, filing_date,
                 applicant_first_name, applicant_last_name, applicant_address, applicant_gender,
                 applicant_attorney, applicant_attorney_phone,
                 decedent_first_name, decedent_last_name, decedent_address, decedent_gender, decedent_dod,
                 case_title, detail_url, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                kwargs.get("case_number", ""),
                kwargs.get("case_id", ""),
                kwargs.get("case_type", ""),
                kwargs.get("case_status", ""),
                kwargs.get("filing_date", ""),
                kwargs.get("applicant_first_name", ""),
                kwargs.get("applicant_last_name", ""),
                kwargs.get("applicant_address", ""),
                kwargs.get("applicant_gender", ""),
                kwargs.get("applicant_attorney", ""),
                kwargs.get("applicant_attorney_phone", ""),
                kwargs.get("decedent_first_name", ""),
                kwargs.get("decedent_last_name", ""),
                kwargs.get("decedent_address", ""),
                kwargs.get("decedent_gender", ""),
                kwargs.get("decedent_dod", ""),
                kwargs.get("case_title", ""),
                kwargs.get("detail_url", ""),
                datetime.now().isoformat(),
            ))
            conn.commit()
            return conn.total_changes > 0
        finally:
            conn.close()

    def get_all_cases(self):
        conn = sqlite3.connect(self.db_path)
        cur = conn.execute("SELECT * FROM probate_cases ORDER BY id DESC")
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description]
        conn.close()
        return cols, rows

    def get_count(self):
        conn = sqlite3.connect(self.db_path)
        count = conn.execute("SELECT COUNT(*) FROM probate_cases").fetchone()[0]
        conn.close()
        return count

    def clear_all(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM probate_cases")
        conn.commit()
        conn.close()

    def get_cases_needing_mcad(self):
        """Return cases where decedent has no address and MCAD hasn't been tried yet."""
        conn = sqlite3.connect(self.db_path)
        cur = conn.execute("""
            SELECT id, case_number, decedent_first_name, decedent_last_name
            FROM probate_cases
            WHERE (decedent_address IS NULL OR decedent_address = '')
              AND (property_street IS NULL OR property_street = '')
              AND mcad_lookup_attempted = 0
              AND (decedent_first_name != '' OR decedent_last_name != '')
            ORDER BY id ASC
        """)
        rows = cur.fetchall()
        conn.close()
        return rows

    def update_case_mcad(self, case_number,
                         prop_street, prop_city, prop_state, prop_zip,
                         mail_street, mail_city, mail_state, mail_zip):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("""
                UPDATE probate_cases
                SET property_street = ?,
                    property_city   = ?,
                    property_state  = ?,
                    property_zip    = ?,
                    mailing_street  = ?,
                    mailing_city    = ?,
                    mailing_state   = ?,
                    mailing_zip     = ?,
                    mcad_lookup_attempted = 1
                WHERE case_number = ?
            """, (prop_street, prop_city, prop_state, prop_zip,
                  mail_street, mail_city, mail_state, mail_zip,
                  case_number))
            conn.commit()
        finally:
            conn.close()

    def mark_mcad_attempted(self, case_number):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE probate_cases SET mcad_lookup_attempted = 1 WHERE case_number = ?",
                (case_number,)
            )
            conn.commit()
        finally:
            conn.close()


# ============================================================================
# Scraper Pipeline
# ============================================================================
class OdysseyProbatePipeline:
    def __init__(self, db: DatabaseManager, start_date: str, end_date: str,
                 dev_mode: bool = False, log_callback=None, progress_callback=None):
        self.db = db
        self.start_date = start_date  # MM/DD/YYYY
        self.end_date = end_date
        self.dev_mode = dev_mode
        self.log = log_callback or print
        self._stop_flag = False
        self.progress = progress_callback or (lambda *a: None)

    def stop(self):
        self._stop_flag = True

    def run(self):
        self.log("=" * 60, "INFO")
        self.log("  Montgomery County Odyssey Probate Scraper", "OK")
        self.log(f"  Date range: {self.start_date} to {self.end_date}", "INFO")
        self.log(f"  Dev mode: {'ON (25 cases max)' if self.dev_mode else 'OFF'}", "INFO")
        self.log("=" * 60, "INFO")

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=False)
            context = browser.new_context(
                viewport={"width": 1400, "height": 900},
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/125.0.0.0 Safari/537.36"
            )
            page = context.new_page()

            try:
                # Phase 1: Search & collect case links
                case_links = self._phase_search(page)
                if self._stop_flag or not case_links:
                    return

                # Phase 2: Visit each case detail
                self._phase_details(context, case_links)

            except Exception as e:
                self.log(f"Pipeline error: {e}", "ERROR")
            finally:
                browser.close()

        # Phase 3: MCAD lookup — pure REST, no browser needed
        if not self._stop_flag:
            self._phase_mcad_lookup()

        count = self.db.get_count()
        self.log("=" * 60, "INFO")
        self.log(f"  Pipeline complete! {count} cases in DB", "OK")
        self.log("=" * 60, "INFO")

    # ── Phase 1: Search ──────────────────────────────────────────────
    def _phase_search(self, page):
        self.log("=== PHASE 1: Searching for Probate cases ===", "INFO")

        self.log("Navigating to Odyssey...", "INFO")
        page.goto(BASE_URL + "/County/default.aspx", wait_until="networkidle", timeout=30000)
        time.sleep(1)

        # Click "Civil & Probate Case Records"
        self.log("Clicking 'Civil & Probate Case Records'...", "INFO")
        page.get_by_role("link", name="Civil & Probate Case Records").click()
        page.wait_for_load_state("networkidle", timeout=30000)
        time.sleep(1)

        # Click "Date Filed" tab
        self.log("Selecting 'Date Filed' search...", "INFO")
        page.get_by_text("Date Filed", exact=True).click()
        time.sleep(0.5)

        # Fill date range
        self.log(f"Setting date range: {self.start_date} to {self.end_date}", "INFO")
        on_or_after = page.get_by_label("On or After", exact=True)
        on_or_after.click()
        on_or_after.fill(self.start_date)
        on_or_after.press("Tab")

        on_or_before = page.get_by_label("On or Before", exact=True)
        on_or_before.click()
        on_or_before.fill(self.end_date)
        time.sleep(0.3)

        # Click Search
        self.log("Clicking Search...", "INFO")
        page.get_by_role("button", name="Search").click()
        page.wait_for_load_state("networkidle", timeout=60000)
        time.sleep(2)

        # Collect case links from all pages
        case_links = []
        page_num = 0

        while True:
            page_num += 1
            if self._stop_flag:
                break

            # Parse current results page
            new_links = self._parse_search_results(page)
            if not new_links:
                if page_num == 1:
                    self.log("No results found.", "WARN")
                break

            case_links.extend(new_links)
            self.log(f"  Page {page_num}: {len(new_links)} cases (total: {len(case_links)})", "OK")

            if self.dev_mode and len(case_links) >= 25:
                case_links = case_links[:25]
                self.log("  Dev mode limit reached (25 cases)", "WARN")
                break

            # Check for next page
            try:
                next_link = page.locator("a.PagerHyperlinkStyle:has-text('Next')")
                if next_link.count() > 0 and next_link.is_visible():
                    next_link.click()
                    page.wait_for_load_state("networkidle", timeout=30000)
                    time.sleep(1.5)
                else:
                    break
            except Exception:
                break

        self.log(f"Phase 1 complete: {len(case_links)} cases collected", "OK")
        return case_links

    def _parse_search_results(self, page):
        """Extract case links from the search results table."""
        links = []
        try:
            # Target rows that contain a CaseDetail link directly — the table has no class/id
            rows = page.locator("tr:has(a[href*='CaseDetail'])").all()

            for row in rows:
                try:
                    anchor = row.locator("a[href*='CaseDetail']")
                    if anchor.count() == 0:
                        continue
                    href = anchor.first.get_attribute("href") or ""
                    text = anchor.first.inner_text().strip()
                    case_id_match = re.search(r'CaseID=(\d+)', href)
                    if case_id_match:
                        # Columns: [0]=Case Number, [1]=Citation, [2]=Style/Defendant, [3]=Filed/Location, [4]=Type/Status, [5]=Charge(s)
                        cells = row.locator("td").all()
                        filing_date = ""
                        case_type = ""
                        case_status = ""
                        if len(cells) > 3:
                            filing_date_text = cells[3].inner_text().strip()
                            # Filed/Location cell has two divs: date and court location
                            filing_divs = cells[3].locator("div").all()
                            filing_date = filing_divs[0].inner_text().strip() if filing_divs else filing_date_text
                        if len(cells) > 4:
                            # Type/Status cell: <div>Type</div><div>Status</div>
                            divs = cells[4].locator("div").all()
                            if len(divs) >= 1:
                                case_type = divs[0].inner_text().strip()
                            if len(divs) >= 2:
                                case_status = divs[1].inner_text().strip()

                        links.append({
                            "case_number": text,
                            "case_id": case_id_match.group(1),
                            "url": BASE_URL + "/County/" + href if not href.startswith("http") else href,
                            "filing_date": filing_date,
                            "case_type": case_type,
                            "case_status": case_status,
                        })
                except Exception:
                    continue

        except Exception as e:
            self.log(f"  Parse error: {e}", "ERROR")

        return links

    # ── Phase 2: Case Details ────────────────────────────────────────
    def _phase_details(self, context, case_links):
        self.log(f"=== PHASE 2: Extracting details for {len(case_links)} cases ===", "INFO")
        total = len(case_links)
        new_count = 0

        for i, case in enumerate(case_links):
            if self._stop_flag:
                break

            case_num = case["case_number"]
            case_id = case["case_id"]
            url = case["url"]

            # Only process probate cases (case number contains "-P")
            if "-P" not in case_num.upper():
                self.log(f"  [{i+1}/{total}] {case_num} — skipping (not probate)", "WARN")
                self.progress(i + 1, total)
                continue

            self.log(f"  [{i+1}/{total}] {case_num}...", "INFO")
            self.progress(i + 1, total)

            page = None
            try:
                page = context.new_page()
                page.goto(url, wait_until="networkidle", timeout=30000)
                time.sleep(1)

                data = self._extract_case_detail(page, case)
                if data:
                    self.db.insert_case(**data)
                    new_count += 1
                    decedent_display = f"{data.get('decedent_first_name', '')} {data.get('decedent_last_name', '')}".strip()
                    applicant_display = f"{data.get('applicant_first_name', '')} {data.get('applicant_last_name', '')}".strip()
                    self.log(f"    {case_num}: {decedent_display or 'N/A'} | "
                             f"Applicant: {applicant_display or 'N/A'}", "OK")
                else:
                    self.log(f"    {case_num}: No party data found", "WARN")

            except Exception as e:
                self.log(f"    {case_num}: Error - {e}", "ERROR")
            finally:
                if page:
                    try:
                        page.close()
                    except Exception:
                        pass

            # Brief pause to avoid hammering the server
            time.sleep(0.5)

        self.log(f"Phase 2 complete: {new_count} cases extracted", "OK")

    def _extract_case_detail(self, page, case_info):
        """Extract all party info from a case detail page."""
        data = {
            "case_number": case_info.get("case_number", ""),
            "case_id": case_info.get("case_id", ""),
            "filing_date": case_info.get("filing_date", ""),
            "case_type": case_info.get("case_type", ""),
            "case_status": case_info.get("case_status", ""),
            "detail_url": case_info.get("url", ""),
            "case_title": "",
            "applicant_first_name": "",
            "applicant_last_name": "",
            "applicant_address": "",
            "applicant_gender": "",
            "applicant_attorney": "",
            "applicant_attorney_phone": "",
            "decedent_first_name": "",
            "decedent_last_name": "",
            "decedent_address": "",
            "decedent_gender": "",
            "decedent_dod": "",
        }

        try:
            # Get case header info
            header = page.locator(".ssCaseDetailCaseNbr, .caseHeader, #CaseDetailHeader")
            if header.count() > 0:
                header_text = header.first.inner_text().strip()
                data["case_title"] = header_text

            # Extract case metadata from table rows with labels
            # Looking for: <th class="ssTableHeaderLabel">Date Filed:</th><td>...</td>
            label_cells = page.locator("th.ssTableHeaderLabel").all()
            for label_cell in label_cells:
                label_text = label_cell.inner_text().strip()
                # Get the next td sibling
                try:
                    next_td = label_cell.locator("xpath=following-sibling::td[1]")
                    if next_td.count() > 0:
                        value_text = next_td.inner_text().strip()
                        # Extract bold text if present
                        bold_el = next_td.locator("b")
                        if bold_el.count() > 0:
                            value_text = bold_el.first.inner_text().strip()

                        if "Date Filed" in label_text and not data["filing_date"]:
                            data["filing_date"] = value_text
                        elif "Case Type" in label_text and not data["case_type"]:
                            data["case_type"] = value_text
                except Exception:
                    pass

        except Exception:
            pass

        # Extract party information from the Party Information table
        try:
            self._extract_parties(page, data)
        except Exception as e:
            self.log(f"    Party extraction error: {e}", "WARN")

        return data

    def _extract_parties(self, page, data):
        """Parse the Party Information section with role-based rows."""
        # The Party Information table uses th.ssTableHeader for roles and names
        # Pattern: PIr01=role (Applicant), PIr11=name, PIr02=role (Decedent), PIr12=name

        # Try to get all party role headers
        role_headers = page.locator("th.ssTableHeader[id^='PIr0']").all()

        for role_header in role_headers:
            try:
                role_id = role_header.get_attribute("id") or ""
                role_text = role_header.inner_text().strip()

                # Get the corresponding name header (PIr0X -> PIr1X)
                name_id = role_id.replace("PIr0", "PIr1")
                name_el = page.locator(f"th#{name_id}")
                name_text = name_el.inner_text().strip() if name_el.count() > 0 else ""

                # Get the parent row to find address and attorney cells
                # The structure is: <tr><th role><th name><td></td><td gender/dod><td attorney></tr>
                # Then next <tr><td address></tr>
                parent_row = role_header.locator("xpath=..")
                cells = parent_row.locator("td").all()

                gender_dod = ""
                attorney_info = ""
                if cells:
                    # Gender/DOD is typically in the cell with headers matching role+name
                    for cell in cells:
                        cell_text = cell.inner_text().strip()
                        if cell_text and ("Male" in cell_text or "Female" in cell_text
                                          or "DOD:" in cell_text or "DOB:" in cell_text):
                            gender_dod = cell_text
                        elif cell_text and cell_text not in ("", " "):
                            # Could be attorney info (has phone numbers, "Retained")
                            if re.search(r'\d{3}.*\d{4}|Retained|Attorney', cell_text):
                                attorney_info = cell_text

                # Get address from the next row (sibling)
                address = ""
                try:
                    # The address is in a td in the next tr after the role row
                    next_row = parent_row.locator("xpath=following-sibling::tr[1]")
                    if next_row.count() > 0:
                        addr_cells = next_row.locator("td").all()
                        for ac in addr_cells:
                            # Replace \xa0 (non-breaking space) before stripping
                            ac_text = ac.inner_text().replace('\xa0', ' ').strip()
                            if ac_text and "Confidential" not in ac_text:
                                # Clean up the address
                                address = re.sub(r'\s+', ' ', ac_text.replace('\n', ', ')).strip()
                                address = address.strip(', ')
                                break
                            elif "Confidential" in ac_text:
                                address = "** Confidential Address **"
                                break
                except Exception:
                    pass

                # Parse gender and DOD
                gender = ""
                dod = ""
                if gender_dod:
                    if "Male" in gender_dod:
                        gender = "Male"
                    elif "Female" in gender_dod:
                        gender = "Female"
                    dod_match = re.search(r'DOD:\s*(\d{2}/\d{2}/\d{4})', gender_dod)
                    if dod_match:
                        dod = dod_match.group(1)

                # Parse attorney name and phone
                atty_name = ""
                atty_phone = ""
                if attorney_info:
                    # Attorney format: "Ted A Cox\n  Retained\n713-956-9400(W)"
                    lines = [l.strip() for l in attorney_info.split('\n') if l.strip()]
                    if lines:
                        atty_name = lines[0]
                    phone_match = re.search(r'(\d{3}[-.]?\d{3}[-.]?\d{4})', attorney_info)
                    if phone_match:
                        atty_phone = phone_match.group(1)

                # Assign to the right fields based on role
                role_lower = role_text.lower()
                if "applicant" in role_lower or "petitioner" in role_lower:
                    first_name, last_name = self._parse_name(name_text)
                    data["applicant_first_name"] = first_name
                    data["applicant_last_name"] = last_name
                    data["applicant_address"] = address
                    data["applicant_gender"] = gender
                    data["applicant_attorney"] = atty_name
                    data["applicant_attorney_phone"] = atty_phone
                elif "decedent" in role_lower or "deceased" in role_lower:
                    first_name, last_name = self._parse_name(name_text)
                    data["decedent_first_name"] = first_name
                    data["decedent_last_name"] = last_name
                    data["decedent_address"] = address
                    data["decedent_gender"] = gender
                    data["decedent_dod"] = dod

            except Exception:
                continue

        # Fallback: if we didn't find parties via ID selectors, try parsing the whole table
        if not data["applicant_first_name"] and not data["decedent_first_name"]:
            self._extract_parties_fallback(page, data)

    def _parse_name(self, full_name: str) -> tuple:
        """Split full name into (first, last). Handles 'LAST, FIRST' court format."""
        if not full_name:
            return "", ""
        name = full_name.strip()
        # Strip "Also Known As ..." suffix (any casing)
        name = re.sub(r'\s+[Aa]lso\s+[Kk]nown\s+[Aa]s\b.*', '', name).strip()
        # Court format: "LAST, FIRST MIDDLE" — comma means name is reversed
        if ',' in name:
            parts = name.split(',', 1)
            last = parts[0].strip()
            first = parts[1].strip() if len(parts) > 1 else ""
            return first, last
        # Standard "FIRST LAST" format
        parts = name.split()
        if not parts:
            return "", ""
        if len(parts) == 1:
            return parts[0], ""
        return parts[0], " ".join(parts[1:])

    def _extract_parties_fallback(self, page, data):
        """Fallback parser: scan all th.ssTableHeader elements for role/name pairs,
        then also attempt to extract addresses from the address rows."""
        try:
            all_headers = page.locator("th.ssTableHeader").all()
            current_role = ""
            for hdr in all_headers:
                text = hdr.inner_text().strip()
                if text in ("Applicant", "Petitioner", "Decedent", "Deceased"):
                    current_role = text.lower()
                elif current_role and text and text != "Attorneys":
                    # This is likely a name — also try to get the address
                    parent_row = hdr.locator("xpath=..")
                    address = ""
                    try:
                        next_row = parent_row.locator("xpath=following-sibling::tr[1]")
                        if next_row.count() > 0:
                            addr_cells = next_row.locator("td").all()
                            for ac in addr_cells:
                                ac_text = ac.inner_text().replace('\xa0', ' ').strip()
                                if ac_text and "Confidential" not in ac_text:
                                    address = re.sub(r'\s+', ' ', ac_text.replace('\n', ', ')).strip()
                                    address = address.strip(', ')
                                    break
                    except Exception:
                        pass

                    if "applicant" in current_role or "petitioner" in current_role:
                        if not data["applicant_first_name"]:
                            first_name, last_name = self._parse_name(text)
                            data["applicant_first_name"] = first_name
                            data["applicant_last_name"] = last_name
                        if not data["applicant_address"] and address:
                            data["applicant_address"] = address
                    elif "decedent" in current_role or "deceased" in current_role:
                        if not data["decedent_first_name"]:
                            first_name, last_name = self._parse_name(text)
                            data["decedent_first_name"] = first_name
                            data["decedent_last_name"] = last_name
                        if not data["decedent_address"] and address:
                            data["decedent_address"] = address
                    current_role = ""
        except Exception:
            pass

        # Also try to find addresses and DOD from the full page text
        try:
            body_text = page.locator("#divPartyInformation, #PartyInformation").inner_text()
            dod_match = re.search(r'DOD:\s*(\d{2}/\d{2}/\d{4})', body_text)
            if dod_match and not data["decedent_dod"]:
                data["decedent_dod"] = dod_match.group(1)
        except Exception:
            pass

    # ── Phase 3: MCAD Lookup ─────────────────────────────────────────
    def _phase_mcad_lookup(self):
        self.log("=== PHASE 3: MCAD Lookup for Decedents Without Address ===", "INFO")

        pending = self.db.get_cases_needing_mcad()
        if not pending:
            self.log("  No cases need MCAD lookup.", "OK")
            return

        self.log(f"  {len(pending)} case(s) need MCAD lookup", "INFO")

        if not requests:
            self.log("  requests library not installed — skipping MCAD lookup.", "ERROR")
            return

        try:
            token = self._mcad_get_token()
        except Exception as e:
            self.log(f"  MCAD auth failed: {e}", "ERROR")
            return

        token_obtained_at = time.time()
        found = 0
        not_found = 0

        for i, (_, case_number, first_name, last_name) in enumerate(pending):
            if self._stop_flag:
                break

            # Refresh token if within 60 s of expiry (JWT lasts ~5 min)
            if time.time() - token_obtained_at > 240:
                try:
                    token = self._mcad_get_token()
                    token_obtained_at = time.time()
                    self.log(f"  Token refreshed at case {i + 1}", "INFO")
                except Exception as e:
                    self.log(f"  Token refresh failed: {e}", "WARN")

            full_name = f"{first_name} {last_name}".strip()
            if not full_name:
                self.db.mark_mcad_attempted(case_number)
                continue

            self.log(f"  [{i + 1}/{len(pending)}] {full_name} ({case_number})", "INFO")
            self.progress(i + 1, len(pending))

            try:
                result = self._mcad_lookup(token, full_name)
                if result:
                    self.db.update_case_mcad(
                        case_number,
                        result["prop_street"],
                        result["prop_city"],
                        result["prop_state"],
                        result["prop_zip"],
                        result["mailing_street"],
                        result["mailing_city"],
                        result["mailing_state"],
                        result["mailing_zip"],
                    )
                    self.log(f"    Found: {result['property_address']} (owner: {result['owner']})", "OK")
                    found += 1
                else:
                    self.db.mark_mcad_attempted(case_number)
                    self.log(f"    Not found in MCAD", "WARN")
                    not_found += 1
            except Exception as e:
                self.log(f"    Error for {full_name}: {e}", "ERROR")
                self.db.mark_mcad_attempted(case_number)
                not_found += 1

        self.log(f"Phase 3 complete: {found} found, {not_found} not found in MCAD", "OK")

    # ── MCAD API helpers ─────────────────────────────────────────────
    _MCAD_API_BASE = "https://prod-container.trueprodigyapi.com"

    @staticmethod
    def _mcad_get_token() -> str:
        resp = requests.post(
            f"{OdysseyProbatePipeline._MCAD_API_BASE}/trueprodigy/cadpublic/auth/token",
            json={"office": "Montgomery"},
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()["user"]["token"]

    @staticmethod
    def _mcad_name_to_patterns(full_name: str) -> list:
        """'Michael James Bowen' → ['BOWEN, MICHAEL JAMES', 'BOWEN, MICHAEL J', 'BOWEN, MICHAEL']"""
        parts = full_name.strip().split()
        if len(parts) < 2:
            return [full_name.upper()]
        last = parts[-1].upper()
        first = parts[0].upper()
        middles = parts[1:-1]
        patterns = []
        if middles:
            patterns.append(f"{last}, {first} {' '.join(p.upper() for p in middles)}")
            patterns.append(f"{last}, {first} {' '.join(p[0].upper() for p in middles)}")
        patterns.append(f"{last}, {first}")
        return patterns

    @staticmethod
    def _mcad_normalize_name(name: str) -> str:
        s = name.upper().strip()
        s = re.sub(r"\s*&\s*.*", "", s)
        s = re.sub(r"\s+ET\s+(AL|UX|VIR)\b.*", "", s)
        s = re.sub(r"\s+ESTATE\s+OF\b.*", "", s, flags=re.IGNORECASE)
        return s.replace(",", "").strip()

    @staticmethod
    def _mcad_score_name(target_tokens: set, result_name: str) -> tuple:
        result_tokens = set(OdysseyProbatePipeline._mcad_normalize_name(result_name).split())
        exact = len(target_tokens & result_tokens)
        extra = len(result_tokens - target_tokens)
        return (exact, -extra)

    @staticmethod
    def _mcad_search(token: str, pattern: str, page_size: int = 100) -> list:
        results = []
        page = 1
        while True:
            resp = requests.post(
                f"{OdysseyProbatePipeline._MCAD_API_BASE}/public/property/search",
                params={"page": page, "pageSize": page_size},
                json={
                    "pYear": {"operator": "all", "value": "all"},
                    "name": {"operator": "begins", "value": pattern},
                },
                headers={"authorization": token, "content-type": "application/json"},
                timeout=15,
            )
            resp.raise_for_status()
            if not resp.text.strip():
                break
            data = resp.json()
            batch = data.get("results", [])
            results.extend(batch)
            total = data.get("totalProperty", {}).get("propertyCount", 0)
            if not batch or len(results) >= total:
                break
            page += 1
        return results

    @staticmethod
    def _mcad_lookup(token: str, full_name: str) -> dict:
        patterns = OdysseyProbatePipeline._mcad_name_to_patterns(full_name)
        target_tokens = set(OdysseyProbatePipeline._mcad_normalize_name(full_name).split())

        all_records_by_pid = {}
        for pattern in patterns:
            results = OdysseyProbatePipeline._mcad_search(token, pattern)
            for r in results:
                pid = r.get("pid")
                if pid is None:
                    continue
                year = int(r.get("pYear") or 0)
                if pid not in all_records_by_pid or year > int(all_records_by_pid[pid].get("pYear") or 0):
                    all_records_by_pid[pid] = r
            if all_records_by_pid:
                break  # Stop at the most specific pattern that returns results

        if not all_records_by_pid:
            return None

        def rank(record):
            s = OdysseyProbatePipeline._mcad_score_name(target_tokens, record.get("name", ""))
            is_res = record.get("propType", "").upper() == "R"
            has_address = bool(record.get("fullSitus") or record.get("streetPrimary"))
            year = int(record.get("pYear") or 0)
            return (is_res, has_address, s[0], s[1], year)

        best = max(all_records_by_pid.values(), key=rank)

        return {
            "pid":              best.get("pid"),
            "year":             best.get("pYear"),
            "owner":            best.get("name", ""),
            "property_address": best.get("fullSitus", ""),
            "prop_street":      best.get("streetPrimary", ""),
            "prop_city":        best.get("city", ""),
            "prop_state":       best.get("state", ""),
            "prop_zip":         best.get("zip", ""),
            "mailing_street":   best.get("addrDeliveryLine", ""),
            "mailing_city":     best.get("addrCity", ""),
            "mailing_state":    best.get("addrState", ""),
            "mailing_zip":      best.get("addrZip", ""),
        }


# ============================================================================
# GUI Application
# ============================================================================
class OdysseyProbateApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Montgomery County Odyssey Probate Scraper - Chris Rojas")
        self.root.geometry("1100x750")
        self.root.minsize(900, 600)
        apply_silk_theme(root)

        self.db = DatabaseManager(DB_PATH)
        self.log_queue = queue.Queue()
        self.pipeline = None
        self.running = False

        self._build_ui()
        self._refresh_table()
        self._poll_log_queue()

    def _build_ui(self):
        # Header
        header = tk.Frame(self.root, bg=BG3, pady=10)
        header.pack(fill="x")
        tk.Label(header, text="Montgomery County Odyssey Probate Scraper",
                 font=FONT_TITLE, bg=BG3, fg=FG).pack()
        tk.Label(header, text="odyssey.mctx.org | Civil & Probate Case Records",
                 font=FONT_SMALL, bg=BG3, fg=FG_DIM).pack()

        # Control bar
        ctrl = ttk.Frame(self.root)
        ctrl.pack(fill="x", padx=10, pady=5)

        ttk.Label(ctrl, text="Start Date:").pack(side="left", padx=(0, 3))
        self.start_var = tk.StringVar(value=(datetime.now() - timedelta(days=30)).strftime("%m/%d/%Y"))
        self.start_entry = ttk.Entry(ctrl, textvariable=self.start_var, width=12)
        self.start_entry.pack(side="left", padx=(0, 10))

        ttk.Label(ctrl, text="End Date:").pack(side="left", padx=(0, 3))
        self.end_var = tk.StringVar(value=datetime.now().strftime("%m/%d/%Y"))
        self.end_entry = ttk.Entry(ctrl, textvariable=self.end_var, width=12)
        self.end_entry.pack(side="left", padx=(0, 10))

        self.dev_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(ctrl, text="Dev Mode (25 max)", variable=self.dev_var).pack(side="left", padx=(0, 10))

        # Buttons
        btn_frame = ttk.Frame(self.root)
        btn_frame.pack(fill="x", padx=10, pady=5)

        self.run_btn = ttk.Button(btn_frame, text="Run Scraper", style="Green.TButton",
                                  command=self._start_scrape)
        self.run_btn.pack(side="left", padx=(0, 5))

        self.stop_btn = ttk.Button(btn_frame, text="Stop", style="Red.TButton",
                                   command=self._stop_scrape, state="disabled")
        self.stop_btn.pack(side="left", padx=(0, 5))

        self.export_btn = ttk.Button(btn_frame, text="Export CSV", command=self._export_csv)
        self.export_btn.pack(side="left", padx=(0, 5))

        self.clear_btn = ttk.Button(btn_frame, text="Clear DB", command=self._clear_db)
        self.clear_btn.pack(side="left", padx=(0, 5))

        self.status_var = tk.StringVar(value=f"DB: {self.db.get_count()} cases")
        ttk.Label(btn_frame, textvariable=self.status_var, font=FONT_SMALL).pack(side="right")

        # Progress bar
        self.progress = ttk.Progressbar(self.root, style="Horizontal.TProgressbar", mode="determinate")
        self.progress.pack(fill="x", padx=10, pady=(0, 5))

        # Notebook
        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        # Cases tab
        cases_frame = ttk.Frame(nb)
        nb.add(cases_frame, text="Cases")

        cols = ("tags", "date_pulled", "case_number", "filing_date", "case_type",
                "applicant_first_name", "applicant_last_name",
                "decedent_first_name", "decedent_last_name", "decedent_dod", "applicant_attorney")
        self.tree = ttk.Treeview(cases_frame, columns=cols, show="headings", height=15)
        for c in cols:
            label = c.replace("_", " ").title()
            width = 140 if "address" in c else 110 if any(x in c for x in ["decedent", "applicant"]) else 90
            self.tree.heading(c, text=label)
            self.tree.column(c, width=width, minwidth=70)

        vsb = ttk.Scrollbar(cases_frame, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(cases_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        cases_frame.rowconfigure(0, weight=1)
        cases_frame.columnconfigure(0, weight=1)

        # Log tab
        log_frame = ttk.Frame(nb)
        nb.add(log_frame, text="Log")

        self.log_text = scrolledtext.ScrolledText(log_frame, bg=BG3, fg=FG, font=FONT_LOG,
                                                  insertbackground=FG, state="disabled", wrap="word")
        self.log_text.pack(fill="both", expand=True)
        self.log_text.tag_configure("INFO", foreground=FG)
        self.log_text.tag_configure("OK", foreground=SUCCESS)
        self.log_text.tag_configure("WARN", foreground=WARN)
        self.log_text.tag_configure("ERROR", foreground=ALERT)

    # ── Scrape controls ──────────────────────────────────────────────
    def _start_scrape(self):
        if self.running:
            return
        self.running = True
        self.run_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.progress["value"] = 0

        def run_thread():
            try:
                self.pipeline = OdysseyProbatePipeline(
                    db=self.db,
                    start_date=self.start_var.get(),
                    end_date=self.end_var.get(),
                    dev_mode=self.dev_var.get(),
                    log_callback=self._log_msg,
                    progress_callback=self._update_progress,
                )
                self.pipeline.run()
            except Exception as e:
                self._log_msg(f"Fatal error: {e}", "ERROR")
            finally:
                self.running = False
                self.root.after(0, self._scrape_done)

        threading.Thread(target=run_thread, daemon=True).start()

    def _stop_scrape(self):
        if self.pipeline:
            self.pipeline.stop()
            self._log_msg("Stop requested...", "WARN")

    def _scrape_done(self):
        self.run_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self._refresh_table()

    def _update_progress(self, current, total):
        self.root.after(0, lambda: self.progress.configure(value=(current / total) * 100))

    # ── Table refresh ────────────────────────────────────────────────
    def _refresh_table(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        cols, rows = self.db.get_all_cases()
        # Map column names to indices
        col_idx = {name: i for i, name in enumerate(cols)}

        for row in rows:
            # Extract created_at to compute date_pulled
            created_at = row[col_idx.get("created_at", 0)] if "created_at" in col_idx else ""
            date_pulled = ""
            if created_at:
                try:
                    dt = datetime.fromisoformat(created_at)
                    date_pulled = dt.strftime("%m/%Y")
                except Exception:
                    date_pulled = ""

            # Build display values with tags and date_pulled first
            display_cols = ("tags", "date_pulled", "case_number", "filing_date", "case_type",
                           "applicant_first_name", "applicant_last_name",
                           "decedent_first_name", "decedent_last_name", "decedent_dod", "applicant_attorney")
            values = []
            for c in display_cols:
                if c == "tags":
                    values.append("Montgomery Probate")
                elif c == "date_pulled":
                    values.append(date_pulled)
                else:
                    values.append(row[col_idx.get(c, 0)] if c in col_idx else "")

            self.tree.insert("", "end", values=tuple(values))
        self.status_var.set(f"DB: {self.db.get_count()} cases")

    @staticmethod
    def _split_address(address):
        """Split 'STREET, CITY, ST ZIP' into (street, city, state, zip)."""
        if not address or not isinstance(address, str):
            return "", "", "", ""
        addr = address.replace('\xa0', ' ').strip()
        # Strip trailing metadata: SID, Other Agency Numbers, etc.
        addr = re.sub(r',?\s*SID:\s*\S+.*$', '', addr).strip().strip(',').strip()
        addr = re.sub(r',?\s*Other Agency Numbers.*$', '', addr, flags=re.I).strip().strip(',').strip()
        # Match "STREET, CITY, ST 77XXX" (allow trailing junk after zip)
        m = re.search(r'^(.*),\s*([^,]+),\s*([A-Z]{2})\s+(\d{5}(?:-\d{4})?)', addr)
        if m:
            return m.group(1).strip().strip(','), m.group(2).strip(), m.group(3).strip(), m.group(4).strip()
        # Match without zip
        m = re.search(r'^(.*),\s*([^,]+),\s*([A-Z]{2})\s*$', addr)
        if m:
            return m.group(1).strip().strip(','), m.group(2).strip(), m.group(3).strip(), ""
        # Fallback: whole thing as street
        return addr, "", "", ""

    @staticmethod
    def _proper_case(val, field_name):
        """Normalize text to Title Case for CSV export."""
        if not val or not isinstance(val, str):
            return val
        val = val.strip()
        if not val:
            return val
        if field_name in ("case_number", "filing_date", "decedent_dod", "date_pulled"):
            return val
        result = val.title()
        result = re.sub(r"\bMc(\w)", lambda m: "Mc" + m.group(1).upper(), result)
        result = re.sub(r"'S\b", "'s", result)
        result = re.sub(r"(\d)(St|Nd|Rd|Th)\b", lambda m: m.group(1) + m.group(2).lower(), result)
        result = re.sub(r"\bLlc\b", "LLC", result)
        result = re.sub(r"\bLlp\b", "LLP", result)
        result = re.sub(r"\bInc\b", "Inc.", result)
        result = re.sub(r"\bTx\b", "TX", result)
        result = re.sub(r"\bCa\b", "CA", result)
        result = re.sub(r"\bFl\b", "FL", result)
        result = re.sub(r"\bNy\b", "NY", result)
        result = re.sub(r"\bHoa\b", "HOA", result)
        result = re.sub(r"\bP\.?o\.?\b", "P.O.", result, flags=re.IGNORECASE)
        return result

    def _export_csv(self):
        import csv

        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("""
            SELECT
                decedent_first_name, decedent_last_name,
                decedent_address,
                property_street, property_city, property_state, property_zip,
                mailing_street, mailing_city, mailing_state, mailing_zip,
                applicant_first_name, applicant_last_name,
                applicant_address,
                decedent_dod, filing_date, case_number
            FROM probate_cases
            ORDER BY id DESC
        """)
        rows = c.fetchall()
        conn.close()

        if not rows:
            messagebox.showinfo("Empty", "No cases to export.")
            return

        date_str = datetime.now().strftime("%m_%d_%y")
        date_pulled = datetime.now().strftime("%m/%Y")

        exports_dir = APP_DIR / "database" / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)

        csv_path = filedialog.asksaveasfilename(
            title="Save CSV Export",
            initialdir=str(exports_dir),
            initialfile=f"montgomery_probate_odyssey_mctx_org_{date_str}.csv",
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
        )
        if not csv_path:
            return

        headers = [
            "Case Number",
            "First Name", "Last Name",
            "Property Street", "Property City", "Property State", "Property Zip",
            "Mailing Street", "Mailing City", "Mailing State", "Mailing Zip", "Phone",
            "Relation 1 First Name", "Relation 1 Last Name",
            "Relation 1 Mailing Street", "Relation 1 Mailing City",
            "Relation 1 Mailing State", "Relation 1 Mailing Zip", "Relation 1 Phone",
            "Notes", "Date Filed", "Date Pulled",
            "List", "County", "Tag(s)",
        ]

        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            for row in rows:
                (dec_first, dec_last,
                 dec_address,
                 prop_street, prop_city, prop_state, prop_zip,
                 mail_street, mail_city, mail_state, mail_zip,
                 app_first, app_last,
                 app_address,
                 dod, filing_date, case_number) = row

                # Use MCAD-filled columns when available; fall back to splitting decedent_address
                if prop_street:
                    p_street, p_city, p_state, p_zip = prop_street, prop_city, prop_state, prop_zip
                else:
                    p_street, p_city, p_state, p_zip = self._split_address(dec_address)

                # Mailing fallback: use property address if mailing is empty
                if not mail_street and p_street:
                    mail_street = p_street
                    mail_city = mail_city or p_city
                    mail_state = mail_state or p_state
                    mail_zip = mail_zip or p_zip

                app_street, app_city, app_state, app_zip = self._split_address(app_address)
                notes = f"Date of Death: {dod}" if dod else ""

                writer.writerow([
                    case_number,
                    self._proper_case(dec_first, "first_name"),
                    self._proper_case(dec_last, "last_name"),
                    self._proper_case(p_street, "property_street"),
                    self._proper_case(p_city, "property_city"),
                    p_state,
                    p_zip,
                    self._proper_case(mail_street, "mailing_street"),
                    self._proper_case(mail_city, "mailing_city"),
                    mail_state,
                    mail_zip,
                    "",                 # Phone
                    self._proper_case(app_first, "first_name"),
                    self._proper_case(app_last, "last_name"),
                    self._proper_case(app_street, "mailing_street"),
                    self._proper_case(app_city, "mailing_city"),
                    app_state,
                    app_zip,
                    "",                 # Relation 1 Phone
                    notes,
                    filing_date,
                    date_pulled,
                    "Probate",
                    "Montgomery",
                    "Montgomery Probate",
                ])

        self._log_msg(f"Exported {len(rows)} cases to {csv_path}", "OK")
        messagebox.showinfo("Exported", f"Saved {len(rows)} cases to:\n{csv_path}")

    # ── Clear DB ─────────────────────────────────────────────────────
    def _clear_db(self):
        if messagebox.askyesno("Confirm", "Clear all cases from the database?"):
            self.db.clear_all()
            self._refresh_table()
            self._log_msg("Database cleared.", "WARN")

    # ── Logging ──────────────────────────────────────────────────────
    def _log_msg(self, text, tag="INFO"):
        self.log_queue.put((text, tag))

    def _poll_log_queue(self):
        while not self.log_queue.empty():
            text, tag = self.log_queue.get_nowait()
            self.log_text.configure(state="normal")
            ts = datetime.now().strftime("%H:%M:%S")
            self.log_text.insert("end", f"[{ts}] ", "INFO")
            self.log_text.insert("end", f"{text}\n", tag)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        self.root.after(100, self._poll_log_queue)


# ============================================================================
# Main
# ============================================================================
if __name__ == "__main__":
    root = tk.Tk()
    OdysseyProbateApp(root)
    root.mainloop()
