from .retrieval.near_duplicate import (
    _extract_comparison_text as _extract_comparison_text,
    _extract_embedding_text as _extract_embedding_text,
    _jaccard_similarity as _jaccard_similarity,
    _levenshtein_ratio as _levenshtein_ratio,
    _normalize_name as _normalize_name,
    check_near_duplicate as check_near_duplicate,
    check_near_duplicate_embedding as check_near_duplicate_embedding,
    suggest_merge as suggest_merge,
)
