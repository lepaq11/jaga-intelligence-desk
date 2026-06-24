#!/usr/bin/env python3
"""Create short MP4 clips for claims."""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import math
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from claims_query import add_claim_filters, fetch_claims
from common import PROJECT_ROOT, connect_db, setup_logging

logger = setup_logging("create_claim_clip")
CLIPS_DIR = PROJECT_ROOT / "clips"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create MP4 clips for claims.")
    add_claim_filters(parser, default_limit=10)
    parser.add_argument("--claim-id", type=int, help="Process a specific claim ID.")
    parser.add_argument("--dry-run", action="store_true", help="Don't write files or DB.")
    parser.add_argument("--force", action="store_true", help="Overwrite existing clip.")
    parser.add_argument("--max-size-mb", type=float, default=10.0, help="Max output size in MB.")
    parser.add_argument("--target-height", type=int, default=480, help="Target video height.")
    parser.add_argument("--preview", action="store_true", help="Just print the command.")
    parser.add_argument("--output-json", action="store_true", help="Output JSON result.", default=True)
    
    args = parser.parse_args(argv)
    return args


def insert_or_update_asset(conn, claim_id: int, video_id: str, asset_type: str, local_path: str, size: int, status: str, error_msg: str = ""):
    now = datetime.datetime.utcnow().isoformat() + "Z"
    cur = conn.execute(
        """
        SELECT asset_id FROM claim_assets 
        WHERE claim_id = ? AND asset_type = ?
        """,
        (claim_id, asset_type)
    )
    row = cur.fetchone()
    if row:
        conn.execute(
            """
            UPDATE claim_assets 
            SET local_path = ?, file_size_bytes = ?, status = ?, error_message = ?, updated_at = ?
            WHERE asset_id = ?
            """,
            (local_path, size, status, error_msg, now, row["asset_id"])
        )
        return row["asset_id"]
    else:
        cur = conn.execute(
            """
            INSERT INTO claim_assets (claim_id, video_id, asset_type, local_path, file_size_bytes, status, error_message, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (claim_id, video_id, asset_type, local_path, size, status, error_msg, now)
        )
        return cur.lastrowid


def compute_bitrate(duration: float, max_mb: float) -> int:
    # Use 90% of max_mb as target to be safe
    target_bits = max_mb * 0.9 * 8 * 1024 * 1024
    if duration <= 0:
        duration = 10
    total_bitrate = target_bits / duration
    video_bitrate = int(total_bitrate - 64000) # 64k audio
    # Cap video bitrate at reasonable quality
    return min(video_bitrate, 2000000)


def create_clip(claim: dict, args: argparse.Namespace) -> dict:
    video_id = claim["video_id"]
    claim_id = claim["claim_id"]
    start_sec = claim["start_seconds"]
    end_sec = claim["end_seconds"]
    video_url = claim["video_url"]
    
    if not video_url:
        video_url = f"https://www.youtube.com/watch?v={video_id}"

    # Pad start and end slightly if needed, but let's stick to exact
    duration = max(end_sec - start_sec, 1)

    out_dir = CLIPS_DIR / video_id
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"claim_{claim_id}.mp4"
    tmp_path = out_dir / f"claim_{claim_id}_tmp.mp4"

    # Relative path for DB
    rel_path = str(out_path.relative_to(PROJECT_ROOT))

    if out_path.exists() and not args.force:
        size = out_path.stat().st_size
        return {
            "claim_id": claim_id,
            "video_id": video_id,
            "local_path": rel_path,
            "file_size_bytes": size,
            "duration_seconds": duration,
            "status": "skipped_exists"
        }

    v_bitrate = compute_bitrate(duration, args.max_size_mb)
    
    if v_bitrate < 50000:
        return {
            "claim_id": claim_id,
            "video_id": video_id,
            "local_path": rel_path,
            "file_size_bytes": 0,
            "duration_seconds": duration,
            "status": "error",
            "error_message": "Clip too long for size limit"
        }

    # Command to download specific section via yt-dlp and ffmpeg
    # We pipe to ffmpeg directly? yt-dlp --download-sections handles it with ffmpeg.
    # Better to download to temp file first.
    dl_cmd = [
        "yt-dlp",
        "--download-sections", f"*{start_sec}-{end_sec}",
        "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "-o", str(tmp_path),
        video_url
    ]

    if args.preview:
        print("PREVIEW:", shlex.join(dl_cmd))
        return {
            "claim_id": claim_id,
            "video_id": video_id,
            "local_path": rel_path,
            "status": "preview"
        }

    if args.dry_run:
        return {
            "claim_id": claim_id,
            "video_id": video_id,
            "local_path": rel_path,
            "file_size_bytes": 0,
            "duration_seconds": duration,
            "status": "dry_run"
        }

    try:
        if tmp_path.exists():
            tmp_path.unlink()
        subprocess.run(dl_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        
        # Now compress and resize
        ff_cmd = [
            "ffmpeg", "-y", "-i", str(tmp_path),
            "-vf", f"scale=-2:{args.target_height}",
            "-c:v", "libx264", "-b:v", str(v_bitrate),
            "-c:a", "aac", "-b:a", "64k",
            str(out_path)
        ]
        subprocess.run(ff_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        
        if tmp_path.exists():
            tmp_path.unlink()
            
        size = out_path.stat().st_size
        status = "created"
        error_message = ""
        
        if size > args.max_size_mb * 1024 * 1024:
            # Fallback 360p
            logger.info("Size %d exceeds %f MB, trying 360p", size, args.max_size_mb)
            v_bitrate_360 = compute_bitrate(duration, args.max_size_mb)
            ff_cmd_360 = [
                "ffmpeg", "-y", "-i", str(out_path),
                "-vf", "scale=-2:360",
                "-c:v", "libx264", "-b:v", str(int(v_bitrate_360 * 0.8)),
                "-c:a", "aac", "-b:a", "64k",
                str(tmp_path)
            ]
            subprocess.run(ff_cmd_360, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            os.replace(tmp_path, out_path)
            size = out_path.stat().st_size
            
            if size > args.max_size_mb * 1024 * 1024:
                status = "error"
                error_message = f"File too large: {size} bytes"
                out_path.unlink()
            
    except subprocess.CalledProcessError as e:
        status = "error"
        error_message = e.stderr.decode('utf-8', errors='replace') if e.stderr else str(e)
        size = 0

    return {
        "claim_id": claim_id,
        "video_id": video_id,
        "local_path": rel_path,
        "file_size_bytes": size,
        "duration_seconds": duration,
        "status": status,
        "error_message": error_message
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    
    claims = fetch_claims(args)
    if args.claim_id:
        claims = [c for c in claims if c["claim_id"] == args.claim_id]

    results = []
    error_count = 0
    clips_created = 0

    conn = connect_db()
    try:
        for c in claims:
            res = create_clip(c, args)
            if res["status"] == "error":
                error_count += 1
                logger.error("Error creating clip for claim %s: %s", res["claim_id"], res.get("error_message"))
            elif res["status"] == "created":
                clips_created += 1
                logger.info("Created clip for claim %s", res["claim_id"])
            
            results.append(res)
            
            if not args.dry_run and not args.preview:
                insert_or_update_asset(
                    conn, 
                    res["claim_id"], 
                    res["video_id"], 
                    "clip_mp4", 
                    res["local_path"], 
                    res["file_size_bytes"], 
                    res["status"],
                    res.get("error_message", "")
                )
        conn.commit()
    finally:
        conn.close()

    summary = {
        "checked_claims_count": len(claims),
        "clips_created_count": clips_created,
        "error_count": error_count,
        "max_size_mb": args.max_size_mb,
        "results": results
    }

    if args.output_json:
        print(json.dumps(summary, indent=2))
        
    return 0 if error_count == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
