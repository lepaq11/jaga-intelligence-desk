#!/usr/bin/env python3
"""Sanity checks for claim media pipeline."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from common import PROJECT_ROOT

def test_claim_id_override():
    print("Testing --claim-id override...")
    # First, let's find any existing claim_id from the database
    cmd_sql = ["sqlite3", str(PROJECT_ROOT / "data" / "jaga.sqlite"), "SELECT claim_id FROM transcript_claims LIMIT 1;"]
    res_sql = subprocess.run(cmd_sql, capture_output=True, text=True)
    
    if res_sql.returncode != 0 or not res_sql.stdout.strip():
        print("Skipping test: No claims found in database.")
        return
        
    claim_id = res_sql.stdout.strip().split('\n')[0]
    print(f"Using test claim_id: {claim_id}")
    
    # Run process_claim_media with that claim_id and very strict filters that normally wouldn't match
    cmd = [
        sys.executable, str(PROJECT_ROOT / "scripts" / "process_claim_media.py"),
        "--claim-id", claim_id,
        "--min-score", "999",  # Impossible score
        "--status", "needs_verification", # Force a specific status
        "--action", "ignore", # Force action
        "--dry-run",
        "--output-json"
    ]
    
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print("Error running process_claim_media.py:")
        print(res.stderr)
        sys.exit(1)
        
    try:
        output = json.loads(res.stdout)
        
        # Check export stage
        export_count = output.get("export", {}).get("exported_count", 0)
        if export_count != 1:
            print(f"FAIL: Expected exported_count=1, got {export_count}")
            sys.exit(1)
            
        # Check clips stage
        clips_count = output.get("clips", {}).get("checked_claims_count", 0)
        if clips_count != 1:
            print(f"FAIL: Expected checked_claims_count=1 in clips, got {clips_count}")
            sys.exit(1)
            
        print("SUCCESS: --claim-id properly overrides other filters.")
        
    except json.JSONDecodeError:
        print("FAIL: Could not decode JSON output.")
        print(res.stdout)
        sys.exit(1)

if __name__ == "__main__":
    test_claim_id_override()
