"""Read public JSON embedded in Next.js App Router HTML without running scripts."""
import json
import re


CHUNK = re.compile(r'<script>self\.__next_f\.push\((\[1,.*?\])\)</script>', re.S)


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


def text_value(value, stream):
    """Resolve a string or a byte-counted text record from the public payload."""
    ref = re.fullmatch(r"\$([0-9a-f]+)", value)
    if not ref:
        return value
    data = stream.encode()
    marker = re.search(re.escape(ref[1].encode()) + rb":T([0-9a-f]+),", data)
    if not marker:
        raise ValueError("Posting description is missing from the public page")
    end = marker.end() + int(marker[1], 16)
    if end > len(data):
        raise ValueError("Posting description is truncated")
    return data[marker.end():end].decode()
