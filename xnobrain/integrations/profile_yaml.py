"""Safe parsing for profile configuration, without caching mutable user data."""

from typing import Any

import yaml


def load_profile_yaml(text: str) -> Any:
    """Prefer LibYAML for ordinary documents and preserve SafeLoader errors."""
    loader = getattr(yaml, "CSafeLoader", None)
    # LibYAML accepts tabs in some positions where SafeLoader rejects them.
    if loader is not None and "\t" not in text:
        try:
            return yaml.load(text, Loader=loader)
        except yaml.YAMLError:
            # Retry from the same snapshot for differences in scanner syntax.
            pass
    return yaml.safe_load(text)
