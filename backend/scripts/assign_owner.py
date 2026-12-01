"""One-off: give every project that has no owner to a company.

Run from ``backend/``::

    uv run python scripts/assign_owner.py <company_id> [--dry-run]

Projects (and so their simulations, reports and graphs) created before
companies existed have no owner and are hidden from signed-in users. This
assigns them all to one company. It reads the same storage folder as the app
(``UPLOAD_FOLDER``, honouring ``.env``) and does not start the app.
"""

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models.project import ProjectManager  # noqa: E402

_ID_RE = re.compile(r'[A-Za-z0-9_-]{1,128}')
_ALL = 1_000_000


def main(argv) -> int:
    parser = argparse.ArgumentParser(description="Give ownerless projects to a company.")
    parser.add_argument('company_id')
    parser.add_argument('--dry-run', action='store_true',
                        help="count the projects, change nothing")
    args = parser.parse_args(argv)

    if not _ID_RE.fullmatch(args.company_id):
        print("company_id must be 1-128 letters, digits, '_' or '-'", file=sys.stderr)
        return 2

    ownerless = [p for p in ProjectManager.list_projects(limit=_ALL) if not p.company_id]
    for project in ownerless:
        if args.dry_run:
            continue

        def stamp(proj):
            if not proj.company_id:
                proj.company_id = args.company_id

        ProjectManager.update_project(project.project_id, stamp)
    print(f"assigned {len(ownerless)} project(s)")
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
