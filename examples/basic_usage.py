"""Minimal programmatic use of PSTforge.

Equivalent to: pstforge run --config config.yaml
Requires a working libpff-python (see README — Docker recommended).
"""
from pathlib import Path

from pstforge import load_config, run_pipeline

config = load_config(Path("config.yaml"))

# Safe by default: config.ocr.provider == "none" means no data leaves this machine.
result = run_pipeline(config)

print(f"status:      {result.status}")
print(f"emails:      {result.emails_processed}")
print(f"duplicates:  {result.duplicates_skipped}")
print(f"report:      {result.report_path}")
raise SystemExit(result.exit_code)
