"""Shared display language support for the command-line reports.

Set ``TR212_LANG`` to ``bg`` or ``en`` or pass ``--lang bg|en`` to a script.
"""

import os

LANGUAGE = os.environ.get("TR212_LANG", "bg").lower()


def set_language(language: str) -> None:
    global LANGUAGE
    normalized = language.lower()
    if normalized not in {"bg", "en"}:
        raise ValueError("Language must be 'bg' or 'en'.")
    LANGUAGE = normalized


def tr(bulgarian: str, english: str) -> str:
    return english if LANGUAGE == "en" else bulgarian


def configure_from_argv(argv: list[str]) -> None:
    """Read and remove the shared --lang option before a script parses args."""
    for index, arg in enumerate(argv[:]):
        if arg == "--lang":
            if index + 1 >= len(argv):
                raise ValueError("--lang requires 'bg' or 'en'.")
            set_language(argv[index + 1])
            del argv[index:index + 2]
            return
        if arg.startswith("--lang="):
            set_language(arg.split("=", 1)[1])
            del argv[index]
            return
