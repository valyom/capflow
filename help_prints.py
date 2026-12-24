
import argparse
import json
import re
from pathlib import Path

from i18n import set_language

GREEN  = "\033[92m"
YELLOW = "\033[93m"
RED    = "\033[91m"
CYAN   = "\033[96m"
BOLD   = "\033[1m"
RESET  = "\033[0m"

ANSI_RE = re.compile(r"\033\[[0-9;]*m")
LEGENDS_FILE = Path(__file__).parent / "cfg" / "legends.json"
LEGEND_COLORS = {
    "green": GREEN,
    "yellow": YELLOW,
    "red": RED,
    "cyan": CYAN,
    "bold": BOLD,
}


def add_common_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the shared language and legend switches to a command-line parser."""
    parser.add_argument(
        "--lang",
        choices=("bg", "en"),
        default=None,
        help="Interface language (bg or en)",
    )
    parser.add_argument(
        "--legend",
        action="store_true",
        help="Show this script's legend and exit",
    )


def handle_common_arguments(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    legend_id: str,
    context: dict[str, str] | None = None,
) -> None:
    """Apply shared CLI options and exit after printing a requested legend."""
    if args.lang:
        set_language(args.lang)
    if args.legend:
        try:
            print_json_legend(legend_id, context=context)
        except (OSError, ValueError, KeyError) as err:
            parser.error(f"Cannot load legend '{legend_id}': {err}")
        parser.exit()


def print_json_legend(legend_id: str, context: dict[str, str] | None = None) -> None:
    """Render a localized legend from the shared JSON file."""
    from i18n import LANGUAGE

    with LEGENDS_FILE.open(encoding="utf-8") as file:
        document = json.load(file)

    legend = document[legend_id][LANGUAGE]
    context = context or {}

    def render_text(value: str) -> str:
        return value.format_map(context) if context else value

    print(f"\n{BOLD}=== {render_text(legend['title'])} ==={RESET}")
    for section in legend.get("sections", []):
        if section.get("title"):
            print(f"\n{BOLD}{render_text(section['title'])}:{RESET}")
        section_type = section.get("type", "list")
        if section_type == "list":
            for item in section.get("items", []):
                color = LEGEND_COLORS.get(item.get("color", ""), "")
                raw_label = render_text(item["label"])
                label = f"{color}{raw_label}{RESET}" if color else raw_label
                print(f"  {pad_ansi(label, section.get('label_width', 24))} : {render_text(item['description'])}")
        elif section_type == "table":
            _print_legend_table(section, render_text)
        else:
            raise ValueError(f"Unsupported legend section type: {section_type}")


def _print_legend_table(section: dict, render_text) -> None:
    columns = section["columns"]
    widths = [column["width"] for column in columns]
    separator = "-" * (sum(widths) + 3 * (len(columns) - 1))

    def get_value(row: dict, source: str) -> str:
        value = row
        for key in source.split("."):
            if not isinstance(value, dict):
                return ""
            value = value.get(key)
        return "" if value is None else str(value)

    def format_row(values: list[str], row_columns: list[dict]) -> str:
        formatted = []
        for value, column in zip(values, row_columns):
            color = LEGEND_COLORS.get(column.get("color", ""), "")
            text = f"{color}{value}{RESET}" if color else value
            formatted.append(pad_ansi(text, column["width"], column.get("align", "<")))
        return " | ".join(formatted)

    print(separator)
    print(format_row([render_text(column["label"]) for column in columns], columns))
    print(separator)
    for row in section.get("rows", []):
        values = [render_text(get_value(row, column["source"])) for column in columns]
        print(format_row(values, columns))
    print(separator)

def pad_ansi(text: str, width: int, align: str = "<") -> str:
    visible_len = len(ANSI_RE.sub("", text))
    pad = max(width - visible_len, 0)
    return f"{text}{' ' * pad}" if align == "<" else f"{' ' * pad}{text}"
