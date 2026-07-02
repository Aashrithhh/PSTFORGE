#!/usr/bin/env python3
"""PSTforge feasibility spike (brief section 0): probe libpff against a real PST.

Usage: python probe_pst.py <path.pst> [outdir]

Prints a JSON capability report to stdout. The stable-id check (A2) is done
two ways: twice within this run (reopen), and across two separate runs by
comparing the printed id_list_sha256.
"""
import hashlib
import json
import re
import sys
from pathlib import Path

import pypff

REPORT = {"capabilities": {}, "notes": [], "api_surface": {}}


def cap(name, status, detail=""):
    REPORT["capabilities"][name] = {"status": status, "detail": str(detail)[:400]}


def walk(folder, path=""):
    name = folder.name or ""
    here = f"{path}/{name}" if name else path
    for i in range(folder.number_of_sub_messages):
        yield here, folder.get_sub_message(i)
    for j in range(folder.number_of_sub_folders):
        yield from walk(folder.get_sub_folder(j), here)


def record_entries(item):
    """Flatten {entry_type: value} from all record sets of an item."""
    out = {}
    for i in range(item.number_of_record_sets):
        rs = item.get_record_set(i)
        for j in range(rs.number_of_entries):
            e = rs.get_entry(j)
            val = None
            for getter in ("get_data_as_string", "get_data_as_integer", "get_data"):
                try:
                    val = getattr(e, getter)()
                    break
                except Exception:
                    continue
            out.setdefault(e.entry_type, val)
    return out


def collect_ids(pst_path):
    f = pypff.file()
    f.open(str(pst_path))
    ids = [(fp, m.identifier) for fp, m in walk(f.get_root_folder())]
    f.close()
    return ids


def main():
    pst = Path(sys.argv[1])
    outdir = Path(sys.argv[2] if len(sys.argv) > 2 else ".")
    outdir.mkdir(parents=True, exist_ok=True)

    # --- A2: intrinsic identifier, stable across two opens ---
    ids1, ids2 = collect_ids(pst), collect_ids(pst)
    stable = ids1 == ids2 and all(i is not None for _, i in ids1)
    cap("stable_intrinsic_identifier", "available" if stable else "MISSING",
        f"{len(ids1)} messages; sample={ids1[:3]}")
    REPORT["id_list_sha256"] = hashlib.sha256(
        json.dumps(ids1, sort_keys=True).encode()).hexdigest()

    f = pypff.file()
    f.open(str(pst))
    msgs = list(walk(f.get_root_folder()))
    cap("folder_path", "available" if msgs and msgs[0][0] else "MISSING",
        f"sample={msgs[0][0] if msgs else None}")

    hdr_hits = {"message-id": 0, "in-reply-to": 0, "references": 0}
    tz_present = tz_absent = 0
    with_att = None
    per_msg_errors = {}
    for fp, m in msgs:
        try:
            h = m.transport_headers or ""
            for k in hdr_hits:
                if re.search(rf"^{k}:", h, re.I | re.M):
                    hdr_hits[k] += 1
        except OSError as exc:
            per_msg_errors.setdefault("transport_headers", []).append(str(exc)[:120])
        try:
            for ts in (m.client_submit_time, m.delivery_time):
                if ts is not None:
                    tz_present += ts.tzinfo is not None
                    tz_absent += ts.tzinfo is None
        except OSError as exc:
            per_msg_errors.setdefault("timestamps", []).append(str(exc)[:120])
        try:
            if with_att is None and m.number_of_attachments > 0:
                with_att = (fp, m)
        except OSError as exc:
            per_msg_errors.setdefault("number_of_attachments", []).append(str(exc)[:120])
    REPORT["per_message_errors"] = {k: {"count": len(v), "sample": v[0]}
                                    for k, v in per_msg_errors.items()}
    n = len(msgs)
    cap("internet_headers", "available" if hdr_hits["message-id"] else "MISSING",
        f"{hdr_hits} of {n} msgs")
    cap("timestamps", "available" if (tz_present + tz_absent) else "MISSING",
        f"tz-aware={tz_present} naive={tz_absent}")

    m0 = msgs[0][1]
    try:
        ents = record_entries(m0)
    except OSError as exc:
        ents = {}
        REPORT["notes"].append(f"record_entries(m0) failed: {str(exc)[:200]}")
    sender_smtp = ents.get(0x5D01) or ents.get(0x0C1F) or ents.get(0x0065)
    cap("sender", "available" if (m0.sender_name or sender_smtp) else "MISSING",
        f"name={m0.sender_name!r} smtp={sender_smtp!r}")
    rec_attrs = [a for a in dir(m0) if "recipient" in a.lower()]
    sub_info = []
    recip_found = None
    for fp, m in msgs:
        try:
            for k in range(m.number_of_sub_items):
                s = m.get_sub_item(k)
                se = record_entries(s)
                names = {hex(t): v for t, v in se.items()
                         if t in (0x3001, 0x39FE, 0x3003, 0x0C15, 0x5FF6)}
                sub_info.append((type(s).__name__, sorted(hex(t) for t in se)[:12]))
                if 0x39FE in se or 0x3003 in se:
                    recip_found = names
                if len(sub_info) >= 4:
                    break
        except OSError as exc:
            sub_info.append(("ERROR", str(exc)[:100]))
        if len(sub_info) >= 4:
            break
    cap("recipients_api",
        "available" if (rec_attrs or recip_found) else "MISSING",
        f"attrs={rec_attrs} sub_item_recipient={recip_found} sub_items={sub_info[:3]}")
    flags = ents.get(0x0E07)
    cap("flags_read", "available" if flags is not None else "MISSING",
        f"PR_MESSAGE_FLAGS={flags!r}")
    named = {hex(t): v for t, v in ents.items() if t >= 0x8000}
    cap("categories_named_props", "available" if named else "unreliable",
        f"named_props={list(named)[:10]}")
    REPORT["entry_types_sample"] = sorted(hex(t) for t in ents)

    if with_att:
        try:
            fp, m = with_att
            a = m.get_attachment(0)
            size = a.get_size()
            data = a.read_buffer(size)
            dest = outdir / "spike_attachment.bin"
            dest.write_bytes(data)
            cap("attachment_bytes", "available" if len(data) == size else "unreliable",
                f"size={size} written={len(data)} sha256={hashlib.sha256(data).hexdigest()[:16]}")
            aid = getattr(a, "identifier", None)
            cap("attachment_identifier", "available" if aid is not None else "MISSING",
                f"identifier={aid!r}")
            sub = [x for x in dir(a) if "item" in x.lower() or "sub" in x.lower()]
            cap("nested_msg_api", "available" if sub else "unreliable", f"attrs={sub}")
            REPORT["api_surface"]["attachment"] = [x for x in dir(a) if not x.startswith("_")]
        except OSError as exc:
            cap("attachment_bytes", "unreliable", f"read failed: {str(exc)[:200]}")
    else:
        cap("attachment_bytes", "unreliable", "no readable message with attachments in this PST")

    REPORT["api_surface"]["message"] = [x for x in dir(m0) if not x.startswith("_")]
    f.close()
    print(json.dumps(REPORT, indent=2, default=str))
    sys.exit(0 if stable else 1)


if __name__ == "__main__":
    main()
