#!/usr/bin/env python3
"""Verify the pypff recipients patch: extract recipient rows from a real PST."""
import json
import sys

import pypff

PROPS = {0x3001: "display_name", 0x39FE: "smtp_address", 0x3003: "email_address",
         0x0C15: "recipient_type", 0x3002: "address_type"}
RECIP_TYPE = {1: "to", 2: "cc", 3: "bcc"}


def walk(folder):
    for i in range(folder.number_of_sub_messages):
        yield folder.get_sub_message(i)
    for j in range(folder.number_of_sub_folders):
        yield from walk(folder.get_sub_folder(j))


def main():
    f = pypff.file()
    f.open(sys.argv[1])
    stats = {"messages": 0, "with_table": 0, "without_table": 0, "errors": 0,
             "recipient_rows": 0, "rows_with_smtp": 0, "rows_with_name": 0,
             "rows_with_type": 0}
    samples = []
    for m in walk(f.get_root_folder()):
        stats["messages"] += 1
        try:
            recips = m.get_recipients()
        except OSError as exc:
            stats["errors"] += 1
            if stats["errors"] == 1:
                stats["first_error"] = str(exc)[:200]
            continue
        if recips is None:
            stats["without_table"] += 1
            continue
        stats["with_table"] += 1
        rows = []
        for i in range(recips.number_of_record_sets):
            rs = recips.get_record_set(i)
            row = {}
            for j in range(rs.number_of_entries):
                e = rs.get_entry(j)
                if e.entry_type in PROPS:
                    try:
                        v = e.get_data_as_string()
                    except Exception:
                        try:
                            v = e.get_data_as_integer()
                        except Exception:
                            v = None
                    row[PROPS[e.entry_type]] = v
            if "recipient_type" in row:
                row["kind"] = RECIP_TYPE.get(row["recipient_type"], "?")
                stats["rows_with_type"] += 1
            stats["recipient_rows"] += 1
            stats["rows_with_smtp"] += bool(row.get("smtp_address"))
            stats["rows_with_name"] += bool(row.get("display_name"))
            rows.append(row)
        if rows and len(samples) < 3:
            samples.append(rows)
    print(json.dumps({"stats": stats, "samples": samples}, indent=2, default=str))


if __name__ == "__main__":
    main()
