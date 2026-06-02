#!/usr/bin/env python3
"""Export transcript claims from SQLite to CSV or Markdown."""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

from claims_query import CSV_FIELDS, add_claim_filters, fetch_claims
from common import PROJECT_ROOT

DEFAULT_EXPORT_LIMIT = 100


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export transcript claims to CSV or Markdown.")
    add_claim_filters(parser, default_limit=DEFAULT_EXPORT_LIMIT)
    parser.add_argument(
        "--format",
        choices=("csv", "markdown"),
        required=True,
        help="Export format: csv or markdown.",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Output path, e.g. exports/claims.csv or exports/claims.md",
    )
    return parser.parse_args(argv)


def resolve_output_path(output: str) -> Path:
    path = Path(output)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


def _val(claim: dict, key: str) -> str:
    value = claim.get(key)
    if value is None:
        return ""
    return str(value)


def export_csv(claims: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for claim in claims:
            writer.writerow({field: _val(claim, field) for field in CSV_FIELDS})


def export_markdown(claims: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = [
        "# Jaga Intelligence Desk — Claims Export",
        "",
        f"Total claims: {len(claims)}",
        "",
    ]

    for idx, claim in enumerate(claims, start=1):
        lines.extend(
            [
                f"## Claim {idx} — ID {_val(claim, 'claim_id')}",
                "",
                f"- **channel_name:** {_val(claim, 'channel_name')}",
                f"- **video_title:** {_val(claim, 'video_title')}",
                f"- **video_url:** {_val(claim, 'video_url')}",
                f"- **time:** {_val(claim, 'start_time')} – {_val(claim, 'end_time')}",
                f"- **topic:** {_val(claim, 'topic')}",
                f"- **claim_type:** {_val(claim, 'claim_type')}",
                f"- **confidence:** {_val(claim, 'confidence')}",
                f"- **importance_score:** {_val(claim, 'importance_score')}",
                f"- **action:** {_val(claim, 'action')}",
                f"- **status:** {_val(claim, 'status')}",
                "",
                "### claim",
                "",
                _val(claim, "claim") or "—",
                "",
                "### quote",
                "",
                _val(claim, "quote") or "—",
                "",
                "### tweet_draft",
                "",
                _val(claim, "tweet_draft") or "—",
                "",
                "### article_angle",
                "",
                _val(claim, "article_angle") or "—",
                "",
                "### clip_command",
                "",
                "```bash",
                _val(claim, "clip_command") or "—",
                "```",
                "",
                "---",
                "",
            ]
        )

    path.write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        claims = fetch_claims(args)
        output_path = resolve_output_path(args.output)

        if args.format == "csv":
            export_csv(claims, output_path)
        else:
            export_markdown(claims, output_path)

        print(f"Exported {len(claims)} claim(s) to {output_path}")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
