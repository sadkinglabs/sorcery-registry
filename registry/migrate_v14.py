"""One-off migration of the committed database to schema v14.

    python -m registry.migrate_v14 [--db registry.sqlite]

v14 adds set_symbol to the export: a default on sets, the resolved mark on printings.
Only the recorded version changes in the database.
"""

import argparse
import sys

from .db import get_meta, open_db, set_meta


def migrate(con):
    found = get_meta(con, "schema_version")
    if found != "13":
        raise ValueError(f"expected a v13 database, found schema_version {found!r}")
    set_meta(con, "schema_version", "14")
    con.commit()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="registry.sqlite")
    args = parser.parse_args()
    con = open_db(args.db)
    migrate(con)
    con.close()
    print(f"{args.db}: migrated to schema v14")


if __name__ == "__main__":
    sys.exit(main())
