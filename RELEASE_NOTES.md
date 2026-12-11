# v1.2.0 release notes

- Added local collection history and separate directories for each run. Discovery, collection, and Supabase staging use stronger article identity and duplicate evidence.
- Improved MSN article and publication metadata extraction and Yahoo Tech headline selection. Missing publication dates stay blank.
- Preserved each article's discovery keywords and standardized the Yahoo and MSN source fields used in Supabase staging.
- Improved the Supabase read-only preview and conflict handling. The preview identifies eligible inserts, verified matches, changed content, and ambiguous matches.

The Windows x64 executable is unsigned. Compare its SHA-256 with the accompanying `SHA256SUMS.txt`. This academic research prototype retains the browser and Supabase security limitations described in the [README](README.md#security-and-privacy-limitations).
