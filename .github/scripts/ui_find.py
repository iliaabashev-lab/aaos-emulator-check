"""Двойник: центр первого узла снимка uiautomator, где класс, id, подпись или текст
совпадают с образцом (регулярное выражение без учёта регистра).

Печатает «x y» и выходит с кодом 0. Не нашёл: пишет в stderr, что есть на экране, код 1.
"""

import re
import sys
import xml.etree.ElementTree as ET

path, raw = sys.argv[1], sys.argv[2]
pattern = re.compile(raw, re.IGNORECASE)
seen: list[str] = []
for node in ET.parse(path).getroot().iter("node"):
    words = " ".join(node.get(key, "") for key in ("class", "resource-id", "content-desc", "text"))
    if pattern.search(words):
        x1, y1, x2, y2 = map(int, re.findall(r"\d+", node.get("bounds", "")))
        print((x1 + x2) // 2, (y1 + y2) // 2)
        sys.exit(0)
    if node.get("clickable") == "true" or node.get("class", "").endswith("EditText"):
        seen.append(" ".join(words.split()))
print(f"нет узла /{raw}/; на экране: " + " | ".join(seen[:25]), file=sys.stderr)
sys.exit(1)
