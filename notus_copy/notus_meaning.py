"""What a line means, for Notus to file memories by and find them by.

Notus does not match words. Language reads a line and says, for each word,
which dictionary meanings (Open English WordNet senses) it can have, and what
part of speech it is. Notus works from those meanings:

- Each meaning reaches up through what it is a kind of ("a puppy" is a kind of
  dog, a dog a kind of canine, ...), and across to the same idea in another
  part of speech ("to name" and "a name").
- A memory is filed under every meaning its words reach, weaker the further up
  it had to go.
- Asking about something finds memories filed under what it means. Asking
  about something general finds the particular ones ("vehicle" finds "car");
  asking about something particular finds the general ones less strongly
  ("puppy" finds "dog"); two kinds of the same thing are related a little
  ("cat" and "dog").
- Names have no dictionary meaning; a name stands for the concept Shared
  Representation keeps for it.

Keys are "s:<synset id>" for a dictionary meaning and "c:<concept id>" for a
Shared Representation concept.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Tuple

# Parts of speech that carry what a line is about. Language labels each word;
# Notus goes by the label, never by the word.
CONTENT_KINDS = frozenset({"noun", "verb", "adjective", "adverb"})
NAME_KINDS = frozenset({"proper_noun"})

SENSES_PER_WORD = 12
# The dictionary lists a word's meanings most common first. Each later one is
# less likely what was meant, so it counts for less.
LESS_COMMON = 0.75
# How far up "is a kind of" a meaning reaches.
MAX_STEPS = 6
# What each step up keeps, on the memory's side and on the question's side.
# A question about something general should find the particular things
# filed under it; a particular question finds general memories less surely.
FILED_STEP = 0.85
ASKED_STEP = 0.6
# The same idea in another part of speech ("name" the verb and the noun).
SAME_IDEA = 0.85
# Kinds this general ("entity", "object", "act") say nothing about a line.
MIN_DEPTH = 4


def _wordnet():
    try:
        from lexicon.oewn_offline import get_wordnet
        return get_wordnet()
    except Exception:
        return None


@lru_cache(maxsize=20000)
def _commonness(lemma: str, pos: str) -> Tuple[str, ...]:
    """The meanings the dictionary has for this word, most common first."""
    wn = _wordnet()
    if wn is None or not lemma:
        return ()
    try:
        return tuple(str(s.id) for s in wn.synsets(lemma, pos=pos or None))
    except Exception:
        return ()


@lru_cache(maxsize=50000)
def _above(synset_id: str) -> Tuple[Tuple[str, int], ...]:
    """Everything this meaning is a kind of, with how many steps up."""
    wn = _wordnet()
    if wn is None:
        return ()
    try:
        start = wn.synset(synset_id)
    except Exception:
        return ()
    steps: Dict[str, int] = {}
    level = [start]
    for step in range(1, MAX_STEPS + 1):
        nxt = []
        for node in level:
            try:
                ups = list(node.hypernyms()) + list(node.relations().get("instance_hypernym", []))
            except Exception:
                ups = []
            for up in ups:
                try:
                    if up.min_depth() < MIN_DEPTH:
                        continue
                    uid = str(up.id)
                except Exception:
                    continue
                if uid not in steps:
                    steps[uid] = step
                    nxt.append(up)
        level = nxt
        if not level:
            break
    return tuple(steps.items())


@lru_cache(maxsize=50000)
def _same_idea(synset_id: str) -> Tuple[str, ...]:
    wn = _wordnet()
    if wn is None:
        return ()
    try:
        synset = wn.synset(synset_id)
        out = []
        for sense in synset.senses():
            for other in sense.get_related("derivation"):
                oid = str(other.synset().id)
                if oid != synset_id and oid not in out:
                    out.append(oid)
        return tuple(out)
    except Exception:
        return ()


def words_of(reading: Dict[str, Any],
             concept_of: Optional[Callable[[str], Optional[str]]] = None) -> List[Dict[str, float]]:
    """The meanings of each word in a line that says what it's about: for each
    such word, its meanings (key -> how likely Language thinks it is)."""
    words: List[Dict[str, float]] = []
    for token in reading.get("tokens") or []:
        if not isinstance(token, dict):
            continue
        kind = token.get("kind")
        if kind in NAME_KINDS:
            if concept_of is not None:
                cid = concept_of(str(token.get("lemma") or token.get("surface") or ""))
                if cid:
                    words.append({"c:" + cid: 1.0})
            continue
        if kind not in CONTENT_KINDS:
            continue
        senses = [s for s in (token.get("senses") or []) if isinstance(s, dict) and s.get("synset_id")]
        meanings: Dict[str, float] = {}
        lemma = str(token.get("lemma") or "")
        for given, sense in enumerate(senses[:SENSES_PER_WORD]):
            sid = str(sense["synset_id"])
            order = _commonness(lemma, str(sense.get("pos") or sid.rsplit("-", 1)[-1]))
            rank = order.index(sid) if sid in order else given
            weight = LESS_COMMON ** rank
            if weight > meanings.get("s:" + sid, 0.0):
                meanings["s:" + sid] = weight
            for other in _same_idea(sid):
                w = weight * SAME_IDEA
                if w > meanings.get("s:" + other, 0.0):
                    meanings["s:" + other] = w
        if meanings:
            words.append(meanings)
    return words


def _reach(word: Dict[str, float], step: float) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for key, weight in word.items():
        if weight > out.get(key, 0.0):
            out[key] = weight
        if not key.startswith("s:"):
            continue
        for up, steps in _above(key[2:]):
            w = weight * (step ** steps)
            k = "s:" + up
            if w > out.get(k, 0.0):
                out[k] = w
    return out


def filed_under(words: List[Dict[str, float]]) -> Dict[str, float]:
    """Every meaning a memory is filed under, and how strongly."""
    out: Dict[str, float] = {}
    for word in words:
        for key, weight in _reach(word, FILED_STEP).items():
            if weight > out.get(key, 0.0):
                out[key] = weight
    return out


def asked_about(words: List[Dict[str, float]]) -> List[Dict[str, float]]:
    """For each word of a question, the meanings it would find memories under."""
    return [_reach(word, ASKED_STEP) for word in words]


def closeness(asked: List[Dict[str, float]], filed: Dict[str, float]) -> float:
    """How much of what was asked about a memory is about, 0 to 1: for each
    thing asked about, how close the memory comes to it, averaged."""
    if not asked or not filed:
        return 0.0
    total = 0.0
    for word in asked:
        best = 0.0
        for key, weight in word.items():
            got = filed.get(key)
            if got and weight * got > best:
                best = weight * got
        total += best
    return total / len(asked)
