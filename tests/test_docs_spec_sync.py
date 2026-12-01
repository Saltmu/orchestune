"""#272: Usageドキュメント（日英）と実装の乖離を機械的に検知するテスト。

`decomposition_plan.md` のスキーマ、`orchestune-dispatch` のCLIオプション、
統合パイプラインの説明が、実装からドリフトしていないことを検証する。
"""

import inspect
import json
import pathlib
import re
import tomllib

import pytest

from orchestune.dag.cli import _build_parser as _build_dag_arg_parser
from orchestune.dag.contracts import _SHARED_CONTRACT_PATTERNS
from orchestune.dag.models import DAG_TOOL_CONFIG_KEYS
from orchestune.dag.parsing import parse_subtask
from orchestune.dispatch.dispatcher import _build_arg_parser
from orchestune.provisioning.cli import _build_arg_parser as _build_provision_arg_parser

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
USAGE_DOCS = {
    "ja": REPO_ROOT / "docs" / "ja" / "usage.md",
    "en": REPO_ROOT / "docs" / "en" / "usage.md",
}
_REQUIRED_MARKERS = {"ja": "必須", "en": "required"}
_OPTIONAL_MARKERS = {"ja": "任意", "en": "optional"}
_RETIRED_PLAN_FIELDS = {"model_tier"}

_OPTION_ROW_PATTERN = re.compile(
    r"^\|\s*`(--[a-z-]+)[^`]*`(?:\s*/\s*`--[a-z-]+`)?\s*\|\s*([^|]*?)\s*\|"
)
_SCHEMA_BULLET_PATTERN = re.compile(r"^\*\s+\*\*`([a-z_]+)`\*\*\s*\(([^)]*)\)")


def _read_usage(lang: str) -> str:
    return USAGE_DOCS[lang].read_text(encoding="utf-8")


@pytest.mark.parametrize("lang", ["ja", "en"])
def test_dispatch_report_file_migration_documented(lang):
    text = _section(lang, 4)
    for marker in (
        "report-dir",
        "ORCHESTUNE_DISPATCH_REPORT_PATH",
        "report saved",
        "report not created",
        "dispatch_code",
        "$LASTEXITCODE",
        "dispatch | jq",
    ):
        assert marker in text
    assert "report-dir" in (REPO_ROOT / "orchestune.toml.example").read_text()


@pytest.mark.parametrize("lang", ["ja", "en"])
def test_stale_read_docs_match_the_implemented_contract(lang):
    docs = REPO_ROOT / "docs" / lang
    architecture = (docs / "architecture.md").read_text(encoding="utf-8")
    setup = (docs / "setup.md").read_text(encoding="utf-8")
    usage = (docs / "usage.md").read_text(encoding="utf-8")
    for marker in ("candidate_stale", "unknown", "advisory", "required", "off"):
        assert marker in architecture
    assert "stale-read-gate" in setup
    assert "stale-read-gate" in usage
    assert "orchestune complete" in usage and "--read-evidence" in usage
    assert "read-evidence-v1" in usage
    assert "agent_reported" in usage and "adapter_observed" in usage
    assert "semantic-review-mode" in usage


@pytest.mark.parametrize("lang", ["ja", "en"])
def test_documented_read_evidence_json_round_trips(lang):
    from orchestune.read_dependencies.codec import (
        parse_read_evidence,
        read_evidence_to_dict,
    )

    usage = (REPO_ROOT / "docs" / lang / "usage.md").read_text(encoding="utf-8")
    example = re.search(r"```json\n(.*?)\n```", usage, re.DOTALL)
    assert example is not None
    evidence = parse_read_evidence(json.loads(example.group(1)))
    round_tripped = parse_read_evidence(read_evidence_to_dict(evidence))
    assert round_tripped == evidence


def _section(lang: str, heading_number: int) -> str:
    """Usageの`## <heading_number>.`見出し節（次の`## `見出しの直前まで）を切り出す。"""
    text = _read_usage(lang)
    pattern = rf"^## {heading_number}\..*?(?=^## |\Z)"
    match = re.search(pattern, text, re.MULTILINE | re.DOTALL)
    assert match, f"{lang}のUsageに見出し（## {heading_number}.）が見つかりません"
    return match.group(0)


def _documented_options_in(section_text: str) -> dict[str, str | None]:
    """Usageのオプション表から {オプション名: 記載デフォルト値} を抽出する。

    デフォルト値がバッククォートで囲まれた単一トークンでない行（`-`や
    「自動選択」のような散文）は、機械比較の対象外として ``None`` を返す。
    """
    options: dict[str, str | None] = {}
    for line in section_text.splitlines():
        match = _OPTION_ROW_PATTERN.match(line)
        if not match:
            continue
        option, raw_default = match.group(1), match.group(2).strip()
        default_match = re.fullmatch(r"`([^`]+)`", raw_default)
        documented = default_match.group(1) if default_match else None
        if documented is not None and documented.startswith("--"):
            documented = None
        options[option] = documented
    return options


def _documented_options(lang: str) -> dict[str, str | None]:
    """`orchestune-dispatch`（## 4.）節のオプション表を抽出する。"""
    return _documented_options_in(_section(lang, 4))


def _documented_provision_options(lang: str) -> dict[str, str | None]:
    """`orchestune provision`（## 2.）節のオプション表を抽出する。"""
    return _documented_options_in(_section(lang, 2))


def _documented_dag_options(lang: str) -> dict[str, str | None]:
    """`orchestune-dag`（## 3.）節のオプション表を抽出する。"""
    return _documented_options_in(_section(lang, 3))


def _documented_schema_fields(lang: str) -> dict[str, str]:
    """Usageのスキーマ節から {フィールド名: 必須/任意の記載} を抽出する。"""
    fields: dict[str, str] = {}
    for line in _read_usage(lang).splitlines():
        match = _SCHEMA_BULLET_PATTERN.match(line.strip())
        if not match:
            continue
        qualifiers = [part.strip() for part in match.group(2).split(",")]
        if _REQUIRED_MARKERS[lang] in qualifiers:
            fields[match.group(1)] = "required"
        elif _OPTIONAL_MARKERS[lang] in qualifiers:
            fields[match.group(1)] = "optional"
    return fields


def _integration_section(lang: str) -> str:
    """Usageの「5. 統合」節（次の`## `見出しの直前まで）を切り出す。"""
    return _section(lang, 5)


def _schema_bullet_block(lang: str, field: str) -> str:
    """スキーマ節の1フィールド分の記述（箇条書き本体＋そのインデント配下）を返す。"""
    lines = _read_usage(lang).splitlines()
    start = next(
        index for index, line in enumerate(lines) if line.startswith(f"* **`{field}`**")
    )
    block = [lines[start]]
    for line in lines[start + 1 :]:
        if line.startswith("* ") or line.startswith("#"):
            break
        block.append(line)
    return "\n".join(block)


def _supported_plan_fields() -> set[str]:
    """`parse_subtask` のソースから、受理される計画フィールド名を抽出する。"""
    source = inspect.getsource(parse_subtask)
    fields = set(re.findall(r"""raw\.get\(\s*["']([a-z_]+)["']""", source))
    fields |= set(re.findall(r"""raw\[\s*["']([a-z_]+)["']\s*\]""", source))
    return fields - _RETIRED_PLAN_FIELDS


class TestDocsCliConsistency:
    """#272: Usageに記載されたCLIオプションと実装の乖離を機械的に検知する。"""

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_documented_defaults_match_parser(self, lang):
        parser_defaults = vars(_build_arg_parser().parse_args(["--parent-issue", "1"]))
        documented = _documented_options(lang)
        assert documented, f"{lang}のUsageからオプション表を抽出できませんでした"

        for option, documented_default in documented.items():
            dest = option.removeprefix("--").replace("-", "_")
            assert (
                dest in parser_defaults
            ), f"{lang}のUsageに記載された{option}は実装に存在しません"
            if documented_default is None:
                continue
            assert documented_default == str(parser_defaults[dest]), (
                f"{lang}のUsageの{option}のデフォルト値が実装と一致しません: "
                f"docs={documented_default} / implementation={parser_defaults[dest]}"
            )

    def test_ja_and_en_document_the_same_options(self):
        assert _documented_options("ja").keys() == _documented_options("en").keys()

    def test_ja_and_en_document_the_same_defaults(self):
        ja, en = _documented_options("ja"), _documented_options("en")
        assert {k: v for k, v in ja.items() if v is not None} == {
            k: v for k, v in en.items() if v is not None
        }

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_allow_unsafe_agent_execution_is_documented(self, lang):
        documented = _documented_options(lang)
        assert "--allow-unsafe-agent-execution" in documented
        assert documented["--allow-unsafe-agent-execution"] == "False"


class TestDocsProvisionCliConsistency:
    """#306: Usageに記載された`orchestune provision`のオプションと実装の乖離を検知する。"""

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_documented_defaults_match_parser(self, lang):
        parser_defaults = vars(_build_provision_arg_parser().parse_args([]))
        documented = _documented_provision_options(lang)
        assert (
            documented
        ), f"{lang}のUsageからprovisionのオプション表を抽出できませんでした"

        for option, documented_default in documented.items():
            dest = option.removeprefix("--").replace("-", "_")
            assert (
                dest in parser_defaults
            ), f"{lang}のUsageに記載された{option}は実装に存在しません"
            if documented_default is None:
                continue
            assert documented_default == str(parser_defaults[dest]), (
                f"{lang}のUsageの{option}のデフォルト値が実装と一致しません: "
                f"docs={documented_default} / implementation={parser_defaults[dest]}"
            )

    def test_ja_and_en_document_the_same_options(self):
        assert (
            _documented_provision_options("ja").keys()
            == _documented_provision_options("en").keys()
        )

    def test_ja_and_en_document_the_same_defaults(self):
        ja, en = (
            _documented_provision_options("ja"),
            _documented_provision_options("en"),
        )
        assert {k: v for k, v in ja.items() if v is not None} == {
            k: v for k, v in en.items() if v is not None
        }


class TestDagDocsCliConsistency:
    """#411: Usageに記載された`orchestune-dag`（## 3.）のオプションと
    実装の乖離を機械的に検知する。"""

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_documented_defaults_match_parser(self, lang):
        parser_defaults = vars(_build_dag_arg_parser().parse_args([]))
        documented = _documented_dag_options(lang)
        assert documented, f"{lang}のUsageからdagのオプション表を抽出できませんでした"

        for option, documented_default in documented.items():
            dest = option.removeprefix("--").replace("-", "_")
            assert (
                dest in parser_defaults
            ), f"{lang}のUsageに記載された{option}は実装に存在しません"
            if documented_default is None:
                continue
            assert documented_default == str(parser_defaults[dest]), (
                f"{lang}のUsageの{option}のデフォルト値が実装と一致しません: "
                f"docs={documented_default} / implementation={parser_defaults[dest]}"
            )

    def test_ja_and_en_document_the_same_options(self):
        assert (
            _documented_dag_options("ja").keys() == _documented_dag_options("en").keys()
        )


_DAG_CONFIG_KEY_PATTERN = re.compile(r"`(dag[_-][a-z_-]+)`")


def _documented_dag_config_keys(lang: str) -> set[str]:
    """Usageの`orchestune-dag`（## 3.）節「Configuration File Options」節から
    バッククォート付きの`dag_.../dag-...`キー名トークンを抽出する。"""
    return set(_DAG_CONFIG_KEY_PATTERN.findall(_section(lang, 3)))


class TestDagConfigFileDocsConsistency:
    """#411: `dag_ignore_patterns`/`dag_similarity_threshold`のような
    CLIフラグを持たない設定ファイル専用キーが、Usageと実装（`dag_models.py`の
    `DAG_TOOL_CONFIG_KEYS`）の間でドリフトしないことを検証する。"""

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_config_keys_match_dag_tool_config_keys(self, lang):
        documented = _documented_dag_config_keys(lang)
        assert documented == set(DAG_TOOL_CONFIG_KEYS), (
            f"{lang}のUsageに記載された設定キーがDAG_TOOL_CONFIG_KEYSと"
            f"一致しません: docs={documented} / impl={set(DAG_TOOL_CONFIG_KEYS)}"
        )

    def test_ja_and_en_document_the_same_config_keys(self):
        assert _documented_dag_config_keys("ja") == _documented_dag_config_keys("en")

    _TOML_FENCE_PATTERN = re.compile(r"```toml\n(.*?)```", re.DOTALL)

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_toml_ignore_pattern_example_is_valid_and_matches_a_path(self, lang):
        section = _section(lang, 3)
        match = self._TOML_FENCE_PATTERN.search(section)
        assert match, f"{lang}のUsageに## 3.節のtomlフェンスブロックが見つかりません"
        parsed = tomllib.loads(match.group(1))
        patterns = parsed["dag_ignore_patterns"]
        assert patterns and re.compile(patterns[0]).search("src/package.json")

    def test_basic_string_and_literal_string_escaping_examples_are_equivalent(self):
        """#411: `[!WARNING]`注意書きが示すbasic string/literal stringの
        エスケープ対応関係が、実際に同じ正規表現へ解決することを直接証明する
        （散文の説明が正しいTOML/正規表現の知識であることの根拠）。"""
        basic = '"(^|/)package\\\\.json$"'
        literal = "'(^|/)package\\.json$'"
        assert (
            tomllib.loads(f"p = {basic}")["p"] == tomllib.loads(f"p = {literal}")["p"]
        )


class TestDocsSchemaConsistency:
    """#272: `parse_subtask` がサポートするフィールドとUsageの乖離を検知する。"""

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_all_supported_fields_are_documented(self, lang):
        documented = _documented_schema_fields(lang)
        missing = _supported_plan_fields() - documented.keys()
        assert (
            not missing
        ), f"{lang}のUsageに未記載の計画フィールドがあります: {missing}"

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_only_id_is_documented_as_required(self, lang):
        documented = _documented_schema_fields(lang)
        required = {name for name, kind in documented.items() if kind == "required"}
        assert required == {"id"}

    def test_ja_and_en_schema_sections_agree(self):
        assert _documented_schema_fields("ja") == _documented_schema_fields("en")

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_retired_model_tier_is_not_a_supported_schema_field(self, lang):
        assert "model_tier" not in _documented_schema_fields(lang)

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_execution_profile_migration_preserves_effort_and_checks_targets(
        self, lang
    ):
        section = _section(lang, 4)
        heading = (
            "#### 廃止されたモデルランクからの移行"
            if lang == "ja"
            else "#### Migrating retired model tiers"
        )
        migration = section.split(heading, 1)[1].split("\n#### ", 1)[0]
        tier_only_heading = (
            "モデルランクのみを指定していた場合" if lang == "ja" else "Tier only"
        )
        profile_plus_heading = (
            "プロファイルとモデルランクを併用していた場合"
            if lang == "ja"
            else "Profile plus tier"
        )
        assert tier_only_heading in migration, f"{lang}のTier only見出しがありません"
        assert (
            profile_plus_heading in migration
        ), f"{lang}のProfile plus tier見出しがありません"
        tier_only = migration.split(tier_only_heading, 1)[1].split(
            profile_plus_heading, 1
        )[0]
        effort_markers = (
            (
                "default_execution_profile",
                "reasoning_effort",
                "同じターゲット",
                "明示",
                "未設定",
            )
            if lang == "ja"
            else (
                "default_execution_profile",
                "reasoning_effort",
                "same target",
                "explicitly",
                "unset",
            )
        )
        for marker in effort_markers:
            assert marker in tier_only, f"{lang}: Tier only is missing {marker!r}"
        markers = (
            (
                "専用プロファイル",
                "既存の `reasoning_effort` はそのまま維持",
                "execution_selections",
                "claude-cli",
                "以前のターゲット別デフォルト",
                "orchestune.toml.example#L145-L164",
            )
            if lang == "ja"
            else (
                "dedicated profile",
                "retain that target's existing `reasoning_effort`",
                "execution_selections",
                "--dispatch-target",
                "previous per-target defaults",
                "orchestune.toml.example#L145-L164",
            )
        )
        for marker in markers:
            assert marker in migration

    def test_orchestune_skill_plan_template_uses_only_execution_profile(self):
        skill = (REPO_ROOT / "skills" / "orchestune" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        assert "execution_profile:" in skill
        assert "execution_profiles.<profile>.<target>" in skill
        assert "model_tier" not in skill


class TestDocsIntegrationConsistency:
    """#272: 統合節が親ブランチ二層モデルを説明していることを検証する。"""

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_describes_parent_branch_auto_integration(self, lang):
        section = _integration_section(lang)
        assert "--parent-issue" in section
        assert "parent/issue-" in section
        assert "integration/temp-parent-issue-" in section

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_describes_human_final_merge_into_main(self, lang):
        section = _integration_section(lang)
        marker = "人間" if lang == "ja" else "human"
        assert marker in section
        assert "main" in section

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_does_not_claim_rebase_onto_main(self, lang):
        """自動リベース先は最新のmainではなく、CI通過済みの依存先ブランチ。"""
        section = _integration_section(lang)
        stale_claim = (
            "最新の main にリベース" if lang == "ja" else "rebases any downstream"
        )
        assert stale_claim not in section


class TestDocsSharedContractConsistency:
    """#279レビュー対応: `writes_shared_contract` の要否は、`orchestune-dag` が
    自動検出できるカテゴリに依存する。カテゴリ一覧が実装と文書で乖離しないよう検証する。"""

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_auto_detected_categories_are_documented(self, lang):
        text = _read_usage(lang)
        missing = [
            category
            for category, _ in _SHARED_CONTRACT_PATTERNS
            if category not in text
        ]
        assert (
            not missing
        ), f"{lang}のUsageに未記載の共有拡張ポイントカテゴリがあります: {missing}"

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_flag_is_documented_as_required_outside_the_heuristic(self, lang):
        """カテゴリに一致しないパスでは明示指定が必要である旨が記載されていること。"""
        block = _schema_bullet_block(lang, "writes_shared_contract")
        marker = "必要です" if lang == "ja" else "must set"
        assert marker in block

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_tag_alone_is_not_documented_as_sufficient(self, lang):
        """タグの一致だけでは警告されない（書き込み者同士のみ比較される）こと。"""
        block = _schema_bullet_block(lang, "shared_contract")
        marker = "書き込む" if lang == "ja" else "write"
        assert marker in block


class TestSkillDocumentsExistenceVerificationTriage:
    """#409: `orchestune-dag`の実在検証warning（#393/#400）の解釈手順が
    `skills/orchestune/SKILL.md`のStage 2に記載されていることを検証する。"""

    def _stage2_section(self) -> str:
        skill_text = (REPO_ROOT / "skills" / "orchestune" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        match = re.search(
            r"^### Stage 2: Validate DAG.*?(?=^### |\Z)",
            skill_text,
            re.MULTILINE | re.DOTALL,
        )
        assert match, "SKILL.mdに'### Stage 2: Validate DAG'節が見つかりません"
        return match.group(0)

    def test_stage2_describes_existence_verification_warning(self):
        """SKILL.md Stage 2 documents existence-verification warning triage for footprint and symbols."""
        section = self._stage2_section()
        assert "Existence-verification warning" in section
        assert "footprint" in section
        assert "symbols" in section

    def test_stage2_documents_that_symbol_verification_can_be_silently_skipped(self):
        """#414レビュー指摘: footprintが丸ごと新規ファイルのみの場合、
        `find_missing_symbols`は検証材料が無いため`symbols`の警告を一切
        出さずスキップする（`any_file_checked`ガード）。"警告が無い＝
        symbolsが確認済み"と誤読されないよう、この旨が明記されていること
        を検証する。"""
        section = self._stage2_section()
        assert "silently skipped" in section

    def test_stage2_documents_that_one_unparseable_file_skips_the_whole_subtask(self):
        """#414レビュー再指摘: footprintに既存の`.py`ファイルがあっても、
        そのうち1件でもparseに失敗（構文/エンコーディングエラー）すれば
        `any_file_unparseable`ガードによりsubtask全体でsymbols検証が
        スキップされる（他の実在パースできる`.py`ファイルがあっても関係
        ない）。この非自明な挙動が明記されていることを検証する。"""
        section = self._stage2_section()
        assert "unparseable" in section


class TestDocsExistenceVerificationConsistency:
    """#409: Usageの「DAG Validation」節（## 3.）に実在検証warningの説明が
    あることを検証する。"""

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_key_checks_section_mentions_existence_verification(self, lang):
        section = _section(lang, 3)
        marker = "実在" if lang == "ja" else "exist"
        assert marker in section

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_key_checks_section_documents_that_symbol_verification_can_be_skipped(
        self, lang
    ):
        """#414レビュー指摘: symbols検証が黙ってスキップされうることの明記。"""
        section = _section(lang, 3)
        marker = "スキップされ" if lang == "ja" else "silently skipped"
        assert marker in section

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_key_checks_section_documents_the_unparseable_file_case(self, lang):
        """#414レビュー再指摘: parse失敗ファイルが1件でもあれば
        subtask全体でsymbols検証がスキップされることの明記。"""
        section = _section(lang, 3)
        marker = "parse失敗" if lang == "ja" else "unparseable"
        assert marker in section

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_key_checks_section_notes_multiple_warning_types_can_coexist(self, lang):
        """1回の実行で契約見出しと実在見出しが同時に出得ることの明示。

        既存の"File/Symbol Conflict"文言に'multiple'/'複数'という語が偶然
        含まれるため、それらと衝突しないより具体的なマーカーで判定する。
        """
        section = _section(lang, 3)
        marker = "同時に" if lang == "ja" else "at once"
        heading = (
            "未存在の footprint / symbols"
            if lang == "ja"
            else "missing footprint / symbols"
        )
        assert marker in section
        assert heading in section


class TestDocsExecutionProfilesConsistency:
    """#670: Usageに記載されたExecution Profilesの設定例とスキーマの乖離を検証する。"""

    _TOML_FENCE_PATTERN = re.compile(r"```toml\n(.*?)```", re.DOTALL)

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_toml_execution_profile_examples_are_valid_and_extractable(self, lang):
        from orchestune.dispatch.execution_profiles import (
            extract_execution_profile_config,
        )

        section = _section(lang, 4)
        toml_blocks = self._TOML_FENCE_PATTERN.findall(section)
        assert (
            len(toml_blocks) >= 2
        ), f"{lang}のUsage ## 4.節にTOML設定例が見つかりません"

        # Check orchestune.toml example
        orchestune_toml = tomllib.loads(toml_blocks[0])
        config_orchestune = extract_execution_profile_config(orchestune_toml)
        assert config_orchestune.default_execution_profile == "balanced"
        assert "balanced" in config_orchestune.profiles
        assert "complex-code" in config_orchestune.profiles
        assert "deep-reasoning" in config_orchestune.profiles

        # Check pyproject.toml example
        pyproject_toml = tomllib.loads(toml_blocks[1])
        tool_section = pyproject_toml.get("tool", {}).get("orchestune", {})
        config_pyproject = extract_execution_profile_config(tool_section)
        assert config_pyproject.default_execution_profile == "balanced"
        assert "balanced" in config_pyproject.profiles
        assert "deep-reasoning" in config_pyproject.profiles

    def test_ja_and_en_execution_profile_configs_match(self):
        from orchestune.dispatch.execution_profiles import (
            extract_execution_profile_config,
        )

        ja_blocks = self._TOML_FENCE_PATTERN.findall(_section("ja", 4))
        en_blocks = self._TOML_FENCE_PATTERN.findall(_section("en", 4))

        ja_cfg1 = extract_execution_profile_config(tomllib.loads(ja_blocks[0]))
        en_cfg1 = extract_execution_profile_config(tomllib.loads(en_blocks[0]))
        assert ja_cfg1 == en_cfg1

        ja_cfg2 = extract_execution_profile_config(
            tomllib.loads(ja_blocks[1])["tool"]["orchestune"]
        )
        en_cfg2 = extract_execution_profile_config(
            tomllib.loads(en_blocks[1])["tool"]["orchestune"]
        )
        assert ja_cfg2 == en_cfg2

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_toml_examples_do_not_include_prohibited_keys(self, lang):
        section = _section(lang, 4)
        toml_blocks = self._TOML_FENCE_PATTERN.findall(section)
        for block in toml_blocks[:2]:
            data = tomllib.loads(block)
            config_table = data.get("tool", {}).get("orchestune", data)
            for prohibited in (
                "allow-unsafe-agent-execution",
                "allow_unsafe_agent_execution",
                "parent-issue",
                "parent_issue",
                "routine-token",
                "routine_token",
                "model",
                "reasoning-effort",
                "reasoning_effort",
            ):
                assert (
                    prohibited not in config_table
                ), f"Prohibited key {prohibited!r} found in {lang} TOML example"

    @pytest.mark.parametrize("lang", sorted(USAGE_DOCS))
    def test_complex_code_profile_is_documented_with_usage_and_selection(self, lang):
        section = _section(lang, 4)
        for marker in (
            "complex-code",
            "gpt-6.2-sol",
            "execution_profile: complex-code",
            "--profile complex-code",
            "codex-cli",
        ):
            assert marker in section, f"{lang} usage.md ## 4. is missing {marker!r}"


class TestOrchestuneTomlExample:
    """orchestune.toml.example が存在し、構文・設定値・ドキュメント参照が正しいことを検証する。"""

    def test_orchestune_toml_example_exists_and_valid_config(self):
        from orchestune.dag.models import (
            extract_dag_ignore_patterns,
            extract_dag_similarity_threshold,
        )
        from orchestune.dispatch.dispatcher import _build_arg_parser, _config_defaults
        from orchestune.dispatch.execution_profiles import (
            extract_execution_profile_config,
        )

        example_path = REPO_ROOT / "orchestune.toml.example"
        assert (
            example_path.is_file()
        ), "orchestune.toml.example がリポジトリルートに存在しません"

        raw_toml = example_path.read_text(encoding="utf-8")
        data = tomllib.loads(raw_toml)
        assert isinstance(data, dict)

        # Dispatcherの引数パーサーと設定値バリデーションに通ることを確認
        parser = _build_arg_parser()
        defaults = _config_defaults(parser, data)
        assert isinstance(defaults, dict)

        # DAG設定が正常に抽出できることを確認
        patterns = extract_dag_ignore_patterns(data)
        assert isinstance(patterns, list)
        threshold = extract_dag_similarity_threshold(data)
        assert isinstance(threshold, float)
        assert 0.0 <= threshold <= 1.0

        # ExecutionProfile設定が正常に抽出できることを確認
        profile_config = extract_execution_profile_config(data)
        assert profile_config.default_execution_profile == "balanced"
        assert profile_config.default_execution_profile in profile_config.profiles
        assert "balanced" in profile_config.profiles
        assert "complex-code" in profile_config.profiles
        assert "deep-reasoning" in profile_config.profiles
        assert "fast-code" in profile_config.profiles

    def test_non_model_settings_keep_runtime_defaults(self):
        from orchestune.dag.models import (
            extract_dag_ignore_patterns,
            extract_dag_similarity_threshold,
        )
        from orchestune.dag.similarity import DEFAULT_SIMILARITY_THRESHOLD
        from orchestune.dispatch.dispatcher import _build_arg_parser, _config_defaults

        data = tomllib.loads(
            (REPO_ROOT / "orchestune.toml.example").read_text(encoding="utf-8")
        )
        parser = _build_arg_parser()
        runtime_defaults = vars(parser.parse_args(["--parent-issue", "1"]))
        default_fallbacks = {
            "apply": True,
            "max_concurrent": 2,
            "child_review_gate": "required",
        }

        for key, configured_value in _config_defaults(parser, data).items():
            expected = runtime_defaults.get(key)
            if expected is None:
                expected = default_fallbacks.get(key)
            assert configured_value == expected, (
                f"非モデル設定 {key!r} は推奨値ではなく実行時デフォルトを使用してください: "
                f"example={configured_value!r} / default={expected!r}"
            )

        assert extract_dag_ignore_patterns(data) == []
        assert extract_dag_similarity_threshold(data) == DEFAULT_SIMILARITY_THRESHOLD

    def test_every_dispatcher_setting_is_present_or_commented(self):
        raw_toml = (REPO_ROOT / "orchestune.toml.example").read_text(encoding="utf-8")
        from orchestune.dispatch.config.schema import (
            BOOLEAN_CONFIG_KEYS,
            NON_NEGATIVE_INT_KEYS,
            PATH_CONFIG_KEYS,
            POSITIVE_INT_KEYS,
            STRING_KEYS,
        )

        all_toml_keys = (
            (BOOLEAN_CONFIG_KEYS - {"apply"})
            | NON_NEGATIVE_INT_KEYS
            | POSITIVE_INT_KEYS
            | PATH_CONFIG_KEYS
            | STRING_KEYS
            | {
                "dispatch_target",
                "reviewer_bot",
                "ci_command",
                "child_review_gate",
                "consistency_mode",
                "consistency_repair_code",
                "consistency_max_repair_passes",
                "dag_ignore_patterns",
                "dag_similarity_threshold",
            }
        )

        missing = []
        for key in sorted(all_toml_keys):
            k_dash = key.replace("_", "-")
            if (
                re.search(rf"(?m)^#?\s*{re.escape(k_dash)}\s*=", raw_toml) is None
                and re.search(rf"(?m)^#?\s*{re.escape(key)}\s*=", raw_toml) is None
            ):
                missing.append(key)

        assert not missing, f"設定例に未記載のdispatcher設定があります: {missing}"

        # Accepted in old configs for compatibility, but now solely a CLI flag.
        assert re.search(r"(?m)^#?\s*apply\s*=", raw_toml) is None

        data = tomllib.loads(raw_toml)
        for prohibited in (
            "allow-unsafe-agent-execution",
            "parent-issue",
            "routine-token",
            "model",
            "reasoning-effort",
            "model_tiers",
            "model-tiers",
        ):
            assert (
                prohibited not in data
            ), f"禁止されたキー {prohibited!r} が設定例に含まれています"

    @pytest.mark.parametrize(
        ("profile", "target", "expected_model", "expected_effort"),
        [
            ("balanced", "codex-cli", "gpt-5.6-terra", "medium"),
            ("fast-code", "codex-cli", "gpt-5.6-luna", "medium"),
            ("complex-code", "codex-cli", "gpt-6.2-sol", "high"),
            ("deep-reasoning", "codex-cli", "gpt-5.6-sol", "high"),
            ("balanced", "codex-cloud", "gpt-5.6-terra", "medium"),
            ("fast-code", "codex-cloud", "gpt-5.6-luna", "medium"),
            ("deep-reasoning", "codex-cloud", "gpt-5.6-sol", "high"),
            ("balanced", "claude-cli", "sonnet", "medium"),
            ("fast-code", "claude-cli", "haiku", None),
            ("deep-reasoning", "claude-cli", "opus", "high"),
            ("balanced", "cloud-routine", "claude-sonnet-5", None),
            (
                "fast-code",
                "cloud-routine",
                "claude-haiku-4-5-20251001",
                None,
            ),
            ("deep-reasoning", "cloud-routine", "claude-opus-5", None),
        ],
    )
    def test_recommended_profiles_resolve_for_supported_targets(
        self, profile, target, expected_model, expected_effort
    ):
        from orchestune.dispatch.execution_profiles import (
            extract_execution_profile_config,
            resolve_execution_profile,
        )

        data = tomllib.loads(
            (REPO_ROOT / "orchestune.toml.example").read_text(encoding="utf-8")
        )
        config = extract_execution_profile_config(data)
        selection = resolve_execution_profile(profile, target, config)

        assert selection.model == expected_model
        assert selection.reasoning_effort == expected_effort

    def test_private_orchestune_toml_is_ignored(self):
        ignore_rules = (
            (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        )
        assert "orchestune.toml" in ignore_rules

    @pytest.mark.parametrize(
        "doc_rel_path",
        [
            "docs/ja/setup.md",
            "docs/ja/usage.md",
            "docs/en/setup.md",
            "docs/en/usage.md",
        ],
    )
    def test_docs_reference_orchestune_toml_example(self, doc_rel_path):
        doc_path = REPO_ROOT / doc_rel_path
        content = doc_path.read_text(encoding="utf-8")
        assert (
            "orchestune.toml.example" in content
        ), f"{doc_rel_path} に orchestune.toml.example への言及がありません"


@pytest.mark.parametrize(
    "relative_path",
    [
        "docs/ja/setup.md",
        "docs/en/setup.md",
        "docs/ja/usage.md",
        "docs/en/usage.md",
        "skills/local-ci-developer/SKILL.md",
        "skills/orchestune-dispatch/SKILL.md",
        "orchestune.toml.example",
    ],
)
def test_reviewer_by_target_table_is_documented(relative_path):
    """#1560: every place that states the auto reviewer mapping names the table."""
    text = (REPO_ROOT / relative_path).read_text(encoding="utf-8")
    assert "reviewer_by_target" in text, relative_path


# --- #1563: preview/apply quick reference and the daily flow in usage.md ---

_PREVIEW_APPLY_ROW = re.compile(
    r"^\|\s*`orchestune ([a-z]+(?: [a-z]+)?)`\s*\|\s*([^|]+?)\s*\|\s*`(--[a-z-]+)`"
)
_DEFAULT_WORDS = {
    "ja": {"適用": "apply", "プレビュー": "preview"},
    "en": {"Applies": "apply", "Preview": "preview"},
}
_PREVIEW_APPLY_FLAGS = ("--no-apply", "--apply", "--dry-run")
_QUICK_REFERENCE_COMMANDS = {
    "claim",
    "complete",
    "gc",
    "provision",
    "dispatch",
    "skills install",
    "skills update",
    "skills uninstall",
    "replan",
    "remediate",
    "recover",
    "maintenance compact",
    "maintenance prune",
    "review retry",
    "review override",
}
_QUICK_REFERENCE_HEADINGS = {
    "ja": "## コマンドの早見表（プレビューと適用）",
    "en": "## Preview and apply quick reference",
}
_DAILY_FLOW_HEADINGS = {
    "ja": "## 日常の開発フロー",
    "en": "## Daily development flow",
}


def _quick_reference_rows(lang: str) -> dict[str, tuple[str, str]]:
    """早見表の行を `{コマンド: (既定の動作, 切り替えるオプション)}` で返す。"""
    text = _read_usage(lang)
    heading = _QUICK_REFERENCE_HEADINGS[lang]
    assert heading in text, f"{lang}: usage.md に「{heading}」がありません"
    block = text.split(heading, 1)[1].split("\n## ", 1)[0]
    rows: dict[str, tuple[str, str]] = {}
    for line in block.splitlines():
        match = _PREVIEW_APPLY_ROW.match(line)
        if match:
            command, default_word, option = match.groups()
            assert default_word in _DEFAULT_WORDS[lang], (lang, line)
            rows[command] = (_DEFAULT_WORDS[lang][default_word], option)
    return rows


def _command_help(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str:
    from orchestune.cli import main

    monkeypatch.setattr("sys.argv", ["orchestune", *argv, "--help"])
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 0
    return capsys.readouterr().out


@pytest.mark.parametrize("lang", ["ja", "en"])
class TestPreviewApplyQuickReference:
    def test_lists_every_command_with_a_preview_apply_switch(self, lang):
        assert set(_quick_reference_rows(lang)) == _QUICK_REFERENCE_COMMANDS

    def test_each_row_matches_the_real_parser(self, lang, monkeypatch, capsys):
        for command, (default, option) in _quick_reference_rows(lang).items():
            help_text = _command_help(command.split(), monkeypatch, capsys)
            assert option in help_text, f"{lang}: `{command}` has no {option}"
            if default == "apply":
                assert option in {"--no-apply", "--dry-run"}, (lang, command)
            else:
                assert option == "--apply", (lang, command)
                for opposite in ("--no-apply", "--dry-run"):
                    assert opposite not in help_text, (lang, command, opposite)

    def test_no_top_level_command_with_a_switch_is_missing(
        self, lang, monkeypatch, capsys
    ):
        from orchestune.cli import COMMANDS

        documented = {name.split()[0] for name in _quick_reference_rows(lang)}
        for name, _description in COMMANDS:
            help_text = _command_help([name], monkeypatch, capsys)
            if any(flag in help_text for flag in _PREVIEW_APPLY_FLAGS):
                assert name in documented, f"{lang}: `{name}` is not in the table"

    def test_daily_flow_names_the_steps_in_order(self, lang):
        text = _read_usage(lang)
        heading = _DAILY_FLOW_HEADINGS[lang]
        assert heading in text, f"{lang}: usage.md に「{heading}」がありません"
        block = text.split(heading, 1)[1].split("\n## ", 1)[0]
        positions = [
            block.find(step)
            for step in (
                "orchestune claim",
                "orchestune complete",
                "gh pr merge",
                "orchestune gc",
            )
        ]
        assert all(position >= 0 for position in positions), (lang, positions)
        assert positions == sorted(positions), (lang, positions)

    def test_merge_step_is_described_in_the_gc_section(self, lang):
        assert "gh pr merge" in _section(lang, 9)

    def test_new_sections_precede_the_numbered_sections(self, lang):
        text = _read_usage(lang)
        first_numbered = re.search(r"^## 1\.", text, re.MULTILINE)
        assert first_numbered is not None
        for heading in (
            _QUICK_REFERENCE_HEADINGS[lang],
            _DAILY_FLOW_HEADINGS[lang],
        ):
            assert 0 <= text.find(heading) < first_numbered.start()


# --- #1854: context tiers and degradation in usage.md ---

_CONTEXT_HEADINGS = {
    "ja": "## 起動コンテキスト（`orchestune context`）",
    "en": "## Launch context (`orchestune context`)",
}


def _context_section(lang: str) -> str:
    text = _read_usage(lang)
    heading = _CONTEXT_HEADINGS[lang]
    assert heading in text, lang
    return text.split(heading, 1)[1].split("\n## ", 1)[0]


def _context_contract(lang: str) -> str:
    match = re.search(r"```text\n(.*?)```", _context_section(lang), re.DOTALL)
    assert match is not None, lang
    return match.group(1)


def test_context_contract_block_matches_across_languages():
    assert _context_contract("ja") == _context_contract("en")


@pytest.mark.parametrize("lang", ["ja", "en"])
def test_context_usage_states_tiers_and_degradation(lang):
    from orchestune.context.budget import (
        DEFAULT_CLOUD_PROMPT_MAX_BYTES,
        DEFAULT_LOCAL_CONTEXT_MAX_BYTES,
        DEFAULT_TIER2_LIMIT,
    )

    section = _context_section(lang)
    contract = _context_contract(lang)
    for marker in (
        "orchestune context rebuild",
        "orchestune context export",
        "orchestune context export --issue",
        "Tier 1",
        "Tier 2",
        "Tier 3",
        "--apply",
        "--no-apply",
        "--dry-run",
        "context.json",
    ):
        assert marker in section, (lang, marker)
    for value in (
        DEFAULT_TIER2_LIMIT,
        DEFAULT_LOCAL_CONTEXT_MAX_BYTES,
        DEFAULT_CLOUD_PROMPT_MAX_BYTES,
    ):
        assert str(value) in contract, (lang, value)
    preview = _read_usage(lang).split(_QUICK_REFERENCE_HEADINGS[lang], 1)[1]
    preview = preview.split("\n## ", 1)[0]
    assert "orchestune context" not in preview
