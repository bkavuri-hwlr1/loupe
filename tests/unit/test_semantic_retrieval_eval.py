"""Offline retrieval scores and corpus-specific decisions use fixed inputs only."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

_script = Path(__file__).resolve().parents[2] / "scripts/semantic_retrieval_eval.py"
_spec = importlib.util.spec_from_file_location("semantic_retrieval_eval", _script)
assert _spec and _spec.loader
experiment = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(experiment)


def test_recall_counts_unique_expected_files_within_unique_rank_cutoff() -> None:
    assert experiment.recall_at_k(["a", "b"], ["a", "a", "c", "b"], 2) == 0.5
    assert experiment.recall_at_k(["a", "b"], ["a", "a", "c", "b"], 3) == 1.0
    assert experiment.recall_at_k(["a", "a"], ["b", "a"], 1) == 0.0
    assert experiment.recall_at_k(["a"], [], 10) == 0.0


@pytest.mark.parametrize("expected,k", [([], 1), (["a"], 0), (["a"], True)])
def test_recall_refuses_undefined_denominator_or_cutoff(expected, k) -> None:
    with pytest.raises(ValueError):
        experiment.recall_at_k(expected, ["a"], k)


def test_fusion_rewards_cross_arm_agreement_without_duplicate_chunk_votes() -> None:
    rankings = [["a", "a", "b"], ["b", "c"]]
    assert experiment.reciprocal_rank_fusion(rankings) == ["b", "a", "c"]
    assert experiment.reciprocal_rank_fusion(rankings) == (
        experiment.reciprocal_rank_fusion([["a", "b"], ["b", "c"]])
    )


def test_fusion_ties_are_stable_and_missing_arms_remain_usable() -> None:
    assert experiment.reciprocal_rank_fusion([["b"], ["a"]]) == ["a", "b"]
    assert experiment.reciprocal_rank_fusion([[], ["b", "a"]]) == ["b", "a"]
    assert experiment.reciprocal_rank_fusion([]) == []
    with pytest.raises(ValueError):
        experiment.reciprocal_rank_fusion([["a"]], constant=0)


def _gate():
    return {
        "minimum_queries_per_repository": 30,
        "minimum_macro_delta_at_10": 0.10,
        "minimum_repository_delta_at_10": 0.05,
        "bootstrap_seed": 20261030,
        "bootstrap_samples": 10000,
    }


def _rows(delta=0.25):
    return [
        {
            "id": f"{repository}-{number}",
            "repository": repository,
            "recall": {
                "lexical": {"5": 0.0, "10": 0.0},
                "hybrid": {"5": 0.0, "10": delta},
            },
        }
        for repository in ("first", "second")
        for number in range(30)
    ]


def test_gate_opens_only_for_clear_improvement_on_both_fixed_repositories() -> None:
    result = experiment.gate_decision(_rows(), _gate())
    assert result["decision"] == "go"
    assert result["macro_delta_at_10"] == 0.25
    assert result["paired_stratified_bootstrap_95_percent"] == [0.25, 0.25]
    assert experiment.gate_decision(_rows(delta=0.0), _gate())["decision"] == "no-go"
    assert experiment.gate_decision(_rows()[:30], _gate())["decision"] == "no-go"
    assert experiment.gate_decision(_rows()[:-1], _gate())["decision"] == "no-go"


def test_gate_refuses_a_small_cutoff_regression_despite_large_later_gain() -> None:
    rows = _rows()
    rows[0]["recall"]["lexical"]["5"] = 1.0
    assert experiment.gate_decision(rows, _gate())["decision"] == "no-go"


def test_gate_macro_weights_repositories_equally_instead_of_query_counts() -> None:
    rows = _rows(delta=0.1)
    for row in rows[:30]:
        row["recall"]["hybrid"]["10"] = 0.5
    # Extra queries change neither repository's mean nor their equal weight.
    rows.extend({**rows[-1], "id": f"extra-{i}"} for i in range(30))
    result = experiment.gate_decision(rows, _gate())
    assert result["macro_delta_at_10"] == pytest.approx(0.3)
    assert result["decision"] == "go"


def test_report_hash_describes_consumed_manifest_even_if_disk_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "queries.toml"
    initial = b"version = 1\n"
    manifest.write_bytes(initial)
    output = tmp_path / "results.json"

    def fake_evaluate(config, roots, model):
        assert config["version"] == 1
        manifest.write_text("version = 2\n")
        return {"repositories": {}, "f4_gate": {"decision": "no-go"}}

    monkeypatch.setattr(experiment, "evaluate", fake_evaluate)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "semantic_retrieval_eval",
            "--queries",
            str(manifest),
            "--model-dir",
            str(tmp_path),
            "--out",
            str(output),
        ],
    )
    experiment.main()
    assert json.loads(output.read_text())["query_file_sha256"] == (
        hashlib.sha256(initial).hexdigest()
    )


def test_another_result_created_during_evaluation_is_not_overwritten(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "queries.toml"
    manifest.write_text("version = 1\n")
    output = tmp_path / "results.json"

    def fake_evaluate(config, roots, model):
        output.write_text("previous completed measurement\n")
        return {"repositories": {}, "f4_gate": {"decision": "no-go"}}

    monkeypatch.setattr(experiment, "evaluate", fake_evaluate)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "semantic_retrieval_eval",
            "--queries",
            str(manifest),
            "--model-dir",
            str(tmp_path),
            "--out",
            str(output),
        ],
    )
    with pytest.raises(FileExistsError):
        experiment.main()
    assert output.read_text() == "previous completed measurement\n"
    assert not list(tmp_path.glob("*.pending"))


def test_f6_draw_preserves_misses_and_hits_independently_of_pool_order() -> None:
    rule = {"size": 30, "minimum_hits": 6, "minimum_misses": 6, "salt": "test"}
    rows = [{"id": str(i), "recall_at_10": int(i < 33)} for i in range(40)]
    draw = experiment.select_questions(rows, rule)
    assert len(set(draw)) == 30
    assert sum(int(item) >= 33 for item in draw) >= 6
    assert sum(int(item) < 33 for item in draw) >= 6
    assert draw == experiment.select_questions(list(reversed(rows)), rule)
    with pytest.raises(ValueError, match="insufficient lexical"):
        experiment.select_questions(rows[:37], rule)


def test_f6_refuses_to_run_without_wordpiece_windows(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="semantic_windows"):
        experiment.evaluate({"version": 2}, {}, tmp_path)
    with pytest.raises(ValueError, match="wordpiece"):
        experiment.evaluate(
            {
                "version": 2,
                "semantic_windows": {
                    "unit": "lines",
                    "body_tokens": 224,
                    "overlap_tokens": 32,
                    "max_truncated_fraction": 0.05,
                },
            },
            {},
            tmp_path,
        )


def test_wordpiece_token_windows_cover_every_edge_case_preserving_ids() -> None:
    assert experiment.token_windows([], body_tokens=224, overlap_tokens=32) == []
    single = list(range(1000, 1001))
    assert experiment.token_windows(single, body_tokens=224, overlap_tokens=32) == [
        single
    ]
    short = list(range(1000, 1120))
    assert experiment.token_windows(short, body_tokens=224, overlap_tokens=32) == [
        short
    ]
    exact_one = list(range(1000, 1224))
    assert experiment.token_windows(exact_one, body_tokens=224, overlap_tokens=32) == [
        exact_one
    ]
    one_over = list(range(1000, 1225))
    assert experiment.token_windows(one_over, body_tokens=224, overlap_tokens=32) == [
        one_over[:224],
        one_over[192:225],
    ]
    exact_two = list(range(1000, 1416))
    windows_two = experiment.token_windows(
        exact_two, body_tokens=224, overlap_tokens=32
    )
    assert windows_two == [exact_two[:224], exact_two[192:416]]
    assert len(windows_two) == 2
    two_over = list(range(1000, 1417))
    assert experiment.token_windows(two_over, body_tokens=224, overlap_tokens=32) == [
        two_over[:224],
        two_over[192:416],
        two_over[384:417],
    ]
    with pytest.raises(ValueError, match="body_tokens"):
        experiment.token_windows([1, 2], body_tokens=0, overlap_tokens=0)
    with pytest.raises(ValueError, match="overlap_tokens"):
        experiment.token_windows([1, 2], body_tokens=4, overlap_tokens=4)


def test_wrap_and_pad_token_batch_matches_boundary_and_mask_contract() -> None:
    exact_fit = list(range(2000, 2254))
    wrapped_fit, raw_fit, trunc_fit = experiment.wrap_token_sequence(
        exact_fit, cls_id=101, sep_id=102, max_length=256
    )
    assert not trunc_fit
    assert raw_fit == 256
    assert wrapped_fit == [101, *exact_fit, 102]

    over_fit = list(range(2000, 2255))
    wrapped_over, raw_over, trunc_over = experiment.wrap_token_sequence(
        over_fit, cls_id=101, sep_id=102, max_length=256
    )
    assert trunc_over
    assert raw_over == 257
    assert len(wrapped_over) == 256
    assert wrapped_over[0] == 101
    assert wrapped_over[-1] == 102
    assert wrapped_over[1:-1] == over_fit[:254]

    short, _, _ = experiment.wrap_token_sequence(
        [10, 20], cls_id=101, sep_id=102, max_length=256
    )
    longer, _, _ = experiment.wrap_token_sequence(
        [30, 40, 50, 60], cls_id=101, sep_id=102, max_length=256
    )
    batch = experiment.pad_token_batch([short, longer], pad_id=0)
    assert batch["input_ids"] == [
        [101, 10, 20, 102, 0, 0],
        [101, 30, 40, 50, 60, 102],
    ]
    assert batch["attention_mask"] == [
        [1, 1, 1, 1, 0, 0],
        [1, 1, 1, 1, 1, 1],
    ]
    assert batch["token_type_ids"] == [
        [0, 0, 0, 0, 0, 0],
        [0, 0, 0, 0, 0, 0],
    ]
    assert experiment.pad_token_batch([], pad_id=0) == {
        "input_ids": [],
        "attention_mask": [],
        "token_type_ids": [],
    }


def test_verify_tokenizer_config_checks_template_and_padding() -> None:
    template_spec = {
        "post_processor": {
            "type": "TemplateProcessing",
            "single": [
                {"SpecialToken": {"id": "[CLS]", "type_id": 0}},
                {"Sequence": {"id": "A", "type_id": 0}},
                {"SpecialToken": {"id": "[SEP]", "type_id": 0}},
            ],
            "special_tokens": {
                "[CLS]": {"id": "[CLS]", "ids": [101], "tokens": ["[CLS]"]},
                "[SEP]": {"id": "[SEP]", "ids": [102], "tokens": ["[SEP]"]},
            },
        },
        "padding": {
            "pad_id": 0,
            "pad_token": "[PAD]",
            "pad_type_id": 0,
            "direction": "Right",
        },
    }
    assert experiment._verify_tokenizer_config(
        template_spec, cls_id=101, sep_id=102, pad_id=0
    ) == (101, 102, 0)
    bert_spec = {
        "post_processor": {
            "type": "BertProcessing",
            "cls": ["[CLS]", 101],
            "sep": ["[SEP]", 102],
        },
        "padding": {"pad_id": 0, "pad_token": "[PAD]"},
    }
    assert experiment._verify_tokenizer_config(
        bert_spec, cls_id=101, sep_id=102, pad_id=0
    ) == (101, 102, 0)
    with pytest.raises(ValueError, match="boundary IDs"):
        experiment._verify_tokenizer_config(
            template_spec, cls_id=999, sep_id=102, pad_id=0
        )
    with pytest.raises(ValueError, match="padding"):
        experiment._verify_tokenizer_config(
            template_spec, cls_id=101, sep_id=102, pad_id=1
        )


def _f6_validity(
    *,
    first_truncated: int = 0,
    first_windows: int = 100,
    first_truncated_queries: int = 0,
    second_truncated: int = 0,
    second_windows: int = 100,
    second_truncated_queries: int = 0,
) -> dict[str, object]:
    return {
        "minimum_headroom_at_10": 0.15,
        "max_truncated_fraction": 0.05,
        "repositories": {
            "first": {
                "token_windows": first_windows,
                "truncated_chunks": first_truncated,
                "truncated_queries": first_truncated_queries,
            },
            "second": {
                "token_windows": second_windows,
                "truncated_chunks": second_truncated,
                "truncated_queries": second_truncated_queries,
            },
        },
    }


def test_f6_validity_gate_marks_truncation_and_headroom_failures_inconclusive() -> None:
    valid_go = experiment.gate_decision(
        _rows(delta=0.25), _gate(), validity=_f6_validity(first_truncated=4)
    )
    assert valid_go["decision"] == "go"
    assert valid_go["valid"] is True
    assert valid_go["thresholds_met"] is True
    assert valid_go["inconclusive_reasons"] == []

    valid_nogo = experiment.gate_decision(
        _rows(delta=0.0), _gate(), validity=_f6_validity()
    )
    assert valid_nogo["decision"] == "no-go"
    assert valid_nogo["valid"] is True
    assert valid_nogo["thresholds_met"] is False

    # Exactly 5% chunk truncation is inconclusive even if recall thresholds pass.
    at_limit = experiment.gate_decision(
        _rows(delta=0.25), _gate(), validity=_f6_validity(second_truncated=5)
    )
    assert at_limit["decision"] == "inconclusive"
    assert at_limit["valid"] is False
    assert at_limit["thresholds_met"] is True
    assert any(
        "chunk truncation" in reason for reason in at_limit["inconclusive_reasons"]
    )

    # Any truncated query makes the experiment inconclusive.
    trunc_query = experiment.gate_decision(
        _rows(delta=0.25), _gate(), validity=_f6_validity(first_truncated_queries=1)
    )
    assert trunc_query["decision"] == "inconclusive"
    assert any(
        "truncated query" in reason for reason in trunc_query["inconclusive_reasons"]
    )

    # Lexical headroom < 15% (26/30 hits -> 13.33% headroom) makes it inconclusive.
    low_headroom_rows = _rows(delta=0.0)
    for row in low_headroom_rows[:26]:
        row["recall"]["lexical"]["10"] = 1.0
        row["recall"]["hybrid"]["10"] = 1.0
    for row in low_headroom_rows[26:30]:
        row["recall"]["hybrid"]["10"] = 1.0
    for row in low_headroom_rows[30:]:
        row["recall"]["hybrid"]["10"] = 1.0
    low_headroom = experiment.gate_decision(
        low_headroom_rows, _gate(), validity=_f6_validity()
    )
    assert low_headroom["decision"] == "inconclusive"
    assert any("headroom" in reason for reason in low_headroom["inconclusive_reasons"])


def test_verify_frozen_lexical_detects_exact_match_and_mismatches() -> None:
    base = {
        "version": 2,
        "phase": "lexical-preflight",
        "query_file_sha256": "abc123",
        "repositories": {
            "loupe": {
                "revision": "a" * 40,
                "manifest_sha256": "m1",
                "files": 10,
                "bytes": 100,
                "lines": 20,
                "excluded": 0,
                "pool_size": 2,
                "pool_hits_at_10": 1.0,
                "selected": ["q1", "q2"],
                "selected_hits_at_10": 1.0,
                "selected_headroom": 0.5,
                "pool": [
                    {
                        "id": "q1",
                        "evidence": [{"path": "a.py", "symbol": "f"}],
                        "lexical_file_rank": 1,
                        "recall_at_10": 1.0,
                    },
                    {
                        "id": "q2",
                        "evidence": [{"path": "b.py", "symbol": "g"}],
                        "lexical_file_rank": None,
                        "recall_at_10": 0.0,
                    },
                ],
            }
        },
    }
    experiment.verify_frozen_lexical(base, base, query_file_sha256="abc123")

    with pytest.raises(ValueError, match="query_file_sha256"):
        experiment.verify_frozen_lexical(base, base, query_file_sha256="different")

    tampered_manifest = json.loads(json.dumps(base))
    tampered_manifest["repositories"]["loupe"]["manifest_sha256"] = "other"
    with pytest.raises(ValueError, match="manifest_sha256"):
        experiment.verify_frozen_lexical(base, tampered_manifest)

    tampered_selected = json.loads(json.dumps(base))
    tampered_selected["repositories"]["loupe"]["selected"] = ["q1"]
    with pytest.raises(ValueError, match="selected"):
        experiment.verify_frozen_lexical(base, tampered_selected)

    tampered_rank = json.loads(json.dumps(base))
    tampered_rank["repositories"]["loupe"]["pool"][0]["lexical_file_rank"] = 2
    with pytest.raises(ValueError, match="rank mismatch"):
        experiment.verify_frozen_lexical(base, tampered_rank)


def _synthetic_f6_report() -> dict[str, object]:
    rows = []
    for repo in ("django", "loupe"):
        for index in range(30):
            qid = f"{repo}-{index + 1:02d}"
            expected = [f"{repo}/target_{index:02d}.py"]
            other = [f"{repo}/other_{j:02d}.py" for j in range(12)]
            sem_other = [f"{repo}/sem_other_{j:02d}.py" for j in range(12)]
            if index < 15:
                lexical = [expected[0], *other[:11]]
                semantic = [expected[0], *sem_other[:11]]
            elif index < 21:
                lexical = other[:12]
                semantic = [expected[0], *sem_other[:11]]
            else:
                lexical = other[:12]
                semantic = sem_other[:12]
            hybrid = experiment.reciprocal_rank_fusion(
                [lexical, semantic], constant=60
            )[:20]
            ranked = {"lexical": lexical, "semantic": semantic, "hybrid": hybrid}
            rows.append(
                {
                    "id": qid,
                    "repository": repo,
                    "question": f"question {qid}",
                    "expected": expected,
                    "evidence": [],
                    "rankings": ranked,
                    "recall": {
                        arm: {
                            str(k): experiment.recall_at_k(expected, paths, k)
                            for k in (5, 10)
                        }
                        for arm, paths in ranked.items()
                    },
                }
            )
    repos = {}
    for repo in ("django", "loupe"):
        subset = [row for row in rows if row["repository"] == repo]
        repos[repo] = {
            "queries": len(subset),
            "token_windows": 200,
            "truncated_chunks": 0,
            "chunk_truncation_fraction": 0.0,
            "truncated_queries": 0,
            "lexical_headroom_at_10": 0.5,
            "recall": experiment._arm_recall(subset),
            "churn": experiment._cutoff_churn(subset),
        }
    validity = {
        "minimum_headroom_at_10": 0.15,
        "max_truncated_fraction": 0.05,
        "repositories": {
            repo: {
                "token_windows": 200,
                "truncated_chunks": 0,
                "truncated_queries": 0,
            }
            for repo in ("django", "loupe")
        },
    }
    return {
        "version": 2,
        "rrf_constant": 60,
        "file_result_limit_per_arm": 20,
        "semantic_windows": {
            "unit": "wordpiece",
            "body_tokens": 224,
            "overlap_tokens": 32,
            "stride_tokens": 192,
            "max_truncated_fraction": 0.05,
        },
        "repositories": repos,
        "macro": experiment._macro_summary(rows),
        "queries": rows,
        "f4_gate": experiment.gate_decision(rows, _gate(), validity=validity),
    }


def test_recalculate_report_matches_clean_f6_report_and_catches_tampering() -> None:
    report = _synthetic_f6_report()
    verified = experiment.recalculate_report(report)
    assert verified["ok"] is True
    assert verified["mismatches"] == []
    assert verified["f4_gate"]["decision"] == "go"

    tampered_recall = json.loads(json.dumps(report))
    tampered_recall["queries"][0]["recall"]["hybrid"]["10"] = 0.0
    check = experiment.recalculate_report(tampered_recall)
    assert check["ok"] is False
    assert any("recall.hybrid.10" in item for item in check["mismatches"])

    tampered_rrf = json.loads(json.dumps(report))
    tampered_rrf["queries"][0]["rankings"]["hybrid"] = list(
        reversed(tampered_rrf["queries"][0]["rankings"]["hybrid"])
    )
    check_rrf = experiment.recalculate_report(tampered_rrf)
    assert check_rrf["ok"] is False
    assert any("RRF fusion" in item for item in check_rrf["mismatches"])

    tampered_decision = json.loads(json.dumps(report))
    tampered_decision["f4_gate"]["decision"] = "no-go"
    check_gate = experiment.recalculate_report(tampered_decision)
    assert check_gate["ok"] is False
    assert any("f4_gate.decision" in item for item in check_gate["mismatches"])

    tampered_ci = json.loads(json.dumps(report))
    tampered_ci["f4_gate"]["paired_stratified_bootstrap_95_percent"][0] = 0.99
    check_ci = experiment.recalculate_report(tampered_ci)
    assert check_ci["ok"] is False
    assert any("bootstrap" in item for item in check_ci["mismatches"])

    tampered_churn = json.loads(json.dumps(report))
    tampered_churn["repositories"]["loupe"]["churn"]["10"]["gained"] = []
    check_churn = experiment.recalculate_report(tampered_churn)
    assert check_churn["ok"] is False
    assert any("churn" in item for item in check_churn["mismatches"])

    tampered_trunc = json.loads(json.dumps(report))
    tampered_trunc["repositories"]["loupe"]["chunk_truncation_fraction"] = 0.02
    check_trunc = experiment.recalculate_report(tampered_trunc)
    assert check_trunc["ok"] is False
    assert any(
        "chunk_truncation_fraction" in item for item in check_trunc["mismatches"]
    )


def test_recalculate_report_verifies_committed_f5_result() -> None:
    f5_path = (
        Path(__file__).resolve().parents[2]
        / "docs/experiments/semantic-retrieval-f5-2026-10-30.json"
    )
    f5_report = json.loads(f5_path.read_text(encoding="utf-8"))
    verified = experiment.recalculate_report(f5_report)
    assert verified["ok"] is True
    assert verified["mismatches"] == []
    assert verified["f4_gate"]["decision"] == "no-go"


def test_recalculate_report_verifies_committed_f6_result() -> None:
    f6_path = (
        Path(__file__).resolve().parents[2]
        / "docs/experiments/semantic-retrieval-f6-2026-11-29.json"
    )
    f6_report = json.loads(f6_path.read_text(encoding="utf-8"))
    verified = experiment.recalculate_report(f6_report)
    assert verified["ok"] is True
    assert verified["mismatches"] == []
    assert verified["f4_gate"]["valid"] is True
    assert verified["f4_gate"]["decision"] == "no-go"
    assert verified["f4_gate"]["inconclusive_reasons"] == []
