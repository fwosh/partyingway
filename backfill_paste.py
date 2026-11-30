"""
Fill in the Paste column for rows already on the sheet.

setup_sheet.py inserts Paste empty, because it only reshapes the sheet and
never invents cell contents. intake.py fills it for new submissions. This
script covers the rows that were queued before the column existed.

Safe to re-run: Paste is derived entirely from Tag and Address, so a second
pass over an unchanged row writes exactly the same thing. Anything you've
edited by hand is left alone unless you pass --force.

    python backfill_paste.py             # show what it would write
    python backfill_paste.py --write     # actually write it
    python backfill_paste.py --write --force   # overwrite edited cells too
    python backfill_paste.py --write --archive # the Archive tab instead

Needs the same two environment variables as setup_sheet.py:
GOOGLE_SERVICE_ACCOUNT_JSON and SHEET_ID.
"""

import sys

import sheet

if not hasattr(sheet, "rich_text_request"):
    sys.exit(
        "This needs a newer sheet.py than the one next to it.\n"
        "The copy here has set_rich_text but not rich_text_request, which is\n"
        "what lets the whole sheet go up in one call. Replace sheet.py with\n"
        "the latest version and run this again."
    )


def describe(text):
    """The block on one line, so a dry run stays readable."""
    return text.replace("\n", "  │  ") if text else "(nothing to build)"


def main(argv):
    write = "--write" in argv
    force = "--force" in argv
    if "--archive" in argv:
        sheet.TAB = sheet.ARCHIVE_TAB

    svc = sheet.service()
    sid = sheet.tab_id(svc)
    if sid is None:
        sys.exit(f"No tab named {sheet.TAB!r}")

    # Read by the sheet's OWN header rather than sheet.COLUMNS, so this
    # still works while the Address column is on its way out: before the
    # migration it reads Address, after it reads the address back out of
    # Paste, and either way it writes the same block.
    resp = svc.spreadsheets().values().get(
        spreadsheetId=sheet.spreadsheet_id(),
        range=f"{sheet.TAB}!A1:ZZ2000").execute()
    values = resp.get("values") or []
    if not values:
        sys.exit(f"{sheet.TAB!r} is empty")
    header, body = values[0], values[1:]
    at = {name: i for i, name in enumerate(header) if name}
    if "Paste" not in at:
        sys.exit("No Paste column on the sheet yet - run setup_sheet.py first")

    def cell(record, name):
        i = at.get(name)
        return str(record[i]).strip() if i is not None and i < len(record) else ""

    print(f"{len(body)} row(s) on {sheet.TAB!r}"
          f"{'' if 'Address' in at else ' (reading addresses out of Paste)'}\n")

    requests, shown, skipped, unchanged, fixed = [], 0, 0, 0, 0
    for offset, record in enumerate(body):
        row_number = offset + 2
        tag = cell(record, "Tag")
        current = cell(record, "Paste")
        address = cell(record, "Address") or sheet.address_from_block(current)

        if not tag and not address:
            skipped += 1
            continue

        corrected, dc_note = sheet.check_datacenter(address)
        text, link = sheet.calendar_block(tag, corrected)
        if current == text.strip():
            unchanged += 1
            continue

        # A cell matching the block built from the UNCORRECTED address was
        # written by the bot, so replacing it loses nothing. Anything else
        # is somebody's edit and needs --force.
        was_generated = current == sheet.calendar_block(tag, address)[0].strip()
        if current and not was_generated and not force:
            print(f"  row {row_number}: edited by hand, leaving it "
                  f"(--force to replace)")
            skipped += 1
            continue

        shown += 1
        if dc_note:
            fixed += 1
        print(f"  row {row_number}  {tag or '(untagged)'}")
        print(f"    {describe(text)}")
        if dc_note:
            print(f"    datacenter: {dc_note}")
        if link:
            print(f"    link on {text[link[0]:link[1]]!r} -> {link[2]}")
        else:
            print(f"    no tag, so no link")
        requests.append(
            sheet.rich_text_request(row_number, at["Paste"], text, link, sid))

    print()
    parts = [f"{shown} to fill"]
    if fixed:
        parts.append(f"{fixed} with the datacenter corrected")
    if unchanged:
        parts.append(f"{unchanged} already correct")
    if skipped:
        parts.append(f"{skipped} skipped")
    print(", ".join(parts))

    if not requests:
        print("nothing to do")
        return 0
    if not write:
        print("\ndry run - nothing written. Re-run with --write to apply.")
        return 0

    sheet.send(requests, svc)
    print(f"wrote {len(requests)} cell(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
