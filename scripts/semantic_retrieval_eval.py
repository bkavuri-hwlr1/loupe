"""Offline lexical/semantic comparison; no chat calls or product configuration.

The optional local ONNX dependencies are imported only by the explicit run.
Unit scoring/fusion tests need no model, network, or optional dependencies.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.metadata
import json
import os
import platform
import random
import re
import statistics
import subprocess
import tempfile
import time
import tomllib
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

ARMS = ("lexical", "semantic", "hybrid")
RECALL_CUTOFFS = (5, 10)
EMBEDDING_BATCH_SIZE = 32
MINIMUM_F6_HEADROOM_AT_10 = 0.15


def recall_at_k(expected: Sequence[str], ranked: Sequence[str], k: int) -> float:
    if type(k) is not int or k < 1 or not expected:
        raise ValueError("recall needs expected files and a positive cutoff")
    relevant = set(expected)
    unique = list(dict.fromkeys(ranked))
    return len(relevant.intersection(unique[:k])) / len(relevant)


def reciprocal_rank_fusion(
    rankings: Sequence[Sequence[str]], *, constant: int = 60
) -> list[str]:
    if type(constant) is not int or constant < 1:
        raise ValueError("rank fusion needs a positive constant")
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, path in enumerate(dict.fromkeys(ranking), 1):
            scores[path] = scores.get(path, 0.0) + 1.0 / (constant + rank)
    return sorted(scores, key=lambda path: (-scores[path], path))


def _validate_semantic_windows(spec: Any) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise ValueError("F6 requires [semantic_windows] with wordpiece settings")
    if spec.get("unit") != "wordpiece":
        raise ValueError("F6 semantic_windows.unit must be 'wordpiece'")
    body_tokens = spec.get("body_tokens")
    overlap_tokens = spec.get("overlap_tokens")
    max_truncated_fraction = spec.get("max_truncated_fraction")
    if type(body_tokens) is not int or body_tokens < 1:
        raise ValueError("semantic_windows.body_tokens must be a positive integer")
    if (
        type(overlap_tokens) is not int
        or overlap_tokens < 0
        or overlap_tokens >= body_tokens
    ):
        raise ValueError("semantic_windows.overlap_tokens must be in [0, body_tokens)")
    if (
        not isinstance(max_truncated_fraction, (int, float))
        or isinstance(max_truncated_fraction, bool)
        or not 0 < float(max_truncated_fraction) <= 1.0
    ):
        raise ValueError("semantic_windows.max_truncated_fraction must be in (0, 1]")
    return {
        "unit": "wordpiece",
        "body_tokens": body_tokens,
        "overlap_tokens": overlap_tokens,
        "stride_tokens": body_tokens - overlap_tokens,
        "max_truncated_fraction": float(max_truncated_fraction),
    }


def token_windows(
    token_ids: Sequence[int], *, body_tokens: int, overlap_tokens: int
) -> list[list[int]]:
    """Slice WordPiece IDs into overlapping fixed-size windows without retokenizing."""
    if type(body_tokens) is not int or body_tokens < 1:
        raise ValueError("body_tokens must be a positive integer")
    if (
        type(overlap_tokens) is not int
        or overlap_tokens < 0
        or overlap_tokens >= body_tokens
    ):
        raise ValueError("overlap_tokens must be in [0, body_tokens)")
    ids = list(token_ids)
    if not ids:
        return []
    stride = body_tokens - overlap_tokens
    windows: list[list[int]] = []
    start = 0
    while start < len(ids):
        end = min(start + body_tokens, len(ids))
        windows.append(ids[start:end])
        if end >= len(ids):
            break
        start += stride
    return windows


def wrap_token_sequence(
    content_ids: Sequence[int], *, cls_id: int, sep_id: int, max_length: int
) -> tuple[list[int], int, bool]:
    """Wrap content token IDs with boundary tokens and track pre-truncation length."""
    if type(max_length) is not int or max_length < 2:
        raise ValueError("max_length must be an integer >= 2")
    raw_length = len(content_ids) + 2
    truncated = raw_length > max_length
    kept = list(content_ids[: max_length - 2]) if truncated else list(content_ids)
    return [cls_id, *kept, sep_id], raw_length, truncated


def pad_token_batch(
    sequences: Sequence[Sequence[int]], *, pad_id: int
) -> dict[str, list[list[int]]]:
    """Right-pad a batch of wrapped token-ID sequences to the batch maximum length."""
    if not sequences:
        return {"input_ids": [], "attention_mask": [], "token_type_ids": []}
    width = max(len(sequence) for sequence in sequences)
    input_ids: list[list[int]] = []
    attention_mask: list[list[int]] = []
    token_type_ids: list[list[int]] = []
    for sequence in sequences:
        seq = list(sequence)
        pad_count = width - len(seq)
        input_ids.append([*seq, *([pad_id] * pad_count)])
        attention_mask.append([1] * len(seq) + [0] * pad_count)
        token_type_ids.append([0] * width)
    return {
        "input_ids": input_ids,
        "attention_mask": attention_mask,
        "token_type_ids": token_type_ids,
    }


def _verify_tokenizer_config(
    tokenizer_spec: dict[str, Any],
    *,
    cls_id: int | None,
    sep_id: int | None,
    pad_id: int | None,
) -> tuple[int, int, int]:
    """Verify [CLS], [SEP] and [PAD] IDs match the tokenizer post-processor template."""
    if type(cls_id) is not int or type(sep_id) is not int or type(pad_id) is not int:
        raise ValueError("tokenizer must define integer IDs for [CLS], [SEP], [PAD]")
    post_processor = tokenizer_spec.get("post_processor")
    if not isinstance(post_processor, dict):
        raise ValueError("tokenizer.json is missing post_processor configuration")
    pp_type = post_processor.get("type")
    if pp_type == "TemplateProcessing":
        expected_single = [
            {"SpecialToken": {"id": "[CLS]", "type_id": 0}},
            {"Sequence": {"id": "A", "type_id": 0}},
            {"SpecialToken": {"id": "[SEP]", "type_id": 0}},
        ]
        if post_processor.get("single") != expected_single:
            raise ValueError(
                "tokenizer single-sequence template does not match [CLS] $A [SEP]"
            )
        special_tokens = post_processor.get("special_tokens", {})
        if special_tokens.get("[CLS]", {}).get("ids") != [cls_id] or special_tokens.get(
            "[SEP]", {}
        ).get("ids") != [sep_id]:
            raise ValueError(
                "tokenizer post_processor boundary IDs differ from vocabulary IDs"
            )
    elif pp_type == "BertProcessing":
        if post_processor.get("cls") != ["[CLS]", cls_id] or post_processor.get(
            "sep"
        ) != ["[SEP]", sep_id]:
            raise ValueError(
                "tokenizer BertProcessing boundary IDs differ from vocabulary IDs"
            )
    else:
        raise ValueError(
            "tokenizer post_processor type is not TemplateProcessing or BertProcessing"
        )
    padding = tokenizer_spec.get("padding")
    if isinstance(padding, dict) and (
        padding.get("pad_id") != pad_id
        or padding.get("pad_token") != "[PAD]"
        or padding.get("pad_type_id", 0) != 0
        or padding.get("direction", "Right") != "Right"
    ):
        raise ValueError("tokenizer padding settings do not match right-padding [PAD]")
    return cls_id, sep_id, pad_id


def _arm_recall(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, float]]:
    return {
        arm: {
            str(k): statistics.mean(row["recall"][arm][str(k)] for row in rows)
            for k in RECALL_CUTOFFS
        }
        for arm in ARMS
    }


def _cutoff_churn(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for k in RECALL_CUTOFFS:
        key = str(k)
        gained = sorted(
            row["id"]
            for row in rows
            if row["recall"]["hybrid"][key] > row["recall"]["lexical"][key]
        )
        lost = sorted(
            row["id"]
            for row in rows
            if row["recall"]["hybrid"][key] < row["recall"]["lexical"][key]
        )
        result[key] = {
            "gained": gained,
            "lost": lost,
            "gained_count": len(gained),
            "lost_count": len(lost),
            "net": len(gained) - len(lost),
        }
    return result


def _macro_summary(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    repositories = sorted({row["repository"] for row in rows})
    grouped = {
        repository: [row for row in rows if row["repository"] == repository]
        for repository in repositories
    }
    per_repo_recall = {
        repository: _arm_recall(subset) for repository, subset in grouped.items()
    }
    macro_recall = {
        arm: {
            str(k): statistics.mean(
                per_repo_recall[repository][arm][str(k)] for repository in repositories
            )
            for k in RECALL_CUTOFFS
        }
        for arm in ARMS
    }
    return {
        "recall": macro_recall,
        "churn": _cutoff_churn(rows),
    }


def _close(left: float | None, right: float | None, *, tol: float = 1e-12) -> bool:
    if left is None or right is None:
        return left is right
    return abs(left - right) <= tol


def gate_decision(
    rows: Sequence[dict[str, Any]],
    gate: dict[str, Any],
    *,
    validity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply the predeclared corpus-specific gate without dropping failed queries."""
    repositories = sorted({row["repository"] for row in rows})
    grouped = {
        repository: [row for row in rows if row["repository"] == repository]
        for repository in repositories
    }
    per_repository = {
        repository: {
            "queries": len(subset),
            "delta_at_10": statistics.mean(
                row["recall"]["hybrid"]["10"] - row["recall"]["lexical"]["10"]
                for row in subset
            ),
            "delta_at_5": statistics.mean(
                row["recall"]["hybrid"]["5"] - row["recall"]["lexical"]["5"]
                for row in subset
            ),
        }
        for repository, subset in grouped.items()
    }
    deltas = {
        repository: [
            row["recall"]["hybrid"]["10"] - row["recall"]["lexical"]["10"]
            for row in subset
        ]
        for repository, subset in grouped.items()
    }
    randomizer = random.Random(gate["bootstrap_seed"])
    bootstrap = (
        sorted(
            statistics.mean(
                statistics.mean(randomizer.choices(values, k=len(values)))
                for values in deltas.values()
            )
            for _ in range(gate["bootstrap_samples"])
        )
        if deltas
        else []
    )
    lower = bootstrap[int(len(bootstrap) * 0.025)] if bootstrap else None
    upper = (
        bootstrap[min(len(bootstrap) - 1, int(len(bootstrap) * 0.975))]
        if bootstrap
        else None
    )
    macro_delta = (
        statistics.mean(record["delta_at_10"] for record in per_repository.values())
        if per_repository
        else None
    )
    opened = bool(
        len(repositories) >= 2
        and macro_delta is not None
        and macro_delta >= gate["minimum_macro_delta_at_10"]
        and lower is not None
        and lower > 0
        and all(
            record["queries"] >= gate["minimum_queries_per_repository"]
            and record["delta_at_10"] >= gate["minimum_repository_delta_at_10"]
            and record["delta_at_5"] >= 0
            for record in per_repository.values()
        )
    )
    result: dict[str, Any] = {
        "decision": "go" if opened else "no-go",
        "macro_delta_at_10": macro_delta,
        "paired_stratified_bootstrap_95_percent": [lower, upper],
        "repositories": per_repository,
        "thresholds": gate,
    }
    if validity is None:
        return result

    validity_repos = validity.get("repositories")
    if not isinstance(validity_repos, dict) or set(validity_repos) != set(repositories):
        raise ValueError("validity repositories must match scored repositories")
    min_headroom = float(
        validity.get("minimum_headroom_at_10", MINIMUM_F6_HEADROOM_AT_10)
    )
    max_truncated = float(validity["max_truncated_fraction"])
    reasons: list[str] = []
    normalized_repos: dict[str, Any] = {}
    for repository in repositories:
        repo_validity = validity_repos[repository]
        actual_headroom = statistics.mean(
            1.0 - row["recall"]["lexical"]["10"] for row in grouped[repository]
        )
        if "lexical_headroom_at_10" in repo_validity and not _close(
            float(repo_validity["lexical_headroom_at_10"]), actual_headroom
        ):
            raise ValueError(
                f"{repository}: supplied lexical_headroom_at_10 disagrees with rows"
            )
        if "token_windows" in repo_validity and "truncated_chunks" in repo_validity:
            windows_count = int(repo_validity["token_windows"])
            truncated_chunks = int(repo_validity["truncated_chunks"])
            if windows_count <= 0:
                trunc_fraction = 1.0
                reasons.append(f"{repository}: zero token windows")
            else:
                trunc_fraction = truncated_chunks / windows_count
            if "chunk_truncation_fraction" in repo_validity and not _close(
                float(repo_validity["chunk_truncation_fraction"]), trunc_fraction
            ):
                raise ValueError(
                    f"{repository}: supplied chunk_truncation_fraction is inconsistent"
                )
        else:
            windows_count = repo_validity.get("token_windows")
            truncated_chunks = repo_validity.get("truncated_chunks")
            trunc_fraction = float(repo_validity["chunk_truncation_fraction"])
        truncated_queries = int(repo_validity.get("truncated_queries", 0))
        if actual_headroom < min_headroom:
            reasons.append(
                f"{repository}: lexical Recall@10 headroom {actual_headroom:.4f} "
                f"< {min_headroom:.4f}"
            )
        if trunc_fraction >= max_truncated:
            reasons.append(
                f"{repository}: chunk truncation fraction {trunc_fraction:.4f} "
                f">= {max_truncated:.4f}"
            )
        if truncated_queries > 0:
            reasons.append(f"{repository}: {truncated_queries} truncated query(ies)")
        normalized_repos[repository] = {
            "lexical_headroom_at_10": actual_headroom,
            "token_windows": windows_count,
            "truncated_chunks": truncated_chunks,
            "chunk_truncation_fraction": trunc_fraction,
            "truncated_queries": truncated_queries,
        }
    valid = not reasons
    result["decision"] = ("go" if opened else "no-go") if valid else "inconclusive"
    result["thresholds_met"] = opened
    result["valid"] = valid
    result["inconclusive_reasons"] = reasons
    result["validity"] = {
        "minimum_headroom_at_10": min_headroom,
        "max_truncated_fraction": max_truncated,
        "repositories": normalized_repos,
    }
    return result


def verify_frozen_lexical(
    live: dict[str, Any],
    frozen: dict[str, Any],
    *,
    query_file_sha256: str | None = None,
) -> None:
    """Fail fast if a live lexical preflight differs from the frozen draw report."""
    if frozen.get("version") != live.get("version"):
        raise ValueError(
            f"frozen lexical version mismatch: {frozen.get('version')!r} "
            f"!= {live.get('version')!r}"
        )
    if frozen.get("phase") != "lexical-preflight":
        raise ValueError("frozen lexical report must have phase 'lexical-preflight'")
    if (
        query_file_sha256 is not None
        and "query_file_sha256" in frozen
        and frozen["query_file_sha256"] != query_file_sha256
    ):
        raise ValueError(
            "frozen lexical query_file_sha256 differs from consumed manifest"
        )
    frozen_repos = frozen.get("repositories")
    live_repos = live.get("repositories")
    if not isinstance(frozen_repos, dict) or not isinstance(live_repos, dict):
        raise ValueError("lexical preflight report is missing repositories")
    if set(frozen_repos) != set(live_repos):
        raise ValueError("frozen lexical repositories differ from live preflight")
    for label in sorted(live_repos):
        live_repo = live_repos[label]
        frozen_repo = frozen_repos[label]
        for field in (
            "revision",
            "manifest_sha256",
            "files",
            "bytes",
            "lines",
            "excluded",
            "pool_size",
            "selected",
        ):
            if live_repo.get(field) != frozen_repo.get(field):
                raise ValueError(
                    f"frozen lexical mismatch for {label}.{field}: "
                    f"live={live_repo.get(field)!r} frozen={frozen_repo.get(field)!r}"
                )
        for field in ("pool_hits_at_10", "selected_hits_at_10", "selected_headroom"):
            if not _close(float(live_repo[field]), float(frozen_repo[field])):
                raise ValueError(
                    f"frozen lexical mismatch for {label}.{field}: "
                    f"live={live_repo[field]!r} frozen={frozen_repo[field]!r}"
                )
        live_pool = {item["id"]: item for item in live_repo["pool"]}
        frozen_pool = {item["id"]: item for item in frozen_repo["pool"]}
        if len(live_pool) != len(live_repo["pool"]) or set(live_pool) != set(
            frozen_pool
        ):
            raise ValueError(f"frozen lexical pool IDs mismatch for {label}")
        for qid in sorted(live_pool):
            live_item = live_pool[qid]
            frozen_item = frozen_pool[qid]
            if live_item["lexical_file_rank"] != frozen_item["lexical_file_rank"]:
                raise ValueError(
                    f"frozen lexical rank mismatch for {label}/{qid}: "
                    f"live={live_item['lexical_file_rank']!r} "
                    f"frozen={frozen_item['lexical_file_rank']!r}"
                )
            if not _close(
                float(live_item["recall_at_10"]), float(frozen_item["recall_at_10"])
            ):
                raise ValueError(
                    f"frozen lexical recall_at_10 mismatch for {label}/{qid}"
                )
            if live_item["evidence"] != frozen_item["evidence"]:
                raise ValueError(f"frozen lexical evidence mismatch for {label}/{qid}")


def recalculate_report(report: dict[str, Any]) -> dict[str, Any]:
    """Independently recompute all scores, churn, CI and gate from per-query ranks."""
    mismatches: list[str] = []
    rows = report["queries"]
    version = report.get("version")
    recomputed_rows: list[dict[str, Any]] = []
    for row in rows:
        expected = row["expected"]
        rankings = row["rankings"]
        recomputed_recall: dict[str, dict[str, float]] = {}
        for arm in ARMS:
            recomputed_recall[arm] = {}
            for k in RECALL_CUTOFFS:
                key = str(k)
                actual = recall_at_k(expected, rankings[arm], k)
                recomputed_recall[arm][key] = actual
                recorded = row["recall"][arm][key]
                if not _close(actual, recorded):
                    mismatches.append(
                        f"query {row['id']} recall.{arm}.{key}: "
                        f"recorded={recorded!r} recomputed={actual!r}"
                    )
        if (
            version == 2
            and "rrf_constant" in report
            and "file_result_limit_per_arm" in report
        ):
            fused = reciprocal_rank_fusion(
                [rankings["lexical"], rankings["semantic"]],
                constant=report["rrf_constant"],
            )[: report["file_result_limit_per_arm"]]
            if rankings["hybrid"] != fused:
                mismatches.append(
                    f"query {row['id']} rankings.hybrid disagrees with RRF fusion"
                )
        recomputed_rows.append(
            {
                "id": row["id"],
                "repository": row["repository"],
                "expected": expected,
                "rankings": rankings,
                "recall": recomputed_recall,
            }
        )

    repositories = sorted({row["repository"] for row in recomputed_rows})
    grouped = {
        repository: [row for row in recomputed_rows if row["repository"] == repository]
        for repository in repositories
    }
    recorded_repos = report.get("repositories", {})
    recomputed_repos: dict[str, Any] = {}
    for repository in repositories:
        subset = grouped[repository]
        repo_recall = _arm_recall(subset)
        repo_churn = _cutoff_churn(subset)
        headroom = statistics.mean(
            1.0 - row["recall"]["lexical"]["10"] for row in subset
        )
        recomputed_repos[repository] = {
            "queries": len(subset),
            "recall": repo_recall,
            "churn": repo_churn,
            "lexical_headroom_at_10": headroom,
        }
        recorded_repo = recorded_repos.get(repository)
        if recorded_repo is None:
            mismatches.append(f"repositories.{repository} missing from report")
            continue
        if recorded_repo.get("queries") != len(subset):
            mismatches.append(
                f"repositories.{repository}.queries: "
                f"recorded={recorded_repo.get('queries')!r} recomputed={len(subset)!r}"
            )
        for arm in ARMS:
            for k in RECALL_CUTOFFS:
                key = str(k)
                actual = repo_recall[arm][key]
                recorded = recorded_repo["recall"][arm][key]
                if not _close(actual, recorded):
                    mismatches.append(
                        f"repositories.{repository}.recall.{arm}.{key}: "
                        f"recorded={recorded!r} recomputed={actual!r}"
                    )
        if "churn" in recorded_repo and recorded_repo["churn"] != repo_churn:
            mismatches.append(
                f"repositories.{repository}.churn: "
                f"recorded={recorded_repo['churn']!r} recomputed={repo_churn!r}"
            )
        if "lexical_headroom_at_10" in recorded_repo and not _close(
            recorded_repo["lexical_headroom_at_10"], headroom
        ):
            mismatches.append(
                f"repositories.{repository}.lexical_headroom_at_10: "
                f"recorded={recorded_repo['lexical_headroom_at_10']!r} "
                f"recomputed={headroom!r}"
            )
        if version == 2 and "token_windows" in recorded_repo:
            windows_count = recorded_repo["token_windows"]
            truncated_chunks = recorded_repo["truncated_chunks"]
            trunc_fraction = (
                truncated_chunks / windows_count if windows_count > 0 else 1.0
            )
            recomputed_repos[repository]["chunk_truncation_fraction"] = trunc_fraction
            if "chunk_truncation_fraction" in recorded_repo and not _close(
                recorded_repo["chunk_truncation_fraction"], trunc_fraction
            ):
                mismatches.append(
                    f"repositories.{repository}.chunk_truncation_fraction: "
                    f"recorded={recorded_repo['chunk_truncation_fraction']!r} "
                    f"recomputed={trunc_fraction!r}"
                )

    recomputed_macro = _macro_summary(recomputed_rows)
    if "macro" in report:
        recorded_macro = report["macro"]
        for arm in ARMS:
            for k in RECALL_CUTOFFS:
                key = str(k)
                actual = recomputed_macro["recall"][arm][key]
                recorded = recorded_macro["recall"][arm][key]
                if not _close(actual, recorded):
                    mismatches.append(
                        f"macro.recall.{arm}.{key}: "
                        f"recorded={recorded!r} recomputed={actual!r}"
                    )
        if recorded_macro.get("churn") != recomputed_macro["churn"]:
            mismatches.append(
                f"macro.churn: recorded={recorded_macro.get('churn')!r} "
                f"recomputed={recomputed_macro['churn']!r}"
            )

    recorded_gate = report["f4_gate"]
    validity: dict[str, Any] | None = None
    if version == 2 or "validity" in recorded_gate:
        min_headroom = float(
            recorded_gate.get("validity", {}).get(
                "minimum_headroom_at_10", MINIMUM_F6_HEADROOM_AT_10
            )
        )
        max_truncated = float(
            report.get("semantic_windows", {}).get(
                "max_truncated_fraction",
                recorded_gate.get("validity", {}).get("max_truncated_fraction", 0.05),
            )
        )
        validity = {
            "minimum_headroom_at_10": min_headroom,
            "max_truncated_fraction": max_truncated,
            "repositories": {
                repository: {
                    "token_windows": recorded_repos[repository]["token_windows"],
                    "truncated_chunks": recorded_repos[repository]["truncated_chunks"],
                    "truncated_queries": recorded_repos[repository][
                        "truncated_queries"
                    ],
                }
                for repository in repositories
            },
        }
    recomputed_gate = gate_decision(
        recomputed_rows, recorded_gate["thresholds"], validity=validity
    )
    if recorded_gate.get("decision") != recomputed_gate["decision"]:
        mismatches.append(
            f"f4_gate.decision: recorded={recorded_gate.get('decision')!r} "
            f"recomputed={recomputed_gate['decision']!r}"
        )
    if not _close(
        recorded_gate.get("macro_delta_at_10"), recomputed_gate["macro_delta_at_10"]
    ):
        mismatches.append(
            f"f4_gate.macro_delta_at_10: "
            f"recorded={recorded_gate.get('macro_delta_at_10')!r} "
            f"recomputed={recomputed_gate['macro_delta_at_10']!r}"
        )
    recorded_ci = recorded_gate.get("paired_stratified_bootstrap_95_percent", [])
    recomputed_ci = recomputed_gate["paired_stratified_bootstrap_95_percent"]
    if len(recorded_ci) != 2 or not (
        _close(recorded_ci[0], recomputed_ci[0])
        and _close(recorded_ci[1], recomputed_ci[1])
    ):
        mismatches.append(
            f"f4_gate.paired_stratified_bootstrap_95_percent: "
            f"recorded={recorded_ci!r} recomputed={recomputed_ci!r}"
        )
    for repository in repositories:
        rec_repo_gate = recorded_gate["repositories"].get(repository, {})
        exp_repo_gate = recomputed_gate["repositories"][repository]
        if rec_repo_gate.get("queries") != exp_repo_gate["queries"]:
            mismatches.append(f"f4_gate.repositories.{repository}.queries mismatch")
        for field in ("delta_at_10", "delta_at_5"):
            if not _close(rec_repo_gate.get(field), exp_repo_gate[field]):
                mismatches.append(
                    f"f4_gate.repositories.{repository}.{field}: "
                    f"recorded={rec_repo_gate.get(field)!r} "
                    f"recomputed={exp_repo_gate[field]!r}"
                )
    if validity is not None:
        for field in ("valid", "thresholds_met", "inconclusive_reasons"):
            if recorded_gate.get(field) != recomputed_gate[field]:
                mismatches.append(
                    f"f4_gate.{field}: recorded={recorded_gate.get(field)!r} "
                    f"recomputed={recomputed_gate[field]!r}"
                )
    return {
        "ok": not mismatches,
        "mismatches": mismatches,
        "repositories": recomputed_repos,
        "macro": recomputed_macro,
        "f4_gate": recomputed_gate,
    }


def _git(root: Path, *arguments: str, data: bytes | None = None) -> bytes:
    environment = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    return subprocess.run(
        ["git", "-c", "core.hooksPath=" + os.devnull, "-C", str(root), *arguments],
        input=data,
        capture_output=True,
        env=environment,
        check=True,
        timeout=120,
    ).stdout


def corpus(
    root: Path, revision: str, prefix: str
) -> tuple[dict[str, tuple[str, bytes]], dict[str, Any]]:
    """Read only bounded, pinned regular Python blobs through one batch process."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
        raise ValueError("the corpus must name a full immutable Git revision")
    from llm_cli.agent.source_policy import contains_secret_material

    entries = []
    byte_count = 0
    excluded = 0
    for raw in _git(root, "ls-tree", "-r", "-l", "-z", revision).split(b"\0"):
        if not raw:
            continue
        head, path_bytes = raw.split(b"\t", 1)
        mode, kind, oid, size = head.decode("ascii").split()
        path = path_bytes.decode("utf-8")
        if (
            not path.startswith(prefix)
            or not path.endswith(".py")
            or kind != "blob"
            or mode not in {"100644", "100755"}
        ):
            continue
        if (
            Path(path).is_absolute()
            or ".." in Path(path).parts
            or int(size) > 1024 * 1024
        ):
            excluded += 1
            continue
        entries.append((path, mode, oid, int(size)))
        byte_count += int(size)
    if len(entries) > 20000 or byte_count > 64 * 1024 * 1024:
        raise ValueError("experiment corpus exceeds the unchanged lexical bounds")
    output = _git(
        root,
        "cat-file",
        "--batch",
        data="".join(oid + "\n" for _, _, oid, _ in entries).encode(),
    )
    cursor = 0
    documents = {}
    for path, mode, oid, size in entries:
        end = output.index(b"\n", cursor)
        header = output[cursor:end].decode().split()
        if header != [oid, "blob", str(size)]:
            raise ValueError("Git batch result does not match its pinned manifest")
        body = output[end + 1 : end + 1 + size]
        cursor = end + size + 2
        if output[cursor - 1 : cursor] != b"\n" or len(body) != size:
            raise ValueError("Git batch body is incomplete")
        try:
            body.decode("utf-8")
        except UnicodeError:
            excluded += 1
            continue
        if contains_secret_material(body):
            excluded += 1
            continue
        documents[path] = (mode, body)
    if cursor != len(output):
        raise ValueError("Git batch returned bytes outside the pinned blob manifest")
    manifest = hashlib.sha256()
    for path, (mode, body) in sorted(documents.items()):
        manifest.update(path.encode() + b"\0" + mode.encode() + b"\0")
        manifest.update(hashlib.sha256(body).digest())
    return documents, {
        "manifest_sha256": manifest.hexdigest(),
        "files": len(documents),
        "bytes": sum(len(body) for _, body in documents.values()),
        "lines": sum(len(body.splitlines()) for _, body in documents.values()),
        "excluded": excluded,
    }


def _model_files(config: dict[str, Any], directory: Path) -> dict[str, Any]:
    """Verify the pinned public file identities before loading executable graphs."""
    result = {}
    for name, expected in config["model_files"].items():
        if name not in {"tokenizer.json", "onnx/model.onnx"}:
            raise ValueError("unexpected local model file")
        path = directory / name
        if path.stat().st_size != expected["bytes"]:
            raise ValueError("local model file has an unexpected size")
        digest = hashlib.sha256()
        git_digest = hashlib.sha1()  # Git object identity, not authentication.
        git_digest.update(f"blob {expected['bytes']}\0".encode())
        with path.open("rb") as handle:
            while block := handle.read(1024 * 1024):
                digest.update(block)
                git_digest.update(block)
        identity = {"sha256": digest.hexdigest(), "bytes": expected["bytes"]}
        if "sha256" in expected and identity["sha256"] != expected["sha256"]:
            raise ValueError("local model content differs from its pinned revision")
        if "git_blob" in expected and git_digest.hexdigest() != expected["git_blob"]:
            raise ValueError("local tokenizer differs from its pinned Git blob")
        result[name] = identity
    if set(result) != {"tokenizer.json", "onnx/model.onnx"}:
        raise ValueError("both pinned local model files are required")
    return result


def _source_symbols(node: ast.AST, prefix: str = "") -> Iterator[tuple[str, Any]]:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            name = prefix + child.name
            yield name, child
            yield from _source_symbols(child, name + ".")


def _ground_truth(
    query: dict[str, Any], source: dict[str, tuple[str, bytes]]
) -> list[dict[str, Any]]:
    """Validate source anchors without importing or executing either corpus."""
    evidence = []
    for anchor in query["evidence"]:
        path, separator, symbol = anchor.partition("::")
        if not separator or path not in query["expected"]:
            raise ValueError("ground truth must point into an expected answer file")
        tree = ast.parse(source[path][1].decode("utf-8"))
        found = [node for name, node in _source_symbols(tree) if name == symbol]
        if len(found) != 1:
            raise ValueError("ground-truth source symbol is missing or ambiguous")
        evidence.append(
            {
                "path": path,
                "symbol": symbol,
                "start_line": found[0].lineno,
                "end_line": found[0].end_lineno,
                "file_sha256": hashlib.sha256(source[path][1]).hexdigest(),
            }
        )
    if {item["path"] for item in evidence} != set(query["expected"]):
        raise ValueError("every expected answer file needs an inspected source anchor")
    return evidence


class LocalEncoder:
    def __init__(self, model: Path, maximum: int) -> None:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.np = np
        self.maximum = maximum
        tokenizer_path = model / "tokenizer.json"
        tokenizer_spec = json.loads(tokenizer_path.read_text(encoding="utf-8"))
        self.tokenizer = Tokenizer.from_file(str(tokenizer_path))
        self.tokenizer.enable_truncation(max_length=maximum)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        self.raw_tokenizer = Tokenizer.from_file(str(tokenizer_path))
        self.raw_tokenizer.no_truncation()
        self.raw_tokenizer.no_padding()
        self.cls_id, self.sep_id, self.pad_id = _verify_tokenizer_config(
            tokenizer_spec,
            cls_id=self.raw_tokenizer.token_to_id("[CLS]"),
            sep_id=self.raw_tokenizer.token_to_id("[SEP]"),
            pad_id=self.raw_tokenizer.token_to_id("[PAD]"),
        )
        probe_raw = self.raw_tokenizer.encode("test", add_special_tokens=False)
        probe_special = self.raw_tokenizer.encode("test", add_special_tokens=True)
        if (
            probe_special.ids != [self.cls_id, *probe_raw.ids, self.sep_id]
            or any(value != 0 for value in probe_special.type_ids)
            or probe_special.attention_mask != [1] * len(probe_special.ids)
        ):
            raise ValueError(
                "tokenizer special-token wrapping does not match [CLS] ... [SEP]"
            )
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(model / "onnx/model.onnx"),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self.inputs = {item.name for item in self.session.get_inputs()}
        self.truncated = 0

    def _run_batch(
        self,
        input_ids: Sequence[Sequence[int]],
        attention_mask: Sequence[Sequence[int]],
        token_type_ids: Sequence[Sequence[int]],
    ) -> Any:
        np = self.np
        values = {
            "input_ids": np.asarray(input_ids, dtype=np.int64),
            "attention_mask": np.asarray(attention_mask, dtype=np.int64),
            "token_type_ids": np.asarray(token_type_ids, dtype=np.int64),
        }
        vectors = self.session.run(
            None,
            {name: value for name, value in values.items() if name in self.inputs},
        )[0]
        if vectors.shape != (*values["input_ids"].shape, 384):
            raise ValueError(
                "local model output is not token embeddings of dimension384"
            )
        mask = values["attention_mask"][:, :, None].astype(np.float32)
        pooled = (vectors * mask).sum(axis=1) / np.maximum(mask.sum(axis=1), 1e-9)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        if not np.all(np.isfinite(pooled)) or np.any(norms <= 0):
            raise ValueError("embedding output is not finite and nonzero")
        return (pooled / norms).astype(np.float32)

    def encode(self, texts: Sequence[str]) -> Any:
        np = self.np
        batches = []
        for offset in range(0, len(texts), EMBEDDING_BATCH_SIZE):
            encoded = self.tokenizer.encode_batch(
                list(texts[offset : offset + EMBEDDING_BATCH_SIZE])
            )
            self.truncated += sum(bool(item.overflowing) for item in encoded)
            batches.append(
                self._run_batch(
                    [item.ids for item in encoded],
                    [item.attention_mask for item in encoded],
                    [item.type_ids for item in encoded],
                )
            )
        return (
            np.concatenate(batches) if batches else np.empty((0, 384), dtype=np.float32)
        )

    def tokenize_content(self, text: str) -> list[int]:
        encoded = self.raw_tokenizer.encode(text, add_special_tokens=False)
        if encoded.overflowing:
            raise ValueError("raw full-file tokenization unexpectedly truncated input")
        return list(encoded.ids)

    def encode_content_ids(
        self,
        sequences: Sequence[Sequence[int]],
        *,
        max_length: int | None = None,
        batch_size: int = EMBEDDING_BATCH_SIZE,
    ) -> tuple[Any, dict[str, int]]:
        np = self.np
        limit = self.maximum if max_length is None else max_length
        wrapped: list[list[int]] = []
        truncated = 0
        max_tokens = 0
        for content_ids in sequences:
            tokens, raw_length, was_truncated = wrap_token_sequence(
                content_ids,
                cls_id=self.cls_id,
                sep_id=self.sep_id,
                max_length=limit,
            )
            wrapped.append(tokens)
            max_tokens = max(max_tokens, raw_length)
            if was_truncated:
                truncated += 1
        self.truncated += truncated
        batches = []
        for offset in range(0, len(wrapped), batch_size):
            batch = pad_token_batch(
                wrapped[offset : offset + batch_size], pad_id=self.pad_id
            )
            batches.append(
                self._run_batch(
                    batch["input_ids"],
                    batch["attention_mask"],
                    batch["token_type_ids"],
                )
            )
        matrix = (
            np.concatenate(batches) if batches else np.empty((0, 384), dtype=np.float32)
        )
        return matrix, {
            "count": len(wrapped),
            "truncated": truncated,
            "max_tokens": max_tokens,
        }


def _lexical_index(
    directory: Path,
    source: dict[str, tuple[str, bytes]],
    source_id: str,
    checkout: str,
    revision: str,
) -> tuple[Any, float, int]:
    from llm_cli.knowledge.store import Document, KnowledgeStore
    from llm_cli.workspace.identity import ObjectKind, content_identity

    snapshot = directory / "source"
    snapshot.mkdir()
    _git(directory, "init", "--quiet", "--initial-branch", "main", str(snapshot))
    documents = {}
    for path, (mode, body) in sorted(source.items()):
        destination = snapshot / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(body)
        destination.chmod(0o755 if mode == "100755" else 0o644)
        identity = content_identity(ObjectKind.REGULAR, mode, body)
        text = body.decode("utf-8")
        documents[path] = Document(path, identity, mode, "git:" + revision, text)
    store = KnowledgeStore(directory / "knowledge.sqlite3")
    store.initialize()
    started = time.monotonic()
    summary = store.replace(
        source_id=source_id,
        checkout_id=checkout,
        root=snapshot,
        base_oid=revision,
        sequence=0,
        outbox_id=0,
        documents=documents,
        job_id="offline-build",
    )
    lexical_seconds = time.monotonic() - started
    return store, lexical_seconds, int(summary["chunks"])


def select_questions(rows: Sequence[dict[str, Any]], rule: dict[str, Any]) -> list[str]:
    """Stratified draw from one repository using only its product lexical arm."""
    if len({row["id"] for row in rows}) != len(rows):
        raise ValueError("duplicate question IDs")
    ordered = sorted(
        rows,
        key=lambda row: (
            hashlib.sha256((rule["salt"] + ":" + row["id"]).encode()).digest(),
            row["id"],
        ),
    )
    misses = [row["id"] for row in ordered if row["recall_at_10"] == 0]
    hits = [row["id"] for row in ordered if row["recall_at_10"] == 1]
    size, min_hits, min_misses = (
        rule["size"],
        rule["minimum_hits"],
        rule["minimum_misses"],
    )
    if (
        len(hits) + len(misses) != len(rows)
        or min_hits < 1
        or min_misses < 1
        or min_hits + min_misses > size
        or size > len(rows)
        or len(hits) < min_hits
        or len(misses) < min_misses
    ):
        raise ValueError("insufficient lexical hits or misses for the frozen draw")
    chosen = set(hits[:min_hits] + misses[:min_misses])
    for row in ordered:
        if len(chosen) == size:
            break
        chosen.add(row["id"])
    return sorted(chosen)


def _preflight_repository(
    label: str,
    spec: dict[str, Any],
    queries: Sequence[dict[str, Any]],
    source: dict[str, tuple[str, bytes]],
    census: dict[str, Any],
    config: dict[str, Any],
) -> tuple[
    dict[str, Any],
    dict[str, list[dict[str, Any]]],
    dict[str, list[str]],
    dict[str, float],
    float,
    int,
]:
    from llm_cli.knowledge.search import search

    source_id = hashlib.sha256((label + spec["revision"]).encode()).hexdigest()
    checkout = "offline-" + label
    pool: list[dict[str, Any]] = []
    evidence_by_id: dict[str, list[dict[str, Any]]] = {}
    lexical_rankings: dict[str, list[str]] = {}
    lexical_times: dict[str, float] = {}
    with tempfile.TemporaryDirectory(prefix="loupe-f6-preflight-") as temporary:
        store, lexical_build_seconds, lexical_chunks = _lexical_index(
            Path(temporary).resolve(), source, source_id, checkout, spec["revision"]
        )
        for q in queries:
            if len(q["expected"]) != 1:
                raise ValueError("F6 requires a single reference answer file")
            if not set(q["expected"]) <= source.keys():
                raise ValueError(
                    "an expected file is absent from the eligible pinned corpus"
                )
            evidence = _ground_truth(q, source)
            started = time.monotonic()
            result = search(
                store, checkout, q["question"], limit=config["file_result_limit"]
            )
            elapsed = time.monotonic() - started
            if result.get("state") != "ready" or any(
                item.get("stale") for item in result["results"]
            ):
                raise ValueError("lexical snapshot was unavailable or stale")
            paths = list(dict.fromkeys(item["path"] for item in result["results"]))
            answer = q["expected"][0]
            evidence_by_id[q["id"]] = evidence
            lexical_rankings[q["id"]] = paths
            lexical_times[q["id"]] = elapsed
            pool.append(
                {
                    "id": q["id"],
                    "evidence": evidence,
                    "lexical_file_rank": paths.index(answer) + 1
                    if answer in paths
                    else None,
                    "recall_at_10": recall_at_k([answer], paths, 10),
                }
            )
    selected = select_questions(pool, config["selection"])
    selected_set = set(selected)
    selected_rows = [row for row in pool if row["id"] in selected_set]
    hits = sum(row["recall_at_10"] for row in selected_rows)
    repo_report = {
        "revision": spec["revision"],
        **census,
        "pool_size": len(pool),
        "pool_hits_at_10": sum(row["recall_at_10"] for row in pool),
        "selected": selected,
        "selected_hits_at_10": hits,
        "selected_headroom": (len(selected) - hits) / len(selected),
        "pool": pool,
    }
    return (
        repo_report,
        evidence_by_id,
        lexical_rankings,
        lexical_times,
        lexical_build_seconds,
        lexical_chunks,
    )


def prepare_f6(config: dict[str, Any], roots: dict[str, Path]) -> dict[str, Any]:
    if config["version"] != 2 or set(roots) != set(config["repositories"]):
        raise ValueError(
            "the lexical preflight needs the F6 config and both pinned repositories"
        )
    reports = {}
    if len({q["id"] for q in config["queries"]}) != len(config["queries"]):
        raise ValueError("question IDs must be unique across the pool")
    for label, spec in config["repositories"].items():
        source, census = corpus(roots[label], spec["revision"], spec["prefix"])
        queries = [q for q in config["queries"] if q["repository"] == label]
        repo_report, _, _, _, _, _ = _preflight_repository(
            label, spec, queries, source, census, config
        )
        reports[label] = repo_report
    return {
        "version": config["version"],
        "phase": "lexical-preflight",
        "repositories": reports,
    }


def _evaluate_f6(
    config: dict[str, Any],
    roots: dict[str, Path],
    model: Path,
    *,
    frozen_lexical: Path | dict[str, Any] | None = None,
    protocol_commit: str | None = None,
    query_file_sha256: str | None = None,
) -> dict[str, Any]:
    eval_started, eval_cpu = time.monotonic(), time.process_time()
    window_spec = _validate_semantic_windows(config.get("semantic_windows"))
    if "selection" not in config or not isinstance(config["selection"], dict):
        raise ValueError("F6 requires [selection] draw settings")
    if protocol_commit is not None and not re.fullmatch(
        r"[0-9a-f]{40}|[0-9a-f]{64}", protocol_commit
    ):
        raise ValueError("protocol commit must be a full immutable Git revision")
    pool = config["file_result_limit"]
    chunk_pool = config["chunk_candidate_pool"]
    max_wordpieces = config["max_wordpieces"]
    if type(pool) is not int or not 10 <= pool <= 20:
        raise ValueError(
            "file result limit must stay inside the product's twenty-file limit"
        )
    if chunk_pool != pool * 4:
        raise ValueError("chunk pool must mirror product lexical search oversampling")
    if type(max_wordpieces) is not int or max_wordpieces < 2:
        raise ValueError("max_wordpieces must be an integer >= 2")
    if set(roots) != set(config["repositories"]):
        raise ValueError("supply exactly the configured repositories")
    if len({query["id"] for query in config["queries"]}) != len(config["queries"]):
        raise ValueError("query IDs must be unique")

    prepared: dict[str, Any] = {}
    preflight_repos: dict[str, Any] = {}
    for label, specification in config["repositories"].items():
        pool_queries = [
            query for query in config["queries"] if query["repository"] == label
        ]
        started = time.monotonic()
        source, census = corpus(
            roots[label], specification["revision"], specification["prefix"]
        )
        source_seconds = time.monotonic() - started
        (
            repo_report,
            evidence_by_id,
            lexical_rankings,
            lexical_times,
            lexical_build_seconds,
            lexical_chunks,
        ) = _preflight_repository(
            label, specification, pool_queries, source, census, config
        )
        preflight_repos[label] = repo_report
        by_id = {q["id"]: q for q in pool_queries}
        selected_queries = [by_id[qid] for qid in repo_report["selected"]]
        prepared[label] = {
            "source": source,
            "census": census,
            "source_seconds": source_seconds,
            "pool_size": len(pool_queries),
            "selected_ids": repo_report["selected"],
            "selected_queries": selected_queries,
            "evidence": evidence_by_id,
            "lexical_rankings": lexical_rankings,
            "lexical_times": lexical_times,
            "lexical_build_seconds": lexical_build_seconds,
            "lexical_chunks": lexical_chunks,
        }
    if any(
        prepared["django"]["census"][unit] <= prepared["loupe"]["census"][unit]
        for unit in ("files", "bytes", "lines")
    ):
        raise ValueError(
            "the second public corpus must be larger by files, bytes and lines"
        )

    live_preflight = {
        "version": config["version"],
        "phase": "lexical-preflight",
        "repositories": preflight_repos,
    }
    frozen_meta: dict[str, Any] | None = None
    if frozen_lexical is not None:
        if isinstance(frozen_lexical, Path):
            frozen_bytes = frozen_lexical.read_bytes()
            frozen_data = json.loads(frozen_bytes.decode("utf-8"))
            frozen_meta = {
                "file": frozen_lexical.name,
                "sha256": hashlib.sha256(frozen_bytes).hexdigest(),
                "verified": True,
            }
        else:
            frozen_data = frozen_lexical
            frozen_meta = {"verified": True}
        verify_frozen_lexical(
            live_preflight, frozen_data, query_file_sha256=query_file_sha256
        )

    started = time.monotonic()
    model_files = _model_files(config, model)
    encoder = LocalEncoder(model, max_wordpieces)
    model_load_seconds = time.monotonic() - started

    rows: list[dict[str, Any]] = []
    measurements: dict[str, Any] = {}
    for label, specification in config["repositories"].items():
        data = prepared.pop(label)
        source = data["source"]
        selected_queries = data["selected_queries"]
        evidence_by_id = data["evidence"]
        lexical_rankings = data["lexical_rankings"]
        lexical_times = data["lexical_times"]

        tok_started, tok_cpu = time.monotonic(), time.process_time()
        window_token_ids: list[list[int]] = []
        window_paths: list[str] = []
        for path, (_mode, body) in sorted(source.items()):
            content_ids = encoder.tokenize_content(body.decode("utf-8"))
            for window in token_windows(
                content_ids,
                body_tokens=window_spec["body_tokens"],
                overlap_tokens=window_spec["overlap_tokens"],
            ):
                window_token_ids.append(window)
                window_paths.append(path)
        tokenization_seconds = time.monotonic() - tok_started
        tokenization_cpu_seconds = time.process_time() - tok_cpu

        started, cpu = time.monotonic(), time.process_time()
        vectors, chunk_stats = encoder.encode_content_ids(
            window_token_ids,
            max_length=max_wordpieces,
            batch_size=EMBEDDING_BATCH_SIZE,
        )
        embedding_seconds = time.monotonic() - started
        embedding_cpu_seconds = time.process_time() - cpu
        token_window_count = chunk_stats["count"]
        truncated_chunks = chunk_stats["truncated"]
        chunk_truncation_fraction = (
            truncated_chunks / token_window_count if token_window_count > 0 else 1.0
        )

        started, cpu = time.monotonic(), time.process_time()
        query_content_ids = [
            encoder.tokenize_content(query["question"]) for query in selected_queries
        ]
        query_vectors, query_stats = encoder.encode_content_ids(
            query_content_ids,
            max_length=max_wordpieces,
            batch_size=EMBEDDING_BATCH_SIZE,
        )
        query_embedding_seconds = time.monotonic() - started
        query_embedding_cpu_seconds = time.process_time() - cpu

        lexical_query_seconds = sum(
            lexical_times[query["id"]] for query in selected_queries
        )
        exact_query_seconds = 0.0
        repo_rows: list[dict[str, Any]] = []
        for query, query_vector in zip(selected_queries, query_vectors, strict=True):
            lexical = lexical_rankings[query["id"]]
            started = time.monotonic()
            scores = vectors @ query_vector
            indices = encoder.np.argsort(-scores, kind="stable")[:chunk_pool]
            semantic = list(
                dict.fromkeys(window_paths[int(index)] for index in indices)
            )[:pool]
            exact_query_seconds += time.monotonic() - started
            hybrid = reciprocal_rank_fusion(
                [lexical, semantic], constant=config["rrf_constant"]
            )
            ranked = {"lexical": lexical, "semantic": semantic, "hybrid": hybrid}
            row = {
                "id": query["id"],
                "repository": label,
                "question": query["question"],
                "expected": query["expected"],
                "evidence": evidence_by_id[query["id"]],
                "rankings": {arm: paths[:pool] for arm, paths in ranked.items()},
                "recall": {
                    arm: {
                        str(k): recall_at_k(query["expected"], paths, k)
                        for k in RECALL_CUTOFFS
                    }
                    for arm, paths in ranked.items()
                },
            }
            rows.append(row)
            repo_rows.append(row)

        lexical_headroom = statistics.mean(
            1.0 - row["recall"]["lexical"]["10"] for row in repo_rows
        )
        measurements[label] = {
            "repository": specification["url"],
            "revision": specification["revision"],
            "prefix": specification["prefix"],
            **data["census"],
            "lexical_chunks": data["lexical_chunks"],
            "chunks": token_window_count,
            "token_windows": token_window_count,
            "pool_queries": data["pool_size"],
            "selected_queries": data["selected_ids"],
            "queries": len(selected_queries),
            "lexical_headroom_at_10": lexical_headroom,
            "source_seconds": data["source_seconds"],
            "lexical_build_seconds": data["lexical_build_seconds"],
            "tokenization_seconds": tokenization_seconds,
            "tokenization_cpu_seconds": tokenization_cpu_seconds,
            "embedding_seconds": embedding_seconds,
            "embedding_cpu_seconds": embedding_cpu_seconds,
            "truncated_chunks": truncated_chunks,
            "chunk_truncation_fraction": chunk_truncation_fraction,
            "max_chunk_tokens": chunk_stats["max_tokens"],
            "query_embedding_seconds": query_embedding_seconds,
            "query_embedding_cpu_seconds": query_embedding_cpu_seconds,
            "truncated_queries": query_stats["truncated"],
            "max_query_tokens": query_stats["max_tokens"],
            "lexical_query_seconds": lexical_query_seconds,
            "exact_query_seconds": exact_query_seconds,
            "vector_bytes": int(vectors.nbytes),
            "recall": _arm_recall(repo_rows),
            "churn": _cutoff_churn(repo_rows),
        }

    macro = _macro_summary(rows)
    validity = {
        "minimum_headroom_at_10": MINIMUM_F6_HEADROOM_AT_10,
        "max_truncated_fraction": window_spec["max_truncated_fraction"],
        "repositories": {
            label: {
                "lexical_headroom_at_10": measurements[label]["lexical_headroom_at_10"],
                "token_windows": measurements[label]["token_windows"],
                "truncated_chunks": measurements[label]["truncated_chunks"],
                "chunk_truncation_fraction": measurements[label][
                    "chunk_truncation_fraction"
                ],
                "truncated_queries": measurements[label]["truncated_queries"],
            }
            for label in sorted(measurements)
        },
    }
    f4_gate = gate_decision(rows, config["gate"], validity=validity)
    elapsed_seconds = time.monotonic() - eval_started
    cpu_seconds = time.process_time() - eval_cpu
    report: dict[str, Any] = {
        "version": config["version"],
        "model": {
            "id": config["model_id"],
            "revision": config["model_revision"],
            "files": model_files,
            "dimensions": 384,
            "normalization": "L2",
            "pooling": "attention-masked mean",
            "task_type": "generic sentence similarity",
            "max_wordpieces": max_wordpieces,
            "load_seconds": model_load_seconds,
            "provider": "local ONNX CPU",
        },
        "semantic_windows": {
            **window_spec,
            "boundary_tokens": ["[CLS]", "[SEP]"],
            "boundary_token_ids": [encoder.cls_id, encoder.sep_id],
            "pad_token": "[PAD]",
            "pad_token_id": encoder.pad_id,
            "batch_size": EMBEDDING_BATCH_SIZE,
        },
        "selection": config["selection"],
        "hosted_embedding_requests": 0,
        "model_api_tokens": 0,
        "elapsed_seconds": elapsed_seconds,
        "cpu_seconds": cpu_seconds,
        "runtime": {
            "python": platform.python_version(),
            "system": platform.system(),
            "machine": platform.machine(),
            "packages": {
                name: importlib.metadata.version(name)
                for name in ("numpy", "onnxruntime", "tokenizers")
            },
        },
        "chunk_candidate_pool_per_arm": chunk_pool,
        "file_result_limit_per_arm": pool,
        "rrf_constant": config["rrf_constant"],
        "repositories": measurements,
        "macro": macro,
        "queries": rows,
        "f4_gate": f4_gate,
    }
    if protocol_commit is not None:
        report["protocol_commit"] = protocol_commit
    if frozen_meta is not None:
        report["frozen_lexical"] = frozen_meta
    verification = recalculate_report(report)
    if not verification["ok"]:
        raise ValueError(
            "internal report recalculation failed: "
            + "; ".join(verification["mismatches"])
        )
    return report


def evaluate(
    config: dict[str, Any],
    roots: dict[str, Path],
    model: Path,
    *,
    frozen_lexical: Path | dict[str, Any] | None = None,
    protocol_commit: str | None = None,
    query_file_sha256: str | None = None,
) -> dict[str, Any]:
    from llm_cli.knowledge.chunker import chunks
    from llm_cli.knowledge.search import search
    from llm_cli.workspace.identity import ObjectKind, content_identity

    version = config["version"]
    if version == 2:
        return _evaluate_f6(
            config,
            roots,
            model,
            frozen_lexical=frozen_lexical,
            protocol_commit=protocol_commit,
            query_file_sha256=query_file_sha256,
        )
    if version != 1:
        raise ValueError(f"unsupported retrieval evaluation config version: {version}")
    pool = config["file_result_limit"]
    chunk_pool = config["chunk_candidate_pool"]
    if type(pool) is not int or not 10 <= pool <= 20:
        raise ValueError(
            "file result limit must stay inside the product's twenty-file limit"
        )
    if chunk_pool != pool * 4:
        raise ValueError("chunk pool must mirror product lexical search oversampling")
    if set(roots) != set(config["repositories"]):
        raise ValueError("supply exactly the configured repositories")
    rows: list[dict[str, Any]] = []
    measurements: dict[str, Any] = {}
    prepared = {}
    if len({query["id"] for query in config["queries"]}) != len(config["queries"]):
        raise ValueError("query IDs must be unique")
    for label, specification in config["repositories"].items():
        queries = [query for query in config["queries"] if query["repository"] == label]
        if len(queries) < config["gate"]["minimum_queries_per_repository"]:
            raise ValueError("the predeclared per-repository query count is incomplete")
        started = time.monotonic()
        source, census = corpus(
            roots[label], specification["revision"], specification["prefix"]
        )
        for query in queries:
            if not query["expected"] or not set(query["expected"]) <= source.keys():
                raise ValueError(
                    "an expected file is absent from the eligible pinned corpus"
                )
        evidence = {query["id"]: _ground_truth(query, source) for query in queries}
        source_seconds = time.monotonic() - started
        prepared[label] = (source, census, evidence, queries, source_seconds)
    if any(
        prepared["django"][1][unit] <= prepared["loupe"][1][unit]
        for unit in ("files", "bytes", "lines")
    ):
        raise ValueError(
            "the second public corpus must be larger by files, bytes and lines"
        )
    started = time.monotonic()
    model_files = _model_files(config, model)
    encoder = LocalEncoder(model, config["max_wordpieces"])
    model_load_seconds = time.monotonic() - started
    for label, specification in config["repositories"].items():
        source, census, evidence, queries, source_seconds = prepared.pop(label)
        source_id = hashlib.sha256(
            (label + specification["revision"]).encode()
        ).hexdigest()
        checkout = "offline-" + label
        with tempfile.TemporaryDirectory(prefix="loupe-semantic-eval-") as temporary:
            directory = Path(temporary).resolve()
            store, lexical_seconds, _ = _lexical_index(
                directory, source, source_id, checkout, specification["revision"]
            )
            text_chunks: list[str] = []
            chunk_paths: list[str] = []
            for path, (mode, body) in sorted(source.items()):
                identity = content_identity(ObjectKind.REGULAR, mode, body)
                for part in chunks(source_id, path, identity, body.decode("utf-8")):
                    text_chunks.append(part.text)
                    chunk_paths.append(path)
            started, cpu = time.monotonic(), time.process_time()
            before = encoder.truncated
            vectors = encoder.encode(text_chunks)
            truncated_chunks = encoder.truncated - before
            embedding_seconds = time.monotonic() - started
            embedding_cpu_seconds = time.process_time() - cpu
            started, cpu = time.monotonic(), time.process_time()
            before = encoder.truncated
            query_vectors = encoder.encode([query["question"] for query in queries])
            query_embedding_seconds = time.monotonic() - started
            query_embedding_cpu_seconds = time.process_time() - cpu
            truncated_queries = encoder.truncated - before
            lexical_query_seconds = 0.0
            exact_query_seconds = 0.0
            for query, query_vector in zip(queries, query_vectors, strict=True):
                started = time.monotonic()
                lexical_result = search(store, checkout, query["question"], limit=pool)
                if lexical_result.get("state") != "ready":
                    raise ValueError("the real lexical index is not ready")
                lexical = list(
                    dict.fromkeys(item["path"] for item in lexical_result["results"])
                )
                lexical_query_seconds += time.monotonic() - started
                started = time.monotonic()
                scores = vectors @ query_vector
                indices = encoder.np.argsort(-scores, kind="stable")[:chunk_pool]
                semantic = list(
                    dict.fromkeys(chunk_paths[int(index)] for index in indices)
                )[:pool]
                exact_query_seconds += time.monotonic() - started
                hybrid = reciprocal_rank_fusion(
                    [lexical, semantic], constant=config["rrf_constant"]
                )
                ranked = {"lexical": lexical, "semantic": semantic, "hybrid": hybrid}
                rows.append(
                    {
                        "id": query["id"],
                        "repository": label,
                        "question": query["question"],
                        "expected": query["expected"],
                        "evidence": evidence[query["id"]],
                        "rankings": {arm: paths[:10] for arm, paths in ranked.items()},
                        "recall": {
                            arm: {
                                str(k): recall_at_k(query["expected"], paths, k)
                                for k in (5, 10)
                            }
                            for arm, paths in ranked.items()
                        },
                    }
                )
            measurements[label] = {
                "repository": specification["url"],
                "revision": specification["revision"],
                "prefix": specification["prefix"],
                **census,
                "chunks": len(text_chunks),
                "queries": len(queries),
                "source_seconds": source_seconds,
                "lexical_build_seconds": lexical_seconds,
                "embedding_seconds": embedding_seconds,
                "embedding_cpu_seconds": embedding_cpu_seconds,
                "truncated_chunks": truncated_chunks,
                "query_embedding_seconds": query_embedding_seconds,
                "query_embedding_cpu_seconds": query_embedding_cpu_seconds,
                "truncated_queries": truncated_queries,
                "lexical_query_seconds": lexical_query_seconds,
                "exact_query_seconds": exact_query_seconds,
                "vector_bytes": int(vectors.nbytes),
                "recall": {
                    arm: {
                        str(k): statistics.mean(
                            row["recall"][arm][str(k)]
                            for row in rows
                            if row["repository"] == label
                        )
                        for k in (5, 10)
                    }
                    for arm in ("lexical", "semantic", "hybrid")
                },
            }
    return {
        "version": config["version"],
        "model": {
            "id": config["model_id"],
            "revision": config["model_revision"],
            "files": model_files,
            "dimensions": 384,
            "normalization": "L2",
            "pooling": "attention-masked mean",
            "task_type": "generic sentence similarity",
            "max_wordpieces": config["max_wordpieces"],
            "load_seconds": model_load_seconds,
            "provider": "local ONNX CPU",
        },
        "hosted_embedding_requests": 0,
        "model_api_tokens": 0,
        "runtime": {
            "python": platform.python_version(),
            "system": platform.system(),
            "machine": platform.machine(),
            "packages": {
                name: importlib.metadata.version(name)
                for name in ("numpy", "onnxruntime", "tokenizers")
            },
        },
        "chunk_candidate_pool_per_arm": chunk_pool,
        "file_result_limit_per_arm": pool,
        "rrf_constant": config["rrf_constant"],
        "repositories": measurements,
        "queries": rows,
        "f4_gate": gate_decision(rows, config["gate"]),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--queries",
        type=Path,
        default=Path(__file__).with_name("semantic_retrieval.toml"),
    )
    parser.add_argument("--repo", action="append", default=[], metavar="NAME=PATH")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--model-dir", type=Path)
    mode.add_argument(
        "--lexical-only", action="store_true", help="verify the frozen F6 question draw"
    )
    parser.add_argument(
        "--frozen-lexical",
        type=Path,
        default=None,
        help="verify live lexical preflight against a frozen F6 lexical JSON report",
    )
    parser.add_argument(
        "--protocol-commit",
        type=str,
        default=None,
        help="Git commit hash containing the frozen protocol and question draw",
    )
    parser.add_argument("--out", required=True, type=Path)
    arguments = parser.parse_args()
    if arguments.out.exists():
        parser.error("refusing to replace an earlier measurement; choose a new output")
    roots = {}
    for value in arguments.repo:
        name, separator, path = value.partition("=")
        if not separator or name in roots:
            parser.error("each --repo must uniquely name NAME=PATH")
        roots[name] = Path(path).resolve(strict=True)
    query_bytes = arguments.queries.read_bytes()
    query_hash = hashlib.sha256(query_bytes).hexdigest()
    config = tomllib.loads(query_bytes.decode("utf-8"))
    script_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if arguments.lexical_only:
        document = prepare_f6(config, roots)
        if arguments.frozen_lexical is not None:
            frozen_data = json.loads(
                arguments.frozen_lexical.resolve(strict=True).read_text(
                    encoding="utf-8"
                )
            )
            verify_frozen_lexical(document, frozen_data, query_file_sha256=query_hash)
    elif arguments.frozen_lexical is not None or arguments.protocol_commit is not None:
        document = evaluate(
            config,
            roots,
            arguments.model_dir.resolve(strict=True),
            frozen_lexical=arguments.frozen_lexical.resolve(strict=True)
            if arguments.frozen_lexical is not None
            else None,
            protocol_commit=arguments.protocol_commit,
            query_file_sha256=query_hash,
        )
    else:
        document = evaluate(config, roots, arguments.model_dir.resolve(strict=True))
    document["query_file_sha256"] = query_hash
    document["script_sha256"] = script_hash
    arguments.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=arguments.out.parent,
        prefix="." + arguments.out.name + ".",
        suffix=".pending",
        delete=False,
    ) as handle:
        pending = Path(handle.name)
        try:
            handle.write(json.dumps(document, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            pending.unlink(missing_ok=True)
            raise
    try:
        # Another run can finish during evaluation. Never replace its evidence.
        os.link(pending, arguments.out)
    finally:
        pending.unlink(missing_ok=True)
    if arguments.lexical_only:
        print(
            json.dumps(
                {
                    name: {
                        key: report[key]
                        for key in (
                            "pool_size",
                            "pool_hits_at_10",
                            "selected_hits_at_10",
                            "selected_headroom",
                        )
                    }
                    for name, report in document["repositories"].items()
                },
                indent=2,
            )
        )
        return
    summary: dict[str, Any] = {
        "repositories": document["repositories"],
        "f4_gate": document["f4_gate"],
    }
    if "macro" in document:
        summary["macro"] = document["macro"]
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
