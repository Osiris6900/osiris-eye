from osiris_api.provider_bootstrap import provider_readiness


def test_provider_catalog_covers_currently_implemented_market_families():
    result = provider_readiness({})
    classes = {
        asset_class
        for provider in result["providers"]
        for asset_class in provider["supported_asset_classes"]
    }
    assert {"equity", "crypto", "fx", "future", "option", "index"} <= classes
    # Do not advertise these families until a provider adapter actually supports them.
    assert "commodity" not in classes
    assert "fixed_income" not in classes


def test_provider_readiness_reports_missing_environment_names_only():
    result = provider_readiness({
        "OSIRIS_BINANCE_API_KEY": "never-return-this-secret",
        "OSIRIS_BINANCE_API_SECRET": "also-secret",
    })
    provider = next(item for item in result["providers"] if item["provider"] == "binance")
    assert provider["configured"] is True
    assert provider["connectivity_verified"] is False
    assert "never-return-this-secret" not in str(result)
    assert "also-secret" not in str(result)


def test_partial_credentials_do_not_mark_provider_configured():
    result = provider_readiness({"OSIRIS_OANDA_API_TOKEN": "token-value"})
    provider = next(item for item in result["providers"] if item["provider"] == "oanda")
    assert provider["configured"] is False
    assert provider["missing_environment_variables"] == [
        "OSIRIS_OANDA_ENTITLEMENT_REFERENCE", "OSIRIS_VENDOR_ADAPTERS_ENABLED",
    ]


def test_catalog_never_enables_market_data_or_live_execution():
    result = provider_readiness({})
    assert result["connectivity_verified"] is False
    assert result["live_market_data_enabled"] is False
    assert result["live_execution"] is False
    assert all(item["market_data_enabled"] is False for item in result["providers"])


def test_vendor_keys_alone_do_not_imply_onboarding_is_configured():
    result = provider_readiness({"OSIRIS_POLYGON_API_KEY": "fixture-key"})
    provider = next(item for item in result["providers"] if item["provider"] == "polygon")
    assert provider["configured"] is False
    assert provider["missing_environment_variables"] == [
        "OSIRIS_POLYGON_ENTITLEMENT_REFERENCE", "OSIRIS_VENDOR_ADAPTERS_ENABLED",
    ]
    assert provider["supported_asset_classes"] == ["equity"]
    assert "fixture-key" not in str(result)


def test_vendor_readiness_requires_valid_opt_in_even_when_all_other_values_are_present():
    env = {
        "OSIRIS_TWELVEDATA_API_KEY": "fixture-key",
        "OSIRIS_TWELVEDATA_ENTITLEMENT_REFERENCE": "fixture-rights",
        "OSIRIS_VENDOR_ADAPTERS_ENABLED": "false",
    }
    result = provider_readiness(env)
    provider = next(item for item in result["providers"] if item["provider"] == "twelvedata")
    assert provider["configured"] is False
    assert provider["disabled_environment_variables"] == ["OSIRIS_VENDOR_ADAPTERS_ENABLED"]

    result = provider_readiness({**env, "OSIRIS_VENDOR_ADAPTERS_ENABLED": "TRUE"})
    provider = next(item for item in result["providers"] if item["provider"] == "twelvedata")
    assert provider["configured"] is True
    assert provider["missing_environment_variables"] == []
    assert provider["disabled_environment_variables"] == []
    assert provider["connectivity_verified"] is False
    assert provider["market_data_enabled"] is False
    assert "fixture-rights" not in str(result)
