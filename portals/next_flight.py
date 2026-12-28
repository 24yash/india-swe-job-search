"""Read public JSON embedded in Next.js App Router HTML without running scripts."""
import json
import re


CHUNK = re.compile(r'<script\b[^>]*>\s*self\.__next_f\.push\((\[1,.*?\])\)</script>', re.S)


def payload(page):
    return "".join(json.loads(chunk)[1] for chunk in CHUNK.findall(page))


def objects(stream, key):
    marker = re.search(json.dumps(key) + r'\s*:\s*', stream)
    if not marker:
        raise ValueError(f"Missing {key} in the public careers page")
    rows, _ = json.JSONDecoder().raw_decode(stream, marker.end())
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f"{key} is not a list of records")
    return rows



TEXT_ROW = re.compile(rb"([0-9a-f]+):T([0-9a-f]+),")


def text_value(value, stream):
    """Resolve a string or a byte-counted text record from the public payload."""
    if value == "$undefined":
        return ""
    ref = re.fullmatch(r"\$([0-9a-f]+)", value)
    if not ref:
        return value
    data = stream.encode()
    wanted = ref[1].encode()
    pos = 0
    while pos < len(data):
        row = TEXT_ROW.match(data, pos)
        if row:
            end = row.end() + int(row[2], 16)
            if end > len(data):
                raise ValueError("Posting description is truncated")
            if row[1] == wanted:
                return data[row.end():end].decode()
            pos = end
        else:
            newline = data.find(b"\n", pos)
            if newline < 0:
                break
            pos = newline + 1
    raise ValueError("Posting description is missing from the public page")
