# Adaptive News Article and Comment Collector

A local computer application designed to collect publicly accessible news articles and public user comments from supported news aggregation platforms (**Yahoo News** and **MSN**).

---

## Overview & Purpose

This research prototype supports an engineering design project focusing on **AI in Education** (while remaining fully topic-independent). It provides a reliable, transparent, adapter-driven collection pipeline that extracts public article text, metadata, and user comments without resorting to paywall bypasses, CAPTCHA solving, or stealth mechanisms.

### Key Capabilities

- **Desktop Graphical Interface**: Interactive Tkinter / TTK interface featuring resizable panels, execution progress logs, research inspection tables, and a 5-tab preview interface.
- **Direct URL Collection**: Enter individual or batch article URLs from Yahoo News and MSN.
- **Candidate Article Discovery**: Automated article discovery powered by Bing News RSS with independent per-source quotas (Yahoo and MSN, default 50 each), keyword filtering (`ALL` default and `ANY` modes), legacy combined max mode, and live diagnostics reporting.
- **Supabase Duplicate Verification**: Optional, read-only pre-collection verification against existing Supabase database records to exclude duplicate URLs and display candidate verification status (`New` vs. `Unverified`).
- **Clean Article Body Extraction**: Standardized extraction of article titles, authors, publication dates, canonical URLs, and cleaned body text free of ads and boilerplate.
- **Public Comment Extraction**: Extraction of top-level comments and nested reply chains from supported Yahoo News and MSN articles.
- **Granular Comment Status Classification**: Distinguishes between articles with no comments (`NONE_PRESENT`), disabled comments (`DISABLED`), accessible comments (`AVAILABLE`), and inaccessible comments (`LOGIN_REQUIRED`, `NOT_LOADED`, `BLOCKED`, `EXTRACTION_ERROR`).
- **Relational Data Exports**: Generates nested JSON (`articles.json`), relational CSV files (`articles.csv` and `comments.csv`), and Supabase staging CSV files (`articles_supabase.csv` and `comments_supabase.csv`).
- **Supabase Staging Preview & Upload**: Dedicated GUI preview tabs for inspecting Supabase table rows with un-truncated text inspection, read-only pre-upload dry run validation, and interactive database upload dialogs.
- **Diagnostic Logging**: Automated snapshot recording of HTML structures and extraction diagnostics in `data/diagnostics/`.

---

## Supported Sources & Scope

- **Primary Active Sources**:
  - **Yahoo News** (`news.yahoo.com`, `yahoo.com`)
  - **MSN** (`msn.com`)
  Yahoo News and MSN are the two primary, actively maintained, and live-tested sources in the application. They are the only sources selectable in the Candidate Discovery GUI.
- **Internal / Extension Adapters**:
  The repository contains 8 additional blog and civic adapters (TESL Ontario, HEPI, EngagementHQ, Cult of Pedagogy, Spencer Education, Wonkhe, Granicus Ideas, Legistar). These adapters represent internal backend modules tested strictly with offline fixtures; they are not part of the active user-facing collection workflow and do not appear as selectable sources in the Candidate Discovery GUI.

---

## System Compatibility

- **Standalone Executable**:
  - **Target Compatibility**: 64-bit Windows (Windows 10 / Windows 11 x64).
  - **Tested Environment**: Verified on **64-bit Windows 11**.
- **Python Source Code**:
  - **Version Requirement**: Python 3.11+.
  - **Tested Environment**: Verified on **Python 3.13** under 64-bit Windows 11 (source code uses cross-platform Python standard libraries and Playwright).

---

## Quick Start

### 1. Standalone Windows Executable (Recommended for Non-Developers)

The standalone executable package (`NewsArticleCollector.exe`, ~334 MB) bundles a Python runtime and Playwright Chromium browser binaries (both standard Chromium and Chromium Headless Shell). No Python installation, Git commands, or separate Playwright setup is required to run the packaged application.

- **GitHub Releases (When Published)**: When an official release asset is published to the repository's GitHub Releases section, users can download `NewsArticleCollector.exe` directly without compiling from source.

#### Running the Executable
1. Locate `NewsArticleCollector.exe` and its accompanying `SHA256SUMS.txt`.
2. Place `NewsArticleCollector.exe` in any normal writable folder on your computer.
3. Double-click `NewsArticleCollector.exe` to launch the application.

> **Note on File Outputs**: The standalone executable creates and manages its `data/` directories (`data/output/` and `data/diagnostics/`) relative to the folder where `NewsArticleCollector.exe` is placed.
>
> The executable is unsigned. Windows SmartScreen may show an unknown publisher. Verify the source of the download and compare `Get-FileHash ./NewsArticleCollector.exe -Algorithm SHA256` with `SHA256SUMS.txt` before running the file.

### Security and privacy limitations

This build is an academic research prototype. Chromium runs with its sandbox disabled and accepts invalid HTTPS certificates. The Supabase client can accept HTTP connections and follow redirects. The legacy JWT key filter can accept elevated keys, and server errors may expose submitted details. Keep Supabase disabled for general evaluation. If you use it in a controlled test, supply your own publishable or legacy anon key and verify the destination's permissions and Row Level Security policies.

Discovery sends the entered query or derived keywords to Bing. Collected records and diagnostics are stored locally. See [the user guide](USER_GUIDE.md) for collection and export details.

Browser subprocesses inherit the launch environment. CSV exports preserve collected text, including values that spreadsheet software may interpret as formulas. Import those columns as text when viewing raw exports.

---

### 2. Running from Python Source Code

Requires Python 3.11+ installed.

```powershell
# 1. Clone the public repository and navigate into the folder
git clone https://github.com/Duk707/News-Aggregator-Articles-and-Comments-Collector.git
cd News-Aggregator-Articles-and-Comments-Collector

# 2. Create and activate a virtual environment
python -m venv .venv
.venv\Scripts\activate

# 3. Install required dependencies
pip install -r requirements.txt

# 4. Install Playwright browser binaries
playwright install chromium

# 5. Launch the desktop GUI
python main.py
```

---

## Outputs Overview

Successful collection runs save datasets under `data/output/runs/<UTC timestamp>-<run ID>/`. **Open Output Folder** opens the latest saved run. The local `data/output/collection_history.json` index points to saved exports and records comment completeness and observed database status.

- **`articles.json`**: Complete nested dataset containing articles, metadata, comment status metrics, and nested comment trees.
- **`articles.csv`**: Tabular dataset containing article metadata, URLs, publication dates, and summary metrics.
- **`comments.csv`**: Tabular dataset containing individual comments and replies, linked to parent articles via `article_id`.

*Supabase Staging & Export*. The staging tabs and **Export Supabase CSVs...** use the current run's research dataset. **Upload to Supabase...** provides a read-only preflight covering RLS-visible records and an export of eligible inserts. A publishable key can be used on its own when the configured database role has the necessary permissions.

Discovery provenance stays with each imported article. Its Include Keywords become the Supabase keyword with the selected AND or OR operator. Manual and file-loaded URLs have a blank keyword unless you assign one. Supabase stores the normalized source `Yahoo` or `MSN` and source type `News`. Standard research exports retain the original publisher.

---

## Documentation Links

For detailed operational instructions, architectural specifications, and project rules, refer to:

- 📖 **[User Guide](USER_GUIDE.md)**: Comprehensive manual covering GUI navigation, Candidate Discovery parameters, export options, and troubleshooting.
- 🛠️ **[Developer Guide](DEVELOPER.md)**: In-depth technical documentation covering system architecture, adapter design, API specifications, PyInstaller build instructions, and testing.

---

## Repository Structure

```text
main.py                Desktop launcher
src/                   Collector, GUI, exports, and integrations
tests/                 Regression tests and fixtures
NewsArticleCollector.spec  Windows packaging configuration
requirements.txt       Python dependencies
pytest.ini             Test configuration
```

The application creates its local `data/` folders as needed. See [v1.2.0 release notes](RELEASE_NOTES.md) for the changes in this version.

---

## Ethical Collection & Responsible Use Statement

This application is built for academic and research purposes. It exclusively collects publicly accessible news articles and public user comments available through standard site access. It does **not** bypass paywalls, solve CAPTCHAs, use proxy rotation, or bypass user authentication controls. Conservative request delays are enforced to respect source server bandwidth.
