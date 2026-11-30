"""Select original code windows around changed behavior for an audit probe."""

import re
from collections import Counter, defaultdict
from itertools import groupby

from devflow.analysis.context_budget import estimate_tokens

IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]{3,}")
WINDOW_LINES = 16
COMPACT_LINES = 48


def focus_evidence(packets, token_limit, *, preserve_compact=True):
    """Return a bounded subset without changing any original path, line, or text."""
    if estimate_tokens(packets) <= token_limit:
        return packets

    def group_key(packet):
        return packet["path"], packet["source_type"], packet["version"]

    changed, surrounding = set(), set()
    for packet in packets:
        if packet["source_type"] != "diff":
            continue
        for line in packet["lines"]:
            text = line["text"]
            if text.startswith(("+", "-")) and text[1:2] not in {"+", "-"}:
                changed.update(IDENTIFIER.findall(text))
            elif text.startswith((" ", "@@ ")):
                surrounding.update(IDENTIFIER.findall(text))
    related = changed | surrounding
    file_terms = {}
    for packet in packets:
        file_terms.setdefault(group_key(packet), set()).update(
            token for line in packet["lines"] for token in IDENTIFIER.findall(line["text"])
        )
    frequency = Counter(term for terms in file_terms.values() for term in terms & related)
    windows = []
    for index, packet in enumerate(packets):
        lines = packet["lines"]
        for _, run in groupby(enumerate(lines), key=lambda pair: pair[1]["line"] - pair[0]):
            contiguous = [line for _, line in run]
            width = len(contiguous) if len(lines) <= COMPACT_LINES else WINDOW_LINES
            for offset in range(0, len(contiguous), width):
                window = contiguous[offset : offset + width]
                terms = {term for line in window for term in IDENTIFIER.findall(line["text"])}
                reach = sum(
                    (1 if term in changed else 0.5) / frequency[term]
                    for term in sorted(terms & related)
                )
                priority = (
                    2 * (packet["source_type"] == "diff")
                    + 2 * (packet["source_type"] == "file" and len(lines) <= COMPACT_LINES)
                    + min(reach, 4)
                )
                windows.append((-priority, index, window[0]["line"], window))

    remaining = token_limit - estimate_tokens([])
    selected = {}
    covered = set()

    def select(group, limit):
        # Fit both versions of a compact file together when selecting it as a group.
        additions = defaultdict(list)
        keys = set()
        cost = 0
        for _, index, _, window in group:
            packet = packets[index]
            key = group_key(packet)
            lines = []
            for line in window:
                identity = (*key, line["line"], line["text"])
                if identity not in covered and identity not in keys:
                    keys.add(identity)
                    lines.append(line)
            if not lines:
                continue
            cost += estimate_tokens(lines)
            if index not in selected and index not in additions:
                cost += estimate_tokens({**packet, "lines": []}) + 2
            if cost > limit:
                return 0
            additions[index].extend(lines)
        for index, lines in additions.items():
            selected.setdefault(index, []).extend(lines)
        covered.update(keys)
        return cost

    ranked = sorted(windows)
    if preserve_compact:
        # Long diffs cannot consume this allowance before either version of a
        # short original excerpt is included. Release unused tokens to the ranked pass.
        compact = defaultdict(list)
        for item in ranked:
            packet = packets[item[1]]
            if packet["source_type"] == "file" and len(packet["lines"]) <= COMPACT_LINES:
                compact[packet["path"]].append(item)
        groups = sorted(
            compact.values(),
            key=lambda group: len({packets[item[1]]["version"] for item in group}) < 2,
        )
        allowance = min(remaining, token_limit // 3)
        for group in groups:
            cost = select(group, allowance)
            allowance -= cost
            remaining -= cost
    for item in ranked:
        remaining -= select((item,), remaining)

    return [
        {**packet, "lines": sorted(selected[index], key=lambda line: line["line"])}
        for index, packet in enumerate(packets)
        if index in selected
    ]
