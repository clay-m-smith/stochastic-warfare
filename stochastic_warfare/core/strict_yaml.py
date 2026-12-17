"""Strict YAML loading helpers for production configuration and catalogs."""

from __future__ import annotations

from collections.abc import Hashable
from typing import Any, TextIO

import yaml


class DuplicateKeyError(ValueError):
    """Raised when a YAML mapping repeats a key."""


class _UniqueKeyLoader(yaml.SafeLoader):
    """Safe loader that rejects duplicate mapping keys before overwrite."""


def _construct_unique_mapping(
    loader: _UniqueKeyLoader,
    node: yaml.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, Hashable):
            raise ValueError(
                f"Unhashable YAML mapping key at {key_node.start_mark}",
            )
        if key in mapping:
            raise DuplicateKeyError(
                f"Duplicate YAML mapping key {key!r} at "
                f"{key_node.start_mark}",
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def load_yaml_unique(stream: str | TextIO) -> Any:
    """Safely parse YAML and reject every duplicate mapping key."""
    return yaml.load(stream, Loader=_UniqueKeyLoader)


class _CampaignInputLoader(_UniqueKeyLoader):
    def construct_document(self, node: yaml.Node) -> Any:
        result = super().construct_document(node)
        if isinstance(node, yaml.MappingNode) and isinstance(result, dict) and "start_time" in result:
            # The safe constructor truncates timestamp fractions. The nodes
            # still contain the exact scalars (including merged keys). Keep
            # them for the alias comparison; don't change shared YAML aliases,
            # unrelated date metadata, or the general-purpose strict loader.
            for key, value in node.value:
                if (isinstance(key, yaml.ScalarNode) and key.value in {"date", "start_time"}
                        and value.tag == "tag:yaml.org,2002:timestamp"):
                    result[key.value] = value.value
        return result


def load_campaign_yaml(stream: str | TextIO) -> Any:
    """Strict campaign YAML with lossless clock alias input."""
    return yaml.load(stream, Loader=_CampaignInputLoader)
