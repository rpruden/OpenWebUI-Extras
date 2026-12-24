#!/usr/bin/env python3
"""Remove the Open WebUI Cost Footer filter and its price refresh action from
an Open WebUI container.

Run as root inside the open-webui container, from the folder that holds
uninstall.py:

    python3 uninstall.py

What it does: deletes the owui_cost_footer and owui_cost_footer_refresh rows
from <data-dir>/webui.db. The static price snapshot in
<data-dir>/cost-footer/prices.json is left in place. The filter stays loaded
in the running Open WebUI process until it restarts.
"""

import argparse
import os
import sqlite3

FUNCTION_ID = "owui_cost_footer"
ACTION_ID = "owui_cost_footer_refresh"


def log(*msg):
    print("[uninstall]", *msg, flush=True)


def remove_row(db_path):
    con = sqlite3.connect(db_path, timeout=15)
    cols = {row[1] for row in con.execute("pragma table_info(function)")}
    if "id" not in cols:
        con.close()
        log("no function table in", db_path)
        return
    for function_id in (FUNCTION_ID, ACTION_ID):
        row = con.execute("select 1 from function where id = ?", (function_id,)).fetchone()
        if row:
            con.execute("delete from function where id = ?", (function_id,))
            con.commit()
            log("deleted function row", function_id)
        else:
            log("no function row", function_id, "to delete")
    con.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("OWUI_DATA_DIR", "/app/backend/data"),
        help="Open WebUI data directory (default: /app/backend/data)",
    )
    args = parser.parse_args()
    db_path = os.path.join(os.path.abspath(args.data_dir), "webui.db")
    if not os.path.isfile(db_path):
        raise SystemExit("no webui.db under %s (run inside the open-webui container)" % args.data_dir)
    remove_row(db_path)
    log("done. Restart open-webui to unload the filter.")


if __name__ == "__main__":
    main()
