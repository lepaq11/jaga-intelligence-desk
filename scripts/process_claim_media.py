#!/usr/bin/env python3
"""Wrapper script to process claim media: create clips, export claims, upload to Drive."""
from __future__ import annotations

import argparse
import json
import logging
import shlex
import subprocess
import sys
from pathlib import Path

from common import PROJECT_ROOT, setup_logging

logger = setup_logging("process_claim_media")

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Full pipeline for claim media.")
    parser.add_argument("--limit", type=int, default=10, help="Limit number of claims.")
    parser.add_argument("--claim-id", type=int, help="Specific claim ID.")
    parser.add_argument("--min-score", type=int, default=1, help="Minimum importance score.")
    parser.add_argument("--action", choices=("all", "tweet", "article", "monitor", "ignore"), default="all")
    parser.add_argument("--status", choices=("all", "new", "tweet_candidate", "article_candidate", "needs_verification"), default="all")
    parser.add_argument("--max-size-mb", type=float, default=10.0, help="Max clip size in MB.")
    parser.add_argument("--dry-run", action="store_true", help="Dry run mode.")
    parser.add_argument("--force", action="store_true", help="Force overwrite/upload.")
    parser.add_argument("--skip-drive", action="store_true", help="Skip Google Drive upload.")
    parser.add_argument("--skip-clips", action="store_true", help="Skip creating MP4 clips.")
    parser.add_argument("--output-json", action="store_true", help="Output JSON.", default=True)
    return parser.parse_args(argv)

def run_script(script_name: str, args_list: list[str]) -> dict:
    cmd = ["python3", str(PROJECT_ROOT / "scripts" / script_name)] + args_list
    logger.info("Running: %s", shlex.join(cmd))
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        logger.error("Script %s failed: %s", script_name, res.stderr)
        return {"error": res.stderr}
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return {"error": "Invalid JSON output", "raw": res.stdout}

def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    
    results = {}
    
    base_args = ["--limit", str(args.limit), "--min-score", str(args.min_score), "--status", args.status, "--action", args.action]
    if args.claim_id:
        base_args.extend(["--claim-id", str(args.claim_id)])
    if args.dry_run:
        base_args.append("--dry-run")
        
    # 1. Export claims
    export_args = base_args.copy()
    results["export"] = run_script("export_claim_assets.py", export_args)
    
    # 2. Create clips
    if not args.skip_clips:
        clip_args = base_args.copy()
        clip_args.extend(["--max-size-mb", str(args.max_size_mb)])
        if args.force:
            clip_args.append("--force")
        results["clips"] = run_script("create_claim_clip.py", clip_args)
    
    # 3. Upload to Drive
    if not args.skip_drive:
        upload_args = ["--pending"]
        if args.dry_run:
            upload_args.append("--dry-run")
        if args.force:
            upload_args.append("--force")
        if args.claim_id:
            upload_args.extend(["--claim-id", str(args.claim_id)])
        results["upload"] = run_script("upload_assets_to_drive.py", upload_args)
        
    if args.output_json:
        print(json.dumps(results, indent=2))
        
    # Determine exit code
    has_errors = any("error" in stage_res or stage_res.get("error_count", 0) > 0 for stage_res in results.values())
    return 1 if has_errors else 0

if __name__ == "__main__":
    sys.exit(main())
