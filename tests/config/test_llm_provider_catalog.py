from __future__ import annotations

from config.llm_auth.provider_catalog import (
    API_KEY_PROVIDER_ENVS,
    PROVIDER_BY_VALUE,
    PROVIDER_SPECS,
)
from integrations.llm_cli.registry import CLI_PROVIDER_REGISTRY
from surfaces.shared.llm_setup.catalog import SUPPORTED_PROVIDERS


def test_provider_catalog_values_are_unique() -> None:
    values = [spec.value for spec in PROVIDER_SPECS]

    assert len(values) == len(set(values))


def test_wizard_provider_options_match_catalog() -> None:
    wizard_values = {provider.value for provider in SUPPORTED_PROVIDERS}

    assert wizard_values == set(PROVIDER_BY_VALUE)


def test_cli_registry_matches_catalog_cli_providers() -> None:
    cli_values = {spec.value for spec in PROVIDER_SPECS if spec.credential_kind == "cli"}

    assert set(CLI_PROVIDER_REGISTRY) == cli_values


def test_straitly_api_key_env_is_a_public_constant() -> None:
    from config.constants import STRAITLY_API_KEY_ENV
    from config.constants.llm import STRAITLY_API_KEY_ENV as leaf_name

    assert STRAITLY_API_KEY_ENV == "STRAITLY_API_KEY"
    assert leaf_name == STRAITLY_API_KEY_ENV
    assert PROVIDER_BY_VALUE["straitly"].api_key_env == STRAITLY_API_KEY_ENV


def test_martllm_api_key_env_is_a_public_constant() -> None:
    from config.constants import MARTLLM_API_KEY_ENV
    from config.constants.llm import MARTLLM_API_KEY_ENV as leaf_name

    assert MARTLLM_API_KEY_ENV == "MARTLLM_API_KEY"
    assert leaf_name == MARTLLM_API_KEY_ENV
    assert PROVIDER_BY_VALUE["martllm"].api_key_env == MARTLLM_API_KEY_ENV


def test_api_key_env_map_contains_only_managed_api_key_providers() -> None:
    expected = {
        spec.value: spec.api_key_env for spec in PROVIDER_SPECS if spec.credential_kind == "api_key"
    }

    assert expected == API_KEY_PROVIDER_ENVS
