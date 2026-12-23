# 0.73.1
## Bugs Fixed
  - The SDK can be installed with `filelock` 4.x. It required 3.x, which has no release that fixes CVE-2026-112940 and related advisories. `filelock` 4.3.0 and later fix them, and need Python 3.11 or later. If a lockfile or an existing environment holds `filelock` at 3.x, upgrade it along with `roboto`.

