"""Read plain or XSSI-prefixed JSON from a file or curl's stdin."""
import json
import sys
from pathlib import Path


def decode(text):
    text = text.lstrip("\ufeff \t\r\n")
    if text.startswith(")]}'"):
        text = text[4:]
        if text.startswith(","):
            text = text[1:]
    return json.loads(text)


def summarize(data):
    default = data.get("default", {})
    if "rankedList" in default:
        groups = default["rankedList"]
        if len(groups) != 2:
            raise ValueError("Expected Top and Rising groups")
        for name, group in zip(("Top (relative index)", "Rising (growth %)"), groups):
            items = group.get("rankedKeyword", [])
            print(f"{name}: {len(items)} rows")
            for item in items[:5]:
                print(f"  {item['query']}: {item['value']} [{item.get('formattedValue', '')}]")
    elif "timelineData" in default:
        rows = default["timelineData"]
        partial = lambda row: any(row["isPartial"]) if isinstance(row.get("isPartial"), list) else bool(row.get("isPartial", False))
        print(f"Timeline: {len(rows)} rows, {sum(not partial(row) for row in rows)} complete")
        if rows:
            print("First:", rows[0]["formattedTime"], rows[0]["value"])
            print("Last:", rows[-1]["formattedTime"], rows[-1]["value"], "isPartial=", partial(rows[-1]))
        print("Series labels require original request; they are absent from this saved response.")
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    text = Path(sys.argv[1]).read_text(encoding="utf-8-sig") if len(sys.argv) > 1 else sys.stdin.read()
    summarize(decode(text))
