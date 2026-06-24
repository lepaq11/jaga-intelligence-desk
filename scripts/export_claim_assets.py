#!/usr/bin/env python3
"""Export transcript claims and register them as claim_assets."""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import sys
from pathlib import Path

from claims_query import add_claim_filters, fetch_claims
from common import PROJECT_ROOT, connect_db, setup_logging
from export_claims import export_csv, export_markdown

logger = setup_logging("export_claim_assets")
EXPORTS_DIR = PROJECT_ROOT / "exports"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export claims and register assets.")
    add_claim_filters(parser, default_limit=10)
    parser.add_argument("--claim-id", type=int, help="Export a specific claim.")
    parser.add_argument("--dry-run", action="store_true", help="Don't write files or DB.")
    parser.add_argument("--output-json", action="store_true", help="Output JSON summary.", default=True)
    return parser.parse_args(argv)


def register_asset(conn, claim_id: int, video_id: str, asset_type: str, local_path: str, size: int):
    now = datetime.datetime.utcnow().isoformat() + "Z"
    # Always insert a new record for exports because timestamps are different,
    # or we can just append them. We'll append.
    cur = conn.execute(
        """
        INSERT INTO claim_assets (claim_id, video_id, asset_type, local_path, file_size_bytes, status, created_at)
        VALUES (?, ?, ?, ?, ?, 'pending', ?)
        """,
        (claim_id, video_id, asset_type, local_path, size, now)
    )
    return cur.lastrowid


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    
    claims = fetch_claims(args)
    if args.claim_id:
        claims = [c for c in claims if c["claim_id"] == args.claim_id]

    if not claims:
        if args.output_json:
            print(json.dumps({"exported_count": 0, "results": []}))
        return 0

    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    
    # We will export JSON, CSV, MD for the whole batch, but the task says:
    # "Dla claimów wybranych filtrem twórz pliki: exports/claims_<timestamp>.json ..."
    # "po udanym uploadzie zapisz..." 
    # Should the asset be associated with ONE claim or multiple?
    # If the CSV has multiple claims, it should be associated with maybe claim_id=0 or the first claim_id?
    # Or maybe we export individual JSONs per claim?
    # Let's read the task: "Każdy klip wynikowy... Claimy mają być eksportowane jako JSON oraz CSV/Markdown do katalogu exports/... Klipy oraz pliki claims mają być uploadowane na Google Drive"
    # Let's export one batch file per format, and associate it with the first claim_id in the batch, or just all claim_ids.
    # Actually, if we just want to create individual claim exports, it's easier to map 1:1.
    # Let's export a batch file, but loop and insert it into `claim_assets` with `claim_id = first claim` so it can be uploaded. Wait, the schema has `claim_id` NOT NULL. So we must link it to a specific claim.
    # So it's probably better to generate individual claim export files, OR generate one summary file and link it to the first claim_id.
    # Let's link it to the first claim_id for simplicity, and add a comment.
    
    first_claim_id = claims[0]["claim_id"]
    first_video_id = claims[0]["video_id"]
    
    EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
    
    json_path = EXPORTS_DIR / f"claims_{timestamp}.json"
    csv_path = EXPORTS_DIR / f"claims_{timestamp}.csv"
    md_path = EXPORTS_DIR / f"claims_{timestamp}.md"
    
    results = []
    
    if not args.dry_run:
        # JSON
        with json_path.open("w", encoding="utf-8") as f:
            json.dump(claims, f, indent=2, ensure_ascii=False)
            
        # CSV
        export_csv(claims, csv_path)
        
        # MD
        export_markdown(claims, md_path)
        
        conn = connect_db()
        try:
            for p, atype in [(json_path, "claims_json"), (csv_path, "claims_csv"), (md_path, "claims_markdown")]:
                size = p.stat().st_size
                rel_path = str(p.relative_to(PROJECT_ROOT))
                register_asset(conn, first_claim_id, first_video_id, atype, rel_path, size)
                results.append({
                    "asset_type": atype,
                    "local_path": rel_path,
                    "file_size_bytes": size,
                    "status": "pending"
                })
            conn.commit()
        finally:
            conn.close()
    else:
        for atype, ext in [("claims_json", "json"), ("claims_csv", "csv"), ("claims_markdown", "md")]:
            rel_path = f"exports/claims_{timestamp}.{ext}"
            results.append({
                "asset_type": atype,
                "local_path": rel_path,
                "file_size_bytes": 0,
                "status": "dry_run"
            })

    if args.output_json:
        print(json.dumps({
            "exported_count": len(claims),
            "files_created": len(results),
            "results": results
        }, indent=2))
        
    return 0

if __name__ == "__main__":
    sys.exit(main())
