"""Save your newest Primary-inbox emails as JSON fixtures for prompt testing.

Usage:  uv run python scripts/save_fixtures.py [--count 15]

Writes tests/fixtures/real_01.json ... real_NN.json (git-ignored, they contain real email).
To keep one in git: anonymise it by hand, then rename it to sample_*.json.
Only file names and subjects are printed, never bodies.
"""

import argparse
import json
import sys
from pathlib import Path

# Scripts live outside the butler package, so add the project root to the import path.
PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from butler import gmail_client  # noqa: E402

FIXTURES_DIR = PROJECT_DIR / "tests" / "fixtures"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--count", type=int, default=15, help="how many emails to save")
    args = parser.parse_args()

    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    emails = gmail_client.list_full(gmail_client.get_service(), max_results=args.count)

    for i, email in enumerate(emails, start=1):
        path = FIXTURES_DIR / f"real_{i:02d}.json"
        path.write_text(json.dumps(email, indent=2, ensure_ascii=False))
        print(f"  {path.name}: {email['subject'] or '(no subject)'}")
    print(f"Saved {len(emails)} fixtures to {FIXTURES_DIR.relative_to(PROJECT_DIR)}/")


if __name__ == "__main__":
    main()
