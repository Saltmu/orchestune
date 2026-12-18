"""Tests for configuration validation adapters and shared CI command parsing."""

import pytest

from orchestune.config_contracts import ConfigError, retired_model_tier_message
from orchestune.dispatch.config.schema import (
    parse_ci_command,
    validate_toml_config,
)


class TestParseCiCommand:
    def test_parse_valid_string(self):
        assert parse_ci_command("pytest -v --cov") == ["pytest", "-v", "--cov"]

    def test_parse_valid_list(self):
        assert parse_ci_command(["pytest", "-v", "--cov"]) == [
            "pytest",
            "-v",
            "--cov",
        ]

    def test_parse_empty_string_raises(self):
        with pytest.raises(ConfigError, match="must not be empty"):
            parse_ci_command("")
        with pytest.raises(ConfigError, match="must not be empty"):
            parse_ci_command("   ")

    def test_parse_unclosed_quote_raises(self):
        with pytest.raises(ConfigError, match="invalid ci-command"):
            parse_ci_command("pytest 'unclosed quote")

    def test_parse_empty_list_raises(self):
        with pytest.raises(ConfigError, match="must not be empty"):
            parse_ci_command([])

    def test_parse_list_with_empty_or_non_string_element_raises(self):
        with pytest.raises(ConfigError, match="non-empty strings"):
            parse_ci_command(["pytest", ""])
        with pytest.raises(ConfigError, match="non-empty strings"):
            parse_ci_command(["pytest", 123])  # type: ignore

    def test_parse_invalid_type_raises(self):
        with pytest.raises(ConfigError, match="string or list of strings"):
            parse_ci_command(123)  # type: ignore

    @pytest.mark.parametrize(
        "cmd",
        [
            r"C:\tools\ci.bat",
            r".\scripts\ci.bat",
            r".\scripts\ci.sh",
            r"scripts\ci.bat",
            r"..\scripts\ci.bat",
            r"\scripts\ci.bat",
            r"powershell -File .\scripts\local-ci.ps1",
            r"C:\bin\ci.bat -v",
        ],
    )
    def test_parse_windows_path_separator_in_string_raises(self, cmd):
        with pytest.raises(
            ConfigError,
            match=r"ci-command string contains Windows path separators \('\\'\); use forward slashes \('/'\) or an array format",
        ):
            parse_ci_command(cmd)

    def test_parse_windows_path_in_list_is_allowed(self):
        assert parse_ci_command([r"C:\tools\ci.bat", "-v"]) == [
            r"C:\tools\ci.bat",
            "-v",
        ]
        assert parse_ci_command([r".\scripts\ci.bat"]) == [r".\scripts\ci.bat"]

    def test_parse_forward_slashes_and_posix_escapes_allowed(self):
        assert parse_ci_command("./scripts/ci.sh") == ["./scripts/ci.sh"]
        assert parse_ci_command("C:/tools/ci.bat") == ["C:/tools/ci.bat"]
        assert parse_ci_command('pytest "foo bar"') == ["pytest", "foo bar"]
        assert parse_ci_command(r"echo hello\ world") == ["echo", "hello world"]

    def test_parse_quoted_inline_code_preserves_backslashes(self):
        cmd = "python -c 'import pytest; print(\"CI\\n\"); raise SystemExit(pytest.main())'"
        assert parse_ci_command(cmd) == [
            "python",
            "-c",
            'import pytest; print("CI\\n"); raise SystemExit(pytest.main())',
        ]


class TestValidateTomlConfigSharedEnhancements:
    def test_retired_model_tier_message_points_to_execution_profile(self):
        message = retired_model_tier_message()
        assert "model_tier" in message
        assert "execution_profile" in message

    @pytest.mark.parametrize("key", ["model_tiers", "model-tiers"])
    def test_validate_toml_rejects_retired_model_tiers(self, key):
        with pytest.raises(ConfigError) as exc_info:
            validate_toml_config({key: {"strong": {"codex-cli": "old-model"}}})

        message = str(exc_info.value)
        assert key in message
        assert "execution_profiles.<name>.<target>.model" in message
        assert "execution_profile" in message

    def test_validate_toml_ci_command_string_valid(self):
        data = {"ci-command": "pytest -v"}
        validated = validate_toml_config(data)
        assert validated["ci_command"] == "pytest -v"
        assert validated["ci-command"] == "pytest -v"

    def test_validate_toml_ci_command_list_valid(self):
        data = {"ci_command": ["pytest", "-v"]}
        validated = validate_toml_config(data)
        assert validated["ci_command"] == ["pytest", "-v"]

    def test_validate_toml_ci_command_empty_string(self):
        with pytest.raises(ConfigError, match="must not be empty"):
            validate_toml_config({"ci-command": ""})

    def test_validate_toml_ci_command_unclosed_quote(self):
        with pytest.raises(ConfigError, match="invalid ci-command"):
            validate_toml_config({"ci-command": "pytest 'foo"})

    def test_validate_toml_ci_command_empty_list(self):
        with pytest.raises(ConfigError, match="must not be empty"):
            validate_toml_config({"ci-command": []})

    def test_validate_toml_ci_command_empty_element(self):
        with pytest.raises(ConfigError, match="non-empty strings"):
            validate_toml_config({"ci-command": ["pytest", ""]})

    def test_validate_toml_default_execution_profile_alone_valid(self):
        data = {"default_execution_profile": "custom_profile"}
        validated = validate_toml_config(data)
        assert validated["default_execution_profile"] == "custom_profile"

    def test_validate_toml_default_execution_profile_alone_invalid_name(self):
        with pytest.raises(ConfigError, match="invalid execution profile name"):
            validate_toml_config({"default_execution_profile": "-invalid-name"})

    def test_validate_toml_default_execution_profile_hyphen_key_invalid(self):
        with pytest.raises(ConfigError, match="invalid execution profile name"):
            validate_toml_config(
                {"default-execution-profile": "invalid name with space"}
            )


class TestConfigWizardValidationAdapters:
    def test_diagnose_hyphen_only_prohibited_key(self, monkeypatch):
        from orchestune.config_wizard import validation

        monkeypatch.setitem(
            validation.PROHIBITED_TOML_KEYS,
            "future-hyphen-only",
            "setting 'future-hyphen-only' is retired; use the future replacement",
        )

        errors = validation.diagnose_existing_document(
            {"future-hyphen-only": "secret-value"}
        )

        assert errors == [
            "Prohibited key 'future-hyphen-only': setting 'future-hyphen-only' "
            "is retired; use the future replacement"
        ]

    @pytest.mark.parametrize("key", ["model_tiers", "model-tiers"])
    def test_diagnose_retired_model_tiers_with_migration_guidance(self, key):
        from orchestune.config_wizard.validation import diagnose_existing_document

        errors = diagnose_existing_document(
            {key: {"strong": {"codex-cli": "old-model"}}}
        )

        assert any("Prohibited key" in error and key in error for error in errors)
        assert any(
            "execution_profiles.<name>.<target>.model" in error for error in errors
        )

    @pytest.mark.parametrize("key", ["model_tiers", "model-tiers"])
    def test_validate_candidate_rejects_retired_model_tiers(self, key):
        from orchestune.config_wizard.validation import validate_candidate_document

        ok, errors = validate_candidate_document(
            f'[{key}.strong]\ncodex-cli = "old-model"\n'
        )

        assert ok is False
        assert any(
            "execution_profiles.<name>.<target>.model" in error for error in errors
        )

    def test_diagnose_prohibited_key_redacts_value(self):
        from orchestune.config_wizard.validation import diagnose_existing_document

        data = {"routine_token": "super-secret-token", "ci-command": "pytest"}
        errors = diagnose_existing_document(data)
        assert len(errors) == 1
        assert "routine_token" in errors[0]
        assert "super-secret-token" not in errors[0]

    def test_diagnose_unknown_key_redacts_value(self):
        from orchestune.config_wizard.validation import diagnose_existing_document

        data = {"unknown_future_key": "secret-value"}
        errors = diagnose_existing_document(data)
        assert len(errors) == 1
        assert "unknown_future_key" in errors[0]
        assert "secret-value" not in errors[0]

    def test_validate_candidate_document_valid(self):
        from orchestune.config_wizard.validation import validate_candidate_document

        valid_toml = (
            "dispatch-target = 'local'\n"
            "ci-command = 'pytest'\n"
            "max-concurrent = 2\n"
        )
        ok, errors = validate_candidate_document(valid_toml)
        assert ok is True
        assert errors == []

    def test_validate_candidate_document_invalid(self):
        from orchestune.config_wizard.validation import validate_candidate_document

        invalid_toml = "dispatch-target = 'invalid-target'\n" "window-seconds = -10\n"
        ok, errors = validate_candidate_document(invalid_toml)
        assert ok is False
        assert len(errors) >= 1


class TestDispatchProfilesSchemaAndWizard:
    @pytest.mark.parametrize("table_key", ["dispatch_profiles", "dispatch-profiles"])
    def test_validate_toml_accepts_valid_dispatch_profiles(self, table_key):
        data = {
            table_key: {
                "custom-loop": {
                    "integrate-only": True,
                    "loop": True,
                    "max-cycles": 5,
                    "dispatch-target": "local",
                }
            }
        }
        validated = validate_toml_config(data)
        assert "dispatch_profiles" in validated

    def test_validate_toml_preserves_top_level_apply_compatibility(self):
        validated = validate_toml_config({"apply": False})
        assert validated["apply"] is False

    @pytest.mark.parametrize("table_key", ["dispatch_profiles", "dispatch-profiles"])
    def test_validate_toml_rejects_non_table_dispatch_profiles(self, table_key):
        with pytest.raises(ConfigError, match="must be a table"):
            validate_toml_config({table_key: "not-a-table"})

    @pytest.mark.parametrize("apply_val", [True, False])
    def test_validate_toml_rejects_prohibited_apply_in_profile(self, apply_val):
        with pytest.raises(ConfigError, match="prohibited"):
            validate_toml_config(
                {"dispatch_profiles": {"custom": {"apply": apply_val}}}
            )

    def test_validate_toml_rejects_duplicate_dispatch_profiles_tables(self):
        with pytest.raises(ConfigError, match="duplicate"):
            validate_toml_config(
                {
                    "dispatch_profiles": {"a": {"loop": True}},
                    "dispatch-profiles": {"b": {"loop": False}},
                }
            )

    def test_validate_toml_rejects_duplicate_aliased_keys_in_profile(self):
        with pytest.raises(ConfigError, match="duplicate key"):
            validate_toml_config(
                {"dispatch_profiles": {"custom": {"max-cycles": 3, "max_cycles": 5}}}
            )

    def test_diagnose_existing_document_accepts_valid_dispatch_profiles(self):
        from orchestune.config_wizard.validation import diagnose_existing_document

        errors = diagnose_existing_document(
            {
                "dispatch_profiles": {
                    "custom": {"loop": True, "max-cycles": 3, "bell": False}
                }
            }
        )
        assert errors == []

    def test_diagnose_existing_document_rejects_invalid_dispatch_profile(self):
        from orchestune.config_wizard.validation import diagnose_existing_document

        errors = diagnose_existing_document(
            {"dispatch_profiles": {"custom": {"apply": False}}}
        )
        assert len(errors) >= 1
        assert any("prohibited" in err for err in errors)

    def test_validate_candidate_document_accepts_dispatch_profiles(self):
        from orchestune.config_wizard.validation import validate_candidate_document

        ok, errors = validate_candidate_document(
            "[dispatch_profiles.custom]\n"
            "loop = true\n"
            "max-cycles = 4\n"
            'dispatch-target = "local"\n'
        )
        assert ok is True
        assert errors == []

    def test_validate_candidate_document_rejects_invalid_dispatch_profile(self):
        from orchestune.config_wizard.validation import validate_candidate_document

        ok, errors = validate_candidate_document(
            "[dispatch_profiles.custom]\n" "apply = false\n"
        )
        assert ok is False
        assert any("prohibited" in err for err in errors)
