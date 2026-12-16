"""Subtitle dialogue matching engine using word n-gram containment & TF-IDF cosine.

Why containment + TF-IDF instead of naive bag-of-words:
  1. Extracting only the first ~150-200 subtitle cues of a multi-gigabyte video
     keeps scanning fast; n-gram *containment* (|file ∩ candidate| / |file|)
     is invariant to full transcript length.
  2. Within any multi-episode series or film franchise, recurring character and
     location names appear across many entries, whereas 4-word dialogue
     sequences uniquely identify a specific film or episode.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .metadata import TranscriptDoc

_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for", "of",
    "with", "is", "are", "was", "were", "be", "been", "being", "have", "has",
    "had", "do", "does", "did", "i", "you", "he", "she", "it", "we", "they",
    "me", "him", "her", "us", "them", "my", "your", "his", "its", "our", "their",
    "this", "that", "these", "those", "what", "who", "where", "when", "why", "how",
    "no", "yes", "not", "so", "just", "all", "can", "will", "would", "could",
    "should", "there", "here", "out", "up", "down", "now", "then", "well", "oh",
    "yeah", "okay", "ok", "hey", "uh", "um", "ah", "right", "know", "dont", "don't",
    "i'm", "you're", "it's", "that's", "we're", "they're", "he's", "she's",
}

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")


def normalize_tokens(text: str) -> List[str]:
    """Normalize subtitle/transcript text to lowercase word tokens."""
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    text = text.lower()
    return _TOKEN_RE.findall(text)


def build_ngrams(tokens: Sequence[str], n: int) -> List[Tuple[str, ...]]:
    if len(tokens) < n:
        return []
    return [tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)]


def select_distinctive_quotes(lines: Sequence[str], count: int = 5) -> List[str]:
    """Select the most distinctive dialogue lines for quote-based search.

    Prefers 5-10 word lines with high non-stopword ratio, skipping very early
    opening credits or recap lines when enough lines are available.
    """
    if not lines:
        return []

    pool = list(lines[5:]) if len(lines) > 25 else list(lines)

    scored: List[Tuple[float, str]] = []
    seen_norm: Set[str] = set()
    for raw in pool:
        line = re.sub(r"\s+", " ", raw).strip()
        tokens = normalize_tokens(line)
        n_tok = len(tokens)
        if n_tok < 4 or n_tok > 14:
            continue
        norm_key = " ".join(tokens)
        if norm_key in seen_norm:
            continue
        seen_norm.add(norm_key)

        content_words = [t for t in tokens if t not in _STOPWORDS and len(t) >= 3]
        if len(content_words) < 2:
            continue

        avg_word_len = sum(len(w) for w in content_words) / len(content_words)
        length_bonus = 1.0 if 5 <= n_tok <= 10 else 0.7
        words_raw = line.split()
        proper_nouns = sum(1 for w in words_raw[1:] if w and w[0].isupper() and w.isalpha())
        score = (len(content_words) * avg_word_len * length_bonus) + (proper_nouns * 3.0)
        scored.append((score, line))

    scored.sort(key=lambda item: item[0], reverse=True)
    chosen: List[str] = []
    chosen_token_sets: List[Set[str]] = []
    for _, quote in scored:
        qset = set(normalize_tokens(quote)) - _STOPWORDS
        if any(len(qset & prev) >= max(2, len(qset) - 1) for prev in chosen_token_sets):
            continue
        chosen.append(quote)
        chosen_token_sets.append(qset)
        if len(chosen) >= count:
            break
    return chosen


@dataclass
class MatchCandidateResult:
    doc: TranscriptDoc
    score: float
    containment_4gram: float
    containment_3gram: float
    cosine_2gram: float
    matched_phrases: List[str] = field(default_factory=list)


@dataclass
class IdentificationMatch:
    best: MatchCandidateResult
    runner_up: Optional[MatchCandidateResult]
    margin: float
    is_confident: bool


class TranscriptIndex:
    """In-memory n-gram & TF-IDF index over a corpus of candidate TranscriptDocs."""

    def __init__(self, docs: Iterable[TranscriptDoc]):
        self.docs: List[TranscriptDoc] = list(docs)
        self._doc_4grams: List[Set[Tuple[str, ...]]] = []
        self._doc_3grams: List[Set[Tuple[str, ...]]] = []
        self._doc_2gram_tf: List[Counter] = []
        self._idf_2gram: Dict[Tuple[str, ...], float] = {}
        self._doc_2gram_norm: List[float] = []
        self._build()

    def _build(self) -> None:
        df: Counter = Counter()
        for doc in self.docs:
            toks = normalize_tokens(doc.transcript_text)
            g4 = set(build_ngrams(toks, 4))
            g3 = set(build_ngrams(toks, 3))
            g2 = Counter(build_ngrams(toks, 2))
            self._doc_4grams.append(g4)
            self._doc_3grams.append(g3)
            self._doc_2gram_tf.append(g2)
            for bg in g2:
                df[bg] += 1

        n_docs = max(1, len(self.docs))
        self._idf_2gram = {
            bg: math.log((n_docs + 1.0) / (freq + 1.0)) + 1.0
            for bg, freq in df.items()
        }

        for g2 in self._doc_2gram_tf:
            sq_sum = 0.0
            for bg, tf in g2.items():
                w = (1.0 + math.log(tf)) * self._idf_2gram[bg]
                sq_sum += w * w
            self._doc_2gram_norm.append(math.sqrt(sq_sum) or 1.0)

    def match(
        self,
        media_lines: Sequence[str],
        min_confidence: float = 0.20,
        min_margin: float = 0.05,
    ) -> Optional[IdentificationMatch]:
        if not self.docs:
            return None

        query_text = "\n".join(media_lines)
        q_toks = normalize_tokens(query_text)
        if len(q_toks) < 6:
            return None

        q_4grams = set(build_ngrams(q_toks, 4))
        q_3grams = set(build_ngrams(q_toks, 3))
        q_2grams = Counter(build_ngrams(q_toks, 2))

        q_vec: Dict[Tuple[str, ...], float] = {}
        q_sq = 0.0
        for bg, tf in q_2grams.items():
            idf = self._idf_2gram.get(bg)
            if idf is None:
                continue
            w = (1.0 + math.log(tf)) * idf
            q_vec[bg] = w
            q_sq += w * w
        q_norm = math.sqrt(q_sq) or 1.0

        results: List[MatchCandidateResult] = []
        for idx, doc in enumerate(self.docs):
            d4 = self._doc_4grams[idx]
            d3 = self._doc_3grams[idx]
            d2 = self._doc_2gram_tf[idx]

            overlap_4 = q_4grams & d4
            c4 = (len(overlap_4) / len(q_4grams)) if q_4grams else 0.0

            overlap_3 = q_3grams & d3
            c3 = (len(overlap_3) / len(q_3grams)) if q_3grams else 0.0

            dot = 0.0
            for bg, qw in q_vec.items():
                dtf = d2.get(bg)
                if dtf:
                    dw = (1.0 + math.log(dtf)) * self._idf_2gram[bg]
                    dot += qw * dw
            cos2 = dot / (q_norm * self._doc_2gram_norm[idx])

            score = (0.55 * c4) + (0.25 * c3) + (0.20 * cos2)

            sample_phrases: List[str] = []
            if overlap_4:
                ranked_4 = sorted(
                    overlap_4,
                    key=lambda ng: sum(1 for w in ng if w not in _STOPWORDS and len(w) >= 4),
                    reverse=True,
                )
                for ng in ranked_4:
                    phrase = " ".join(ng)
                    if not any(phrase in existing or existing in phrase for existing in sample_phrases):
                        sample_phrases.append(phrase)
                    if len(sample_phrases) >= 3:
                        break

            results.append(
                MatchCandidateResult(
                    doc=doc,
                    score=score,
                    containment_4gram=c4,
                    containment_3gram=c3,
                    cosine_2gram=cos2,
                    matched_phrases=sample_phrases,
                )
            )

        results.sort(key=lambda r: r.score, reverse=True)
        best = results[0]
        runner_up = results[1] if len(results) > 1 else None
        margin = best.score - (runner_up.score if runner_up else 0.0)

        if runner_up is None:
            confident = best.score >= min_confidence
        else:
            confident = best.score >= min_confidence and margin >= min_margin

        return IdentificationMatch(
            best=best,
            runner_up=runner_up,
            margin=margin,
            is_confident=confident,
        )
