# Changelog

## [3.3] - 2026-11-03
- **CI/CD & Scraper Hardening**: Added HTTP session retry adapters, exponential backoff, `Content-Length` truncation detection, and ZIP archive integrity validation across all FAA data downloads (`DOF`, `NASR`, and `NMS-API` NOTAM streams).
- **96% Faster NASR Sync**: Updated NASR scraper (`get_nasr_candidate_urls`) to prioritize the standalone ~10 MB `APT.zip` archive over the full ~259 MB 28-Day Subscription archive, with automatic fallback to the full subscription and prior AIRAC cycle.
- **Workflow Reliability**: Added step-level retry loops, job timeouts, and unbuffered Python logging in `.github/workflows/deploy.yml`.
- **Self-Contained Keepalive Workflow**: Replaced the blocked third-party `gautamkrishnar/keepalive-workflow@v2` action in `.github/workflows/keepalive.yml` with native `gh` API workflow re-enabling and conditional empty-commit keepalive logic.

## [3.2] - 2026-06-13
- Major optimization: migrated the backend script to an `ijson` streaming architecture, resolving Raspberry Pi memory/OOM crashes and stabilizing the automated pipeline.

## [3.1.1] - 2026-06-04
- Fixed an issue with the FAA NOTAM API blocking automated requests, restoring live unlit obstacle outage data.
