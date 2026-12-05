# ruff: noqa: T201 - the probe's one output is the line it prints for its test
"""Run the co-presenter's language owners over a words module of other catalogs.

`python -m tests.presentator.host.support.further_language <words.py> <tag>`
prints, as one JSON object, what the owners decide for `tag`: the offered
language, the prompt for a slide outside the deck, and the start's refusal.
"""

import json
import sys
from importlib import import_module
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType

_WORDS_MODULE = "presentator.contracts.words"


def _install_words(path: Path) -> None:
    module = ModuleType(_WORDS_MODULE)
    sys.modules[_WORDS_MODULE] = module
    SourceFileLoader(_WORDS_MODULE, str(path)).exec_module(module)


def main() -> None:
    """Install the generated words, then ask each owner about the tag."""
    words, tag = Path(sys.argv[1]), sys.argv[2]
    _install_words(words)
    # Each owner is imported only now, so it reads the installed words module.
    prompt_owner = import_module("presentator.application.copresenter_prompt")
    preferences = import_module("presentator.application.preferences")
    contracts = import_module("presentator.contracts.copresenter")
    config = import_module("presentator.host.config")
    environment = import_module("presentator.host.environment")

    offered = preferences.offered_language(tag)
    deck = contracts.DeckText(title="Deck", language=tag, slides=())
    prompt = prompt_owner.user_message(
        contracts.Question(said="?", slide=2, language=offered), deck
    )
    reason, variables = None, None
    try:
        config.load_settings()
    except environment.ConfigurationError as refused:
        reason, variables = str(refused), list(refused.variables)
    print(
        json.dumps(
            {
                "offered": offered,
                "prompt": prompt,
                "refused_reason": reason,
                "refused_variables": variables,
            }
        )
    )


if __name__ == "__main__":
    main()
