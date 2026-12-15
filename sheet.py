"""
Shared access to the review sheet.

The sheet is the only state this pipeline keeps: it's the review queue, the
record of what's been published, and the dedupe key store all at once. That
means no committing JSON back to the repo and no second source of truth to
drift out of sync.
"""

import json
import os
import re

from google.oauth2 import service_account
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
TAB = os.environ.get("SHEET_TAB", "Review queue")
ARCHIVE_TAB = os.environ.get("SHEET_ARCHIVE_TAB", "Archive")

# Column order. The scripts address cells by these names, so if you rearrange
# columns in the sheet, rearrange them here too (and re-run setup_sheet.py).
COLUMNS = [
    "Approve",            # A  checkbox: repost AND put it on the calendar
    "Manually approved",  # B  checkbox: a human already did both, by hand
    "Status",             # C  written back by publish.py
    "Archive",            # D  checkbox: file it away, doing nothing else
    "Tag",                # E
    "Date",               # F  YYYY-MM-DD
    "Start",              # G  HH:MM in the host's own timezone, NOT converted
    "End",                # H  HH:MM, optional
    "Zone",               # I  IANA zone those times are in
    "As written",         # J  the time exactly as the post worded it
    "Paste",              # K  the calendar description, ready to copy
    "Create",             # L  link that opens Calendar with the event filled in
    "Link",               # M  the post being advertised
    "Flyer",              # N  =IMAGE() so the graphic shows in the sheet
    "Check",              # O  blank unless the parser hit a real problem
    "Source",             # P  AT-URI, the dedupe key
    "Queued",             # Q
]
INDEX = {name: i for i, name in enumerate(COLUMNS)}
LAST_COL = chr(ord("A") + len(COLUMNS) - 1)


def service():
    credentials = service_account.Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]), scopes=SCOPES,
    )
    return build("sheets", "v4", credentials=credentials, cache_discovery=False)


def spreadsheet_id():
    return os.environ["SHEET_ID"]


def read_rows(svc=None):
    """Every data row, as dicts, with the 1-based sheet row number attached.

    UNFORMATTED_VALUE keeps checkboxes as real booleans instead of the
    strings a formatted read would give.
    """
    svc = svc or service()
    resp = svc.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id(),
        range=f"{TAB}!A2:{LAST_COL}",
        valueRenderOption="UNFORMATTED_VALUE",
    ).execute()

    rows = []
    for offset, values in enumerate(resp.get("values", [])):
        values = values + [""] * (len(COLUMNS) - len(values))
        row = {name: values[i] for name, i in INDEX.items()}
        row["_row"] = offset + 2  # +1 for the header, +1 for 1-based rows
        rows.append(row)
    return rows


ROW_HEIGHT = int(os.environ.get("FLYER_ROW_HEIGHT", "240"))


def tab_id(svc=None):
    svc = svc or service()
    meta = svc.spreadsheets().get(spreadsheetId=spreadsheet_id()).execute()
    for s in meta.get("sheets", []):
        if s["properties"]["title"] == TAB:
            return s["properties"]["sheetId"]
    return None


def append_row(values, svc=None, sheet_id=None):
    """Put a submission at the TOP of the queue, as row 2.

    Newest-first matters here: rows are tall enough to show a flyer, so with
    newest-last a reviewer would scroll past every event they already
    handled to reach the one that needs them.

    values is a dict keyed by column name. USER_ENTERED so =IMAGE() is
    treated as a formula rather than literal text.
    """
    svc = svc or service()
    ordered = [values.get(name, "") for name in COLUMNS]

    if sheet_id is not None:
        svc.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id(),
            body={"requests": [
                {"insertDimension": {
                    "range": {"sheetId": sheet_id, "dimension": "ROWS",
                              "startIndex": 1, "endIndex": 2},
                    # Take formatting from the row below, not the header.
                    "inheritFromBefore": False,
                }},
                {"updateDimensionProperties": {
                    "range": {"sheetId": sheet_id, "dimension": "ROWS",
                              "startIndex": 1, "endIndex": 2},
                    "properties": {"pixelSize": ROW_HEIGHT},
                    "fields": "pixelSize",
                }},
            ]},
        ).execute()
        svc.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id(),
            range=f"{TAB}!A2:{LAST_COL}2",
            valueInputOption="USER_ENTERED",
            body={"values": [ordered]},
        ).execute()
        return 2

    # Without a sheet id we can't insert, so fall back to appending.
    resp = svc.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id(),
        range=f"{TAB}!A:{LAST_COL}",
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": [ordered]},
    ).execute()
    # "'Review queue'!A47:Q47" -> 47, so the caller can still style the row.
    written = (resp.get("updates") or {}).get("updatedRange", "")
    match = re.search(r"(\d+):", written) or re.search(r"(\d+)$", written)
    return int(match.group(1)) if match else None


def read_sources(svc=None):
    """Every Source ever seen, across the queue AND the archive.

    Dedupe has to span both, or archiving a row would make its mention look
    new again and the whole thing would be re-parsed and re-queued.
    """
    svc = svc or service()
    letter = chr(ord("A") + INDEX["Source"])
    ranges = [f"{TAB}!{letter}2:{letter}", f"{ARCHIVE_TAB}!{letter}2:{letter}"]
    found = set()
    for rng in ranges:
        try:
            resp = svc.spreadsheets().values().get(
                spreadsheetId=spreadsheet_id(), range=rng).execute()
        except Exception:
            continue  # archive tab may not exist yet
        for row in resp.get("values", []):
            if row and row[0]:
                found.add(row[0])
    return found


def archived_sources(svc=None):
    """Sources already on the archive tab."""
    svc = svc or service()
    letter = chr(ord("A") + INDEX["Source"])
    try:
        resp = svc.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id(),
            range=f"{ARCHIVE_TAB}!{letter}2:{letter}").execute()
    except Exception:
        return set()
    return {row[0] for row in resp.get("values", []) if row and row[0]}


def spare_row_request(svc, sheet_id, deleting):
    """A request adding a blank row, when the deletions would empty the tab.

    Sheets refuses to leave a tab with no rows below the frozen header, and
    rejects the WHOLE batch if the last deletion would - which is how a
    perfectly ordinary week (everything handled, nothing outstanding) took
    the archive job down. One throwaway row keeps the delete legal.
    """
    resp = svc.spreadsheets().get(
        spreadsheetId=spreadsheet_id(),
        fields="sheets(properties(sheetId,gridProperties))").execute()
    grid = next((s["properties"]["gridProperties"]
                 for s in resp.get("sheets", [])
                 if s["properties"]["sheetId"] == sheet_id), None)
    if grid is None:
        return None
    spare = grid.get("rowCount", 0) - grid.get("frozenRowCount", 0) - deleting
    if spare > 0:
        return None
    return {"appendDimension": {
        "sheetId": sheet_id, "dimension": "ROWS",
        "length": 1 - spare,
    }}


def move_to_archive(row_numbers, svc=None, sheet_id=None):
    """Move whole rows out of the queue, preserving their =IMAGE() formulas.

    Copy first, delete second: a duplicate can be cleaned up, a row deleted
    before it was copied is gone. Rows already on the archive tab are copied
    again - they're skipped - so a run that copied but failed to delete can
    simply be run again.

    Rows are deleted bottom-up: deleting row 5 first would shift every row
    below it and the later deletions would hit the wrong ones.
    """
    if not row_numbers:
        return 0
    svc = svc or service()
    rows = sorted(set(row_numbers))
    source_at = INDEX["Source"]
    create_at = INDEX["Create"]

    values = []
    for number in rows:
        resp = svc.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id(),
            range=f"{TAB}!A{number}:{LAST_COL}{number}",
            valueRenderOption="FORMULA",  # keep =IMAGE(), don't flatten it
        ).execute()
        got = resp.get("values", [[]])
        row = ((got[0] if got else []) + [""] * len(COLUMNS))[:len(COLUMNS)]
        # The Create formula points at its own row number, so it means
        # nothing once the row moves. Drop it rather than archive a #VALUE!.
        row[create_at] = ""
        values.append(row)

    already = archived_sources(svc)
    fresh = [v for v in values if not v[source_at] or v[source_at] not in already]
    if fresh:
        svc.spreadsheets().values().append(
            spreadsheetId=spreadsheet_id(),
            range=f"{ARCHIVE_TAB}!A:{LAST_COL}",
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": fresh},
        ).execute()
    if len(fresh) < len(values):
        print(f"    ({len(values) - len(fresh)} already in the archive from an "
              f"earlier run, not copied again)")

    if sheet_id is not None:
        requests = []
        spare = spare_row_request(svc, sheet_id, len(rows))
        if spare:
            requests.append(spare)
        requests += [
            {"deleteDimension": {"range": {
                "sheetId": sheet_id, "dimension": "ROWS",
                "startIndex": number - 1, "endIndex": number}}}
            for number in reversed(rows)
        ]
        svc.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id(),
            body={"requests": requests},
        ).execute()
    return len(rows)


def set_cell(row_number, column, value, svc=None):
    svc = svc or service()
    letter = chr(ord("A") + INDEX[column])
    svc.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id(),
        range=f"{TAB}!{letter}{row_number}",
        valueInputOption="USER_ENTERED",
        body={"values": [[value]]},
    ).execute()


def is_ticked(row, column="Approve"):
    value = row.get(column)
    return value is True or str(value).strip().upper() == "TRUE"


# --- datacenters -----------------------------------------------------------
# Every world and the datacenter it sits on, from the official world status
# page. Worlds move between datacenters only when Square Enix reorganises
# them, which has happened roughly twice in a decade, so this is about as
# stable as game data gets - but check it against
# https://na.finalfantasyxiv.com/lodestone/worldstatus/ if a world starts
# reporting as unknown.
#
# World names are unique across every datacenter, which is what makes this
# worth having: given a world, the datacenter is not a guess.
WORLDS_BY_DC = {
    # North America
    "Aether": ["Adamantoise", "Cactuar", "Faerie", "Gilgamesh", "Jenova",
               "Midgardsormr", "Sargatanas", "Siren"],
    "Crystal": ["Balmung", "Brynhildr", "Coeurl", "Diabolos", "Goblin",
                "Malboro", "Mateus", "Zalera"],
    "Dynamis": ["Cuchulainn", "Golem", "Halicarnassus", "Kraken", "Maduin",
                "Marilith", "Rafflesia", "Seraph"],
    "Primal": ["Behemoth", "Excalibur", "Exodus", "Famfrit", "Hyperion",
               "Lamia", "Leviathan", "Ultros"],
    # Europe
    "Chaos": ["Cerberus", "Louisoix", "Moogle", "Omega", "Phantom",
              "Ragnarok", "Sagittarius", "Spriggan"],
    "Light": ["Alpha", "Lich", "Odin", "Phoenix", "Raiden", "Shiva",
              "Twintania", "Zodiark"],
    # Oceania
    "Materia": ["Bismarck", "Ravana", "Sephirot", "Sophia", "Zurvan"],
    # Japan
    "Elemental": ["Aegis", "Atomos", "Carbuncle", "Garuda", "Gungnir",
                  "Kujata", "Tonberry", "Typhon"],
    "Gaia": ["Alexander", "Bahamut", "Durandal", "Fenrir", "Ifrit", "Ridill",
             "Tiamat", "Ultima"],
    "Mana": ["Anima", "Asura", "Chocobo", "Hades", "Ixion", "Masamune",
             "Pandaemonium", "Titan"],
    "Meteor": ["Belias", "Mandragora", "Ramuh", "Shinryu", "Unicorn",
               "Valefor", "Yojimbo", "Zeromus"],
}
DC_FOR_WORLD = {world.upper(): dc
                for dc, worlds in WORLDS_BY_DC.items() for world in worlds}
DATACENTERS = {dc.upper(): dc for dc in WORLDS_BY_DC}


def check_datacenter(address):
    """Correct the datacenter against the world named beside it.

    Addresses are written "Datacenter, World, District, Ward, Plot", and
    fliers get the first field wrong often enough that a human has been
    fixing it by hand. The world decides the answer outright, so this is a
    lookup, not a guess - but it still says what it changed, because a
    silent correction is worse than a wrong one somebody can see.

    Returns (address, note). The note is empty when nothing was wrong.
    """
    text = str(address or "").strip()
    parts = [p.strip() for p in text.split(",")]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return text, ""

    written_dc, world = parts[0], parts[1]
    actual = DC_FOR_WORLD.get(world.upper())
    if actual is None:
        if written_dc.upper() in DATACENTERS:
            return text, f"{world!r} isn't a world we know - check the spelling"
        return text, ""

    if written_dc.upper() == actual.upper():
        return text, ""                       # already right

    parts[0] = actual
    corrected = ", ".join(parts)
    if written_dc.upper() in DATACENTERS:
        note = f"{world} is on {actual}, not {written_dc} - corrected"
    else:
        note = f"datacenter read as {written_dc!r}; {world} is on {actual}"
    return corrected, note


# --- the calendar description ----------------------------------------------
# One builder, used three ways: publish.py sends it to Calendar as HTML, the
# Paste column shows it as text a reviewer can copy, and post_reminders.py
# reads it back off the event an hour before the party. Keeping it in one
# place is what stops those three drifting apart.

LOCATION_PREFIX = "\U0001f3d8️Location: "   # house emoji
TAG_PREFIX = "\U0001f3f7️Tag: "             # label emoji


def hashtag_url(tag):
    """A Bluesky hashtag feed URL. Strips the leading # and anything that
    can't appear in a tag, so a stray character can't break the link."""
    bare = re.sub(r"[^\w]", "", str(tag or "").strip().lstrip("#"))
    return f"https://bsky.app/hashtag/{bare}" if bare else ""


def calendar_block(tag, address):
    """The description as plain text, plus where the tag sits inside it.

    Returns (text, link) where link is (start, end, url) for the #tag run,
    or None. The offsets are what let the Paste cell carry a real hyperlink
    on just the tag rather than on the whole cell.
    """
    tag, address = str(tag or "").strip(), str(address or "").strip()
    lines, link = [], None
    if address:
        lines.append(LOCATION_PREFIX + address)
    if tag:
        # Offset of the tag within the finished string, so the caller can
        # hang a link on exactly those characters.
        before = sum(len(line) + 1 for line in lines) + len(TAG_PREFIX)
        lines.append(TAG_PREFIX + tag)
        url = hashtag_url(tag)
        if url:
            link = (before, before + len(tag), url)
    return "\n".join(lines), link


def address_from_block(text):
    """Pull the address back out of a Paste cell.

    Paste is the only place the address lives now, so anything that needs it
    on its own - the datacenter check, a rebuilt block - reads it from here.
    """
    for line in str(text or "").splitlines():
        if line.startswith(LOCATION_PREFIX):
            return line[len(LOCATION_PREFIX):].strip()
    return ""


def link_tag_in(text, tag):
    """Wrap the #tag inside an existing block in an anchor, for Calendar.

    Works on the Paste cell as it stands rather than rebuilding from parts,
    so a reviewer who fixes a wrong address in the sheet gets their fix on
    the calendar. post_reminders.py strips this markup back to a plain #tag,
    which its own facet logic then makes tappable in the reminder post.
    """
    text, tag = str(text or ""), str(tag or "").strip()
    url = hashtag_url(tag)
    if not tag or not url or tag not in text:
        return text
    return text.replace(tag, f'<a href="{url}">{tag}</a>', 1)


def calendar_html(tag, address):
    """The block built from parts, with the tag as an anchor."""
    text, _ = calendar_block(tag, address)
    return link_tag_in(text, tag)


def rich_text_request(row_number, column, text, link, sheet_id):
    """One updateCells request for a cell with a hyperlink on part of itself.

    The values API can't express this - a HYPERLINK() formula would link the
    whole cell, and we only want the #tag live - so it goes through
    updateCells with textFormatRuns instead. A run with an empty format
    closes the preceding one, which is why there can be three.

    Returned rather than sent so a backfill can batch hundreds of rows into
    one call instead of one call per row.

    column may be a name or a raw 0-based index. The index matters during a
    migration: while a column is still on its way out, the sheet's real
    layout and COLUMNS disagree, and writing by name would land a cell one
    column off and overwrite its neighbour.
    """
    column_index = column if isinstance(column, int) else INDEX[column]
    def utf16(index):
        """Sheets counts run offsets in UTF-16 code units, Python in
        characters. The house and label emoji each take one unit more in
        UTF-16, so without this the link lands two characters early and
        underlines "g: #Ourple" instead of the tag."""
        return len(text[:index].encode("utf-16-le")) // 2

    runs = []
    if link:
        start, end, url = link
        if start:
            runs.append({"startIndex": 0, "format": {}})
        runs.append({"startIndex": utf16(start), "format": {"link": {"uri": url}}})
        if end < len(text):
            runs.append({"startIndex": utf16(end), "format": {}})

    return {"updateCells": {
        "range": {"sheetId": sheet_id,
                  "startRowIndex": row_number - 1, "endRowIndex": row_number,
                  "startColumnIndex": column_index,
                  "endColumnIndex": column_index + 1},
        "rows": [{"values": [{
            "userEnteredValue": {"stringValue": text},
            "textFormatRuns": runs,
        }]}],
        "fields": "userEnteredValue,textFormatRuns",
    }}


def send(requests, svc=None, chunk=100):
    """Push updateCells-style requests, in batches small enough to be safe."""
    svc = svc or service()
    for i in range(0, len(requests), chunk):
        svc.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id(),
            body={"requests": requests[i:i + chunk]},
        ).execute()


# --- the "Create" link ------------------------------------------------------
# Google Calendar takes a pre-filled event composer via a template URL. The
# reviewer clicks, checks what Calendar shows them, and presses Save - so the
# event is still made by a human, but without retyping anything.
#
# Deliberately a FORMULA rather than a URL computed in Python: it reads the
# row's own cells, so fixing a wrong Zone or Start in the sheet rebuilds the
# link. A URL written once at intake would quietly keep offering the old time.
#
# The timezone goes in ctz with LOCAL times. Supplying UTC timestamps AND ctz
# is the documented way to get this wrong.
CALENDAR_TEMPLATE = "https://calendar.google.com/calendar/render?action=TEMPLATE"


SRC_RE = re.compile(r'&src="&ENCODEURL\("([^"]+)"\)')


def calendar_id(svc=None):
    """Which calendar the Create links should open on.

    Environment first, then whatever the Create formulas already on the sheet
    are using. The fallback matters because the id is baked into each cell
    when it's written: anyone re-running setup_sheet.py without CALENDAR_ID
    set would otherwise rewrite every link to open on their own calendar,
    and nothing would look wrong until an event went missing.

    Reviewers need none of this. They click a finished cell.
    """
    from_env = os.environ.get("CALENDAR_ID", "").strip()
    if from_env:
        return from_env
    try:
        svc = svc or service()
        letter = chr(ord("A") + INDEX["Create"])
        resp = svc.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id(),
            range=f"{TAB}!{letter}2:{letter}200",
            valueRenderOption="FORMULA").execute()
        for row in (resp.get("values") or []):
            found = SRC_RE.search(str(row[0] if row else ""))
            if found:
                return found.group(1)
    except Exception:
        pass            # no sheet, no column, no permission - caller decides
    return ""


def create_link_formula(row_number, calendar_id=""):
    """The Create cell's formula for one row.

    Blank unless the row has a date, a start and a zone, because a composer
    pre-filled with a guessed time is worse than no link: the reviewer would
    have no reason to doubt it.
    """
    r = row_number

    def ref(name):
        return f"${chr(ord('A') + INDEX[name])}{r}"

    date, start, end = ref("Date"), ref("Start"), ref("End")
    zone, paste, link, tag = ref("Zone"), ref("Paste"), ref("Link"), ref("Tag")

    # End time: given, else three hours. Adding to the date serial means an
    # evening party running past midnight rolls onto the next day by itself.
    end_dt = f'{date}+IF({end}="",{start}+3/24,IF({end}>{start},{end},{end}+1))'
    # "America/New_York (ET)" -> "America/New_York"
    ctz = f'IFERROR(LEFT({zone},FIND(" (",{zone})-1),{zone}&"")'
    # Same anchor Approve writes, so both routes produce the same event.
    anchor = (f'SUBSTITUTE({paste},{tag},'
              f'"<a href=""https://bsky.app/hashtag/"&MID({tag},2,99)&""">"'
              f'&{tag}&"</a>")')
    details = f'IF({tag}="",{paste}&"",{anchor})'

    src = f'&"&src="&ENCODEURL("{calendar_id}")' if calendar_id else ""

    return (
        f'=IF(OR({date}="",{start}="",{zone}=""),"",HYPERLINK('
        f'LET(s,{date}+{start},e,{end_dt},'
        f'"{CALENDAR_TEMPLATE}"'
        f'&"&text="&ENCODEURL({tag}&"")'
        f'&"&dates="&TEXT(s,"yyyymmdd")&"T"&TEXT(s,"hhmmss")'
        f'&"/"&TEXT(e,"yyyymmdd")&"T"&TEXT(e,"hhmmss")'
        f'&"&ctz="&ENCODEURL({ctz})'
        f'&"&details="&ENCODEURL({details})'
        f'&"&location="&ENCODEURL({link}&"")'
        f'{src}'
        f'),"Create event"))'
    )


def set_rich_text(row_number, column, text, link, svc=None, sheet_id=None):
    """Write a single cell with a partial hyperlink."""
    svc = svc or service()
    sheet_id = sheet_id if sheet_id is not None else tab_id(svc)
    send([rich_text_request(row_number, column, text, link, sheet_id)], svc)


# --- timezones -------------------------------------------------------------
# Reviewers shouldn't have to type "America/Los_Angeles". The sheet shows a
# short label; everything resolves to a proper Area/Location zone, which is
# what actually tracks daylight saving. The bare tzdata abbreviations (EST,
# PST) are deliberately NOT used as zones: they are fixed offsets that ignore
# DST, so an event in July would land an hour out.
# Deliberately short: the zones FFXIV art parties actually happen in, not
# the full tzdata list. The label carries both forms so a reviewer can scan
# for the abbreviation they know while the sheet stores something precise.
ZONE_LABELS = [                       # (label, IANA) - dropdown order
    ("America/Los_Angeles (PT)", "America/Los_Angeles"),
    ("America/Denver (MT)", "America/Denver"),
    ("America/Chicago (CT)", "America/Chicago"),
    ("America/New_York (ET)", "America/New_York"),
    ("America/Anchorage (AKT)", "America/Anchorage"),
    ("Pacific/Honolulu (HT)", "Pacific/Honolulu"),
    ("Europe/London (GMT/BST)", "Europe/London"),
    ("Europe/Paris (CET)", "Europe/Paris"),
    ("Asia/Tokyo (JST)", "Asia/Tokyo"),
    ("Australia/Sydney (AET)", "Australia/Sydney"),
]
LABEL_FOR_ZONE = {iana: label for label, iana in ZONE_LABELS}

# FFXIV Server Time is UTC. The sheet no longer offers UTC as a choice, so
# intake converts ST times into this zone instead. Named rather than
# inlined because getting the pair wrong is a silent one-hour error.
SERVER_TIME = "UTC"
SERVER_TIME_AS = "Europe/London"

# Everything a host or reviewer might plausibly write, folded to one zone.
ZONE_ALIASES = {}
for _label, _iana in ZONE_LABELS:
    ZONE_ALIASES[_label.upper()] = _iana
    ZONE_ALIASES[_iana.upper()] = _iana
ZONE_ALIASES.update({
    "PT": "America/Los_Angeles", "PST": "America/Los_Angeles",
    "PDT": "America/Los_Angeles", "PACIFIC": "America/Los_Angeles",
    "MT": "America/Denver", "MST": "America/Denver",
    "MDT": "America/Denver", "MOUNTAIN": "America/Denver",
    "CT": "America/Chicago", "CST": "America/Chicago",
    "CDT": "America/Chicago", "CENTRAL": "America/Chicago",
    "ET": "America/New_York", "EST": "America/New_York",
    "EDT": "America/New_York", "EASTERN": "America/New_York",
    "AKT": "America/Anchorage", "AKST": "America/Anchorage",
    "AKDT": "America/Anchorage",
    "HT": "Pacific/Honolulu", "HST": "Pacific/Honolulu",
    # No UTC in the sheet, by request: a feed consumer that renders a UTC
    # event without converting shows EU readers the wrong hour all summer,
    # and two near-identical zones in one dropdown invited mis-picks.
    # Everything UTC-ish therefore lands on Europe/London. Server Time is
    # still genuinely UTC, so intake.py SHIFTS the clock time when it folds
    # an ST party into London - see server_time_to_london() there. Relabel
    # without shifting and ST parties run an hour early from April to
    # October.
    "ST": "Europe/London", "SERVER TIME": "Europe/London",
    "SERVERTIME": "Europe/London",
    "UTC": "Europe/London", "ZULU": "Europe/London",
    "GMT": "Europe/London", "BST": "Europe/London", "JST": "Asia/Tokyo",
    "CET": "Europe/Paris", "CEST": "Europe/Paris",
    "AEST": "Australia/Sydney", "AEDT": "Australia/Sydney",
})


def zone_label(iana):
    """The short form to show in the sheet, falling back to the full name."""
    return LABEL_FOR_ZONE.get((iana or "").strip(), (iana or "").strip())


def resolve_zone(value):
    """A sheet cell -> an IANA zone name, or None if it means nothing.

    Accepts the dropdown's full label ("America/New_York (ET)"), either half
    of it on its own, and the shorthand a host might type ("EST", "Server
    Time"). The abbreviations resolve to Area/Location zones rather than
    being used as zones themselves, since the bare tzdata ones are fixed
    offsets that ignore daylight saving.
    """
    text = str(value or "").strip()
    if not text:
        return None

    candidates = [text]
    if "(" in text:
        candidates.append(text.split("(", 1)[0].strip())          # before the paren
        candidates.append(text.split("(", 1)[1].rstrip(") ").strip())  # inside it
    for candidate in candidates:
        if not candidate:
            continue
        hit = ZONE_ALIASES.get(candidate.upper())
        if hit:
            return hit
    for candidate in candidates:
        if "/" in candidate:
            return candidate
    return None
