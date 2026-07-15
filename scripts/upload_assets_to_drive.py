#!/usr/bin/env python3
"""Upload assets to Google Drive using a Service Account or OAuth user credentials."""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from common import PROJECT_ROOT, connect_db, setup_logging

# Attempt to import google auth libraries
try:
    from google.oauth2 import service_account
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload
    GOOGLE_API_AVAILABLE = True
except ImportError:
    GOOGLE_API_AVAILABLE = False

logger = setup_logging("upload_assets")
load_dotenv()

SCOPES = ["https://www.googleapis.com/auth/drive.file"]

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Upload claim assets to Google Drive.")
    parser.add_argument("--claim-id", type=int, help="Upload assets for specific claim ID.")
    parser.add_argument("--asset-id", type=int, help="Upload specific asset ID.")
    parser.add_argument("--pending", action="store_true", help="Upload all pending assets.")
    parser.add_argument("--file", type=str, help="Upload a specific local file.")
    parser.add_argument("--folder-id", type=str, help="Target Google Drive Folder ID.")
    parser.add_argument("--dry-run", action="store_true", help="Don't upload or update DB.")
    parser.add_argument("--force", action="store_true", help="Upload even if status is not pending.")
    parser.add_argument("--output-json", action="store_true", help="Output JSON summary.", default=True)
    return parser.parse_args(argv)

def get_drive_service_service_account():
    cred_path = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not cred_path:
        raise ValueError("Missing GOOGLE_SERVICE_ACCOUNT_JSON or GOOGLE_APPLICATION_CREDENTIALS in .env")
    
    cred_path = Path(cred_path)
    if not cred_path.is_absolute():
        cred_path = PROJECT_ROOT / cred_path
        
    if not cred_path.exists():
        raise FileNotFoundError(f"Credentials file not found at {cred_path}")

    creds = service_account.Credentials.from_service_account_file(
        str(cred_path), scopes=SCOPES
    )
    return build("drive", "v3", credentials=creds)

def get_drive_service_oauth():
    creds = None
    token_path = os.environ.get("GOOGLE_DRIVE_TOKEN_JSON", "secrets/google-drive-token.json")
    client_path = os.environ.get("GOOGLE_OAUTH_CLIENT_JSON", "secrets/google-oauth-client.json")
    redirect_port = int(os.environ.get("GOOGLE_OAUTH_REDIRECT_PORT", 8090))
    
    token_file = Path(token_path)
    if not token_file.is_absolute():
        token_file = PROJECT_ROOT / token_file
        
    client_file = Path(client_path)
    if not client_file.is_absolute():
        client_file = PROJECT_ROOT / client_file
    
    if token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
        
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not client_file.exists():
                raise FileNotFoundError(f"OAuth client file not found: {client_file}")
            flow = InstalledAppFlow.from_client_secrets_file(str(client_file), SCOPES)
            print("Starting OAuth flow. If running on a VM over SSH, forward the port locally:", file=sys.stderr)
            print(f"gcloud compute ssh ... -- -N -L {redirect_port}:127.0.0.1:{redirect_port}", file=sys.stderr)
            print("Or just open the URL provided below.", file=sys.stderr)
            creds = flow.run_local_server(port=redirect_port, open_browser=False)
            
        token_file.parent.mkdir(parents=True, exist_ok=True)
        with open(token_file, "w") as token:
            token.write(creds.to_json())
            
    return build("drive", "v3", credentials=creds)

def get_drive_service():
    if not GOOGLE_API_AVAILABLE:
        raise RuntimeError("Google API clients not installed. Please pip install google-api-python-client google-auth google-auth-oauthlib")
    
    auth_mode = os.environ.get("GOOGLE_DRIVE_AUTH_MODE", "service_account").strip().lower()
    
    if auth_mode == "oauth":
        return get_drive_service_oauth()
    else:
        return get_drive_service_service_account()

def upload_file(service, local_path: Path, folder_id: str, dry_run: bool) -> dict:
    if not local_path.exists():
        raise FileNotFoundError(f"File not found: {local_path}")

    file_metadata = {
        "name": local_path.name,
        "parents": [folder_id] if folder_id else []
    }
    
    # Guess mimetype
    mimetype = "application/octet-stream"
    if local_path.suffix == ".mp4":
        mimetype = "video/mp4"
    elif local_path.suffix == ".json":
        mimetype = "application/json"
    elif local_path.suffix == ".csv":
        mimetype = "text/csv"
    elif local_path.suffix == ".md":
        mimetype = "text/markdown"

    if dry_run:
        return {
            "id": "dry_run_id",
            "webViewLink": "https://drive.google.com/dry_run"
        }

    media = MediaFileUpload(str(local_path), mimetype=mimetype, resumable=True)
    try:
        file = service.files().create(
            body=file_metadata,
            media_body=media,
            fields="id, webViewLink"
        ).execute()
        return file
    except Exception as e:
        err_str = str(e).lower()
        if "storage quota" in err_str:
            auth_mode = os.environ.get("GOOGLE_DRIVE_AUTH_MODE", "service_account").strip().lower()
            if auth_mode == "service_account":
                raise RuntimeError(
                    "Google Drive API error: Service Accounts do not have storage quota on personal drives. "
                    "Please leverage shared drives, or switch to OAuth delegation by setting "
                    "GOOGLE_DRIVE_AUTH_MODE=oauth in .env and configuring OAuth credentials."
                ) from e
        raise e

def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    
    try:
        service = None
        if not args.dry_run or args.file:
            service = get_drive_service()
    except Exception as e:
        logger.error(str(e))
        if args.output_json:
            print(json.dumps({"error": str(e), "checked_assets_count": 0, "uploaded_count": 0, "error_count": 1, "results": []}))
        return 1

    conn = connect_db()
    results = []
    error_count = 0
    uploaded_count = 0

    try:
        if args.file:
            # Simple file upload mode
            path = Path(args.file)
            folder = args.folder_id or os.environ.get("GOOGLE_DRIVE_CLAIMS_FOLDER_ID")
            try:
                res = upload_file(service, path, folder, args.dry_run)
                results.append({
                    "local_path": str(path),
                    "drive_file_id": res["id"],
                    "drive_url": res.get("webViewLink", ""),
                    "status": "uploaded"
                })
                uploaded_count += 1
            except Exception as e:
                error_count += 1
                results.append({
                    "local_path": str(path),
                    "status": "error",
                    "error_message": str(e)
                })
        else:
            # DB mode
            query = "SELECT * FROM claim_assets WHERE 1=1"
            params = []
            
            if args.asset_id:
                query += " AND asset_id = ?"
                params.append(args.asset_id)
            elif args.claim_id:
                query += " AND claim_id = ?"
                params.append(args.claim_id)
            elif args.pending:
                query += " AND status IN ('pending', 'created')"
            elif not args.force:
                query += " AND status IN ('pending', 'created')" # Default if no specific ID given

            cur = conn.execute(query, params)
            assets = [dict(row) for row in cur.fetchall()]

            for asset in assets:
                try:
                    if asset["status"] == "uploaded" and not args.force:
                        continue
                        
                    local_path = PROJECT_ROOT / asset["local_path"]
                    
                    folder_id = args.folder_id
                    if not folder_id:
                        if asset["asset_type"] == "clip_mp4":
                            folder_id = os.environ.get("GOOGLE_DRIVE_CLIPS_FOLDER_ID")
                        else:
                            folder_id = os.environ.get("GOOGLE_DRIVE_CLAIMS_FOLDER_ID")

                    res = upload_file(service, local_path, folder_id, args.dry_run)
                    
                    res_obj = {
                        "asset_id": asset["asset_id"],
                        "claim_id": asset["claim_id"],
                        "local_path": asset["local_path"],
                        "drive_file_id": res["id"],
                        "drive_url": res.get("webViewLink", ""),
                        "status": "uploaded"
                    }
                    
                    if not args.dry_run:
                        now = datetime.datetime.utcnow().isoformat() + "Z"
                        conn.execute(
                            """
                            UPDATE claim_assets 
                            SET drive_file_id = ?, drive_url = ?, status = ?, updated_at = ?
                            WHERE asset_id = ?
                            """,
                            (res["id"], res.get("webViewLink", ""), "uploaded", now, asset["asset_id"])
                        )
                    
                    results.append(res_obj)
                    uploaded_count += 1
                    logger.info("Uploaded asset %s to Drive", asset["asset_id"])
                except Exception as e:
                    error_count += 1
                    logger.error("Failed to upload asset %s: %s", asset["asset_id"], str(e))
                    
                    if not args.dry_run:
                        now = datetime.datetime.utcnow().isoformat() + "Z"
                        conn.execute(
                            """
                            UPDATE claim_assets 
                            SET status = 'error', error_message = ?, updated_at = ?
                            WHERE asset_id = ?
                            """,
                            (str(e), now, asset["asset_id"])
                        )
                        
                    results.append({
                        "asset_id": asset["asset_id"],
                        "claim_id": asset["claim_id"],
                        "local_path": asset["local_path"],
                        "status": "error",
                        "error_message": str(e)
                    })

            if not args.dry_run:
                conn.commit()

    finally:
        conn.close()

    summary = {
        "checked_assets_count": len(results),
        "uploaded_count": uploaded_count,
        "error_count": error_count,
        "results": results
    }

    if args.output_json:
        print(json.dumps(summary, indent=2))

    return 0 if error_count == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
