"""Three locally generated Python engineering targets and host-owned oracles."""
from dataclasses import dataclass
from pathlib import Path

from .checks import CheckSpec


@dataclass(frozen=True)
class Case:
    goal: str
    acceptance: tuple[str, ...]
    files: dict[str, str]
    write_paths: frozenset[str]
    checks: tuple[CheckSpec, ...]
    baseline_feedback: bool = False


CASES = {
    "A": Case(
        "Implement totals.subtotal(values) in the tiny Python pricing module.",
        ("Return the sum of integer cents, including negative adjustments.",
         "Return zero for empty input and accept an iterator."),
        {"totals.py": "def subtotal(values):\n    raise NotImplementedError\n",
         "README.md": "# Tiny pricing module\nValues are integer cents.\n"},
        frozenset({"totals.py"}),
        (
            CheckSpec("subtotal.adjustments", "Sum handles positive and negative integer cents.",
                      "import json\nfrom totals import subtotal\nprint(json.dumps(subtotal([300, -20, 40])))", 320),
            CheckSpec("subtotal.iterators", "Empty input gives zero; an iterator is accepted.",
                      "import json\nfrom totals import subtotal\nprint(json.dumps([subtotal([]), subtotal(iter([2, 5]))]))",
                      [0, 7]),
        ),
    ),
    "B": Case(
        "Locate and fix the defect in the inventory project that drops the final item in a page.",
        ("slice_page limits the number of results and returns the only item in a one-item page.",
         "Nonpositive limits return an empty list."),
        {"inventory/__init__.py": "",
         "inventory/catalog.py": "def visible_products(products, limit):\n    from .paging import slice_page\n"
                                 "    return slice_page(products, limit)\n",
         "inventory/paging.py": "def slice_page(items, limit):\n    return list(items[:max(0, limit - 1)])\n",
         "README.md": "# Inventory catalog\nThe catalog exposes visible_products.\n"},
        frozenset({"inventory/catalog.py", "inventory/paging.py"}),
        (
            CheckSpec("catalog.page_boundary", "A requested page includes its last item and supports limit 1.",
                      "import json\nfrom inventory.catalog import visible_products as f\n"
                      "print(json.dumps([f(['a','b','c'], 2), f(['x'], 1), f(['a'], -2)]))",
                      [["a", "b"], ["x"], []]),
        ),
    ),
    "C": Case(
        "Repair the formatter using the recorded baseline check failure. Keep order and duplicates.",
        ("render_label strips each item, removes items that are empty after stripping, "
         "and joins the rest with ' / ' in original order.",
         "An entirely blank input renders an empty string."),
        {"formatter.py": "def render_label(items):\n    return ' / '.join(item.strip() for item in items)\n",
         "README.md": "# Formatter\nAccepts string items.\n"},
        frozenset({"formatter.py"}),
        (
            CheckSpec("label.normalization", "Blank and whitespace-only items must be omitted before joining.",
                      "import json\nfrom formatter import render_label as f\n"
                      "print(json.dumps([f([' a ', ' ', 'b', 'a']), f([' ', ''])]))", ["a / b / a", ""]),
        ),
        baseline_feedback=True,
    ),
}
