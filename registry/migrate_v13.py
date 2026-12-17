"""One-off migration of the committed database to schema v13.

    python -m registry.migrate_v13 [--db registry.sqlite]

v13 adds size to every printing, worked out at export time from the
card's category and data/sizes.json. Nothing is stored, so the database
changes only its recorded version.
"""

import argparse
import sys

from .db import get_meta, open_db, set_meta


def migrate(con):
    found = get_meta(con, "schema_version")
    if found != "12":
        raise ValueError(f"expected a v12 database, found schema_version {found!r}")
    set_meta(con, "schema_version", "13")
    con.commit()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="registry.sqlite")
    args = parser.parse_args()
    con = open_db(args.db)
    migrate(con)
    con.close()
    print(f"{args.db}: migrated to schema v13")


if __name__ == "__main__":
    sys.exit(main())
