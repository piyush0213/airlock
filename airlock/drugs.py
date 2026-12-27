"""Turn a drug label into its generic name, such as `metformin`.

Known RxNorm codes use reference/drug_names.csv. Unknown codes fall back to reading the label.
"""

import re

SALTS = set(
    "hydrochloride hydrobromide hydrocholoride sodium potassium sulfate acetate maleate "
    "bitartrate tartrate succinate monohydrate propionate phosphate citrate mesylate "
    "fumarate besylate anhydrous".split()
)
# Here the metal or salt is the drug itself, so the name stays whole.
KEEP_WHOLE = ("ferrous", "calcium", "sodium", "potassium", "magnesium", "zinc", "lithium")
PREFIX = re.compile(
    r"^(?:NDA\d+|Abuse-Deterrent|\d+(?:\.\d+)?\s*(?:HR|ML|ACTUAT))\s+", re.IGNORECASE
)


def name_from_label(label: str) -> str:
    """'24 HR Metformin hydrochloride 500 MG ... Tablet' -> 'metformin'"""
    text = re.sub(r"\[.*?\]", " ", label)
    names = []
    for part in re.split(r"\s+/\s+", text):
        part = part.strip()
        while PREFIX.match(part):
            part = PREFIX.sub("", part)
        part = re.split(r"\s+\d", part)[0].lower()
        words = part.split()
        if words and not words[0].startswith(KEEP_WHOLE):
            words = [w for w in words if w not in SALTS] or words
        if words:
            names.append(" ".join(words))
    return " / ".join(sorted(set(names))) or "unknown"


def resolve(label: str, known: tuple[str, str] | None) -> tuple[str, str]:
    """Return (generic name, how we decided) for one label.

    `known` is (reference label, reference generic name) for the row's code, if we have one.
    The code normally wins. If the label plainly names some other drug, the label wins and
    the row is flagged, because the label is what the prescriber read.
    """
    if known is None:
        return name_from_label(label), "read_from_label"
    known_label, known_name = known
    if label.lower() != known_label.lower():
        first_words = [name.split()[0].rstrip(",") for name in known_name.split(" / ")]
        if not any(word in label.lower() for word in first_words):
            return name_from_label(label), "code_label_conflict"
    return known_name, "reference"
