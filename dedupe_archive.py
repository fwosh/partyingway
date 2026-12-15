"""
Remove duplicate rows from the Archive tab.

A failed weekly run copies rows across and then can't delete them from the
queue, so the next run copies the same rows again. The fix in sheet.py stops
that happening, but it can't undo copies already made - this does.

The FIRST occurrence of each Source is kept and every later one removed, so
the oldest archived copy survives. Rows with no Source are never touched:
on this sheet those are the four pre-migration rows whose columns are
shifted, and they aren't duplicates of each other.

    python dedupe_archive.py            # list what would go
    python dedupe_archive.py --write    # remove it

Needs GOOGLE_SERVICE_ACCOUNT_JSON and SHEET_ID, same as setup_sheet.py.
"""

import sys
from collections import Counter

import sheet


def main(argv):
    write = "--write" in argv
    svc = sheet.service()

    resp = svc.spreadsheets().get(
        spreadsheetId=sheet.spreadsheet_id(),
        fields="sheets(properties(sheetId,title,gridProperties))").execute()
    tab = next((s["properties"] for s in resp.get("sheets", [])
                if s["properties"]["title"] == sheet.ARCHIVE_TAB), None)
    if tab is None:
        sys.exit(f"No tab named {sheet.ARCHIVE_TAB!r}")
    sid = tab["sheetId"]
    grid = tab["gridProperties"]

    letter = chr(ord("A") + sheet.INDEX["Source"])
    tag_letter = chr(ord("A") + sheet.INDEX["Tag"])
    got = svc.spreadsheets().values().batchGet(
        spreadsheetId=sheet.spreadsheet_id(),
        ranges=[f"{sheet.ARCHIVE_TAB}!{letter}2:{letter}",
                f"{sheet.ARCHIVE_TAB}!{tag_letter}2:{tag_letter}"],
    ).execute().get("valueRanges", [])
    sources = [(r[0] if r else "") for r in (got[0].get("values") or [])]
    tags = [(r[0] if r else "") for r in (got[1].get("values") or [])]

    seen, doomed, blank = set(), [], 0
    for offset, source in enumerate(sources):
        row_number = offset + 2
        source = source.strip()
        if not source:
            blank += 1
            continue
        if source in seen:
            tag = tags[offset] if offset < len(tags) else ""
            doomed.append((row_number, tag or "(untagged)", source))
        else:
            seen.add(source)

    print(f"{len(sources)} row(s) on {sheet.ARCHIVE_TAB!r}: "
          f"{len(seen)} distinct, {len(doomed)} duplicate, "
          f"{blank} with no Source (left alone)")

    if doomed:
        print()
        repeats = Counter(s for _, _, s in doomed)
        for row_number, tag, source in doomed:
            times = repeats[source] + 1
            print(f"  row {row_number:4}  {tag:24} copy {times} of {times}  "
                  f"...{source[-16:]}")

    if not doomed:
        print("nothing to remove")
        return 0
    if not write:
        print("\ndry run - nothing removed. Re-run with --write to apply.")
        return 0

    # Never leave the tab with no rows under the frozen header, and delete
    # bottom-up so earlier deletions don't shift later ones.
    requests = []
    spare = sheet.spare_row_request(svc, sid, len(doomed))
    if spare:
        requests.append(spare)
    requests += [
        {"deleteDimension": {"range": {
            "sheetId": sid, "dimension": "ROWS",
            "startIndex": row_number - 1, "endIndex": row_number}}}
        for row_number, _, _ in sorted(doomed, reverse=True)
    ]
    svc.spreadsheets().batchUpdate(
        spreadsheetId=sheet.spreadsheet_id(),
        body={"requests": requests}).execute()
    print(f"\nremoved {len(doomed)} duplicate row(s); "
          f"{len(seen)} distinct parties remain")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
