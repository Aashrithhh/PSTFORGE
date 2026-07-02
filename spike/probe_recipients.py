#!/usr/bin/env python3
"""Follow-up spike: where do recipients and transport headers live (if anywhere)?"""
import json
import sys

import pypff

INTERESTING = {
    0x007D: "transport_headers", 0x1035: "internet_message_id",
    0x1042: "in_reply_to", 0x1039: "references",
    0x0E04: "display_to", 0x0E03: "display_cc", 0x0E02: "display_bcc",
    0x3001: "recip_display_name", 0x39FE: "recip_smtp", 0x3003: "recip_email",
    0x0C15: "recip_type", 0x5D01: "sender_smtp", 0x0C1F: "sender_email",
    0x5D02: "sent_rep_smtp",
}


def walk(folder):
    for i in range(folder.number_of_sub_messages):
        yield folder.get_sub_message(i)
    for j in range(folder.number_of_sub_folders):
        yield from walk(folder.get_sub_folder(j))


def main():
    f = pypff.file()
    f.open(sys.argv[1])
    found = {name: 0 for name in INTERESTING.values()}
    multi_rs = 0
    rs_layout_sample = None
    n = 0
    for m in walk(f.get_root_folder()):
        n += 1
        try:
            nrs = m.number_of_record_sets
            if nrs > 1:
                multi_rs += 1
            layout = []
            for i in range(nrs):
                rs = m.get_record_set(i)
                types = set()
                for j in range(rs.number_of_entries):
                    types.add(rs.get_entry(j).entry_type)
                layout.append(sorted(hex(t) for t in types))
                for t in types:
                    if t in INTERESTING:
                        found[INTERESTING[t]] += 1
            if rs_layout_sample is None and nrs > 1:
                rs_layout_sample = layout
        except OSError as exc:
            print(f"msg record sets failed: {str(exc)[:100]}", file=sys.stderr)
    # sample values for display_to on first message that has it
    sample_vals = {}
    for m in walk(f.get_root_folder()):
        try:
            for i in range(m.number_of_record_sets):
                rs = m.get_record_set(i)
                for j in range(rs.number_of_entries):
                    e = rs.get_entry(j)
                    if e.entry_type in (0x0E04, 0x0E03, 0x0C1F, 0x5D01):
                        try:
                            sample_vals[hex(e.entry_type)] = e.get_data_as_string()
                        except Exception:
                            pass
        except OSError:
            continue
        if sample_vals:
            break
    print(json.dumps({
        "messages": n,
        "messages_with_multiple_record_sets": multi_rs,
        "multi_record_set_layout_sample": rs_layout_sample,
        "property_hits": found,
        "sample_values": sample_vals,
        "file_api": [x for x in dir(f) if not x.startswith("_")],
        "folder_api": [x for x in dir(f.get_root_folder()) if not x.startswith("_")],
    }, indent=2))


if __name__ == "__main__":
    main()
