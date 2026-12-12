"""Which model categorises: the local decision model (default) or a model on Bedrock."""

from . import AINotReady
from .bedrock import BedrockClassifier
from .decider import Decider

PROVIDERS = ("local", "bedrock")


def _provider(config) -> str:
    if config.categorizer not in PROVIDERS:
        raise AINotReady(f"BMK_CATEGORIZER must be one of {', '.join(PROVIDERS)}, not {config.categorizer!r}")
    return config.categorizer


def describe(config) -> tuple[str, str]:
    """(provider, model), as recorded on a changeset."""
    return ("bedrock", config.bedrock_model) if _provider(config) == "bedrock" else ("llama.cpp", config.decider_file)


def open_classifier(config):
    """An opened classifier; close() it when done."""
    cls = BedrockClassifier if _provider(config) == "bedrock" else Decider
    return cls(config).__enter__()


def auto_approve_min(config) -> float:
    return config.bedrock_auto_approve_min if _provider(config) == "bedrock" else config.auto_approve_min
