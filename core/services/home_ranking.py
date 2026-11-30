"""What the home page shows first, for one person.

Each candidate listing gets a score out of 100:

    interest 40  how much this person cares about its category (a parent
                 category counts half)
    nearby   20  in their governorate: delivery there is cheaper and faster
    quality  20  rating weighted by how many reviewed it, so one 5-star
                 review does not beat a hundred 4.8s
    fresh    20  a new item gets a lift that fades over two weeks, so the new
                 ones get seen at all

Then the list is spread out: no more than two in a row from one store, no
more than three of one category in any ten.

Kept free of the ORM so the arithmetic is testable on plain rows.
"""
import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

W_INTEREST, W_NEAR, W_QUALITY, W_FRESH = 40, 20, 20, 20

# Bayesian average: a listing with few reviews is pulled toward PRIOR_MEAN.
PRIOR_MEAN = 3.5
PRIOR_WEIGHT = 5
FRESH_DAYS = 14

MAX_SAME_STORE_IN_A_ROW = 2
CATEGORY_WINDOW = 10
MAX_SAME_CATEGORY_IN_WINDOW = 3


@dataclass
class Candidate:
    pk: int
    category_id: Optional[int]
    parent_category_id: Optional[int]
    owner_id: int
    rating: float
    reviews: int
    created_at: datetime
    governorate: str = ''
    score: float = 0.0


def bayes_rating(rating, reviews):
    reviews = max(0, reviews or 0)
    return (PRIOR_WEIGHT * PRIOR_MEAN + float(rating or 0) * reviews) / (PRIOR_WEIGHT + reviews)


def score(c, *, affinity, max_affinity, governorate, now):
    interest = 0.0
    if max_affinity > 0:
        own = affinity.get(c.category_id, 0)
        parent = affinity.get(c.parent_category_id, 0) / 2
        interest = min(1.0, max(own, parent) / max_affinity)

    if governorate:
        near = 1.0 if c.governorate == governorate else 0.0
    else:
        near = 0.5  # nobody's address known: no one gains or loses by it

    quality = bayes_rating(c.rating, c.reviews) / 5

    age_days = max(0.0, (now - c.created_at).total_seconds() / 86400)
    fresh = math.exp(-age_days / FRESH_DAYS)

    return (W_INTEREST * interest + W_NEAR * near
            + W_QUALITY * quality + W_FRESH * fresh)


def rank(candidates, *, affinity, governorate, now):
    """Best first. `affinity` maps category id → score."""
    max_affinity = max(affinity.values(), default=0)
    for c in candidates:
        c.score = score(c, affinity=affinity, max_affinity=max_affinity,
                        governorate=governorate, now=now)
    # Newest wins a tie, then the higher pk: a stable order across requests.
    return sorted(candidates, key=lambda c: (c.score, c.created_at, c.pk), reverse=True)


def _fits(c, out):
    tail = out[-MAX_SAME_STORE_IN_A_ROW:]
    if len(tail) == MAX_SAME_STORE_IN_A_ROW and all(x.owner_id == c.owner_id for x in tail):
        return False
    window = out[-(CATEGORY_WINDOW - 1):]
    same = sum(1 for x in window if x.category_id == c.category_id)
    return same < MAX_SAME_CATEGORY_IN_WINDOW


def diversify(ranked):
    """Keeps the ranking's order where it can. A listing that would break a
    rule waits and goes in at the first place it fits; what never fits (a
    catalogue that is all one store) is appended at the end rather than
    dropped."""
    out, waiting = [], deque()
    for c in ranked:
        # Anything that waited and fits now goes first: it outranks c.
        for _ in range(len(waiting)):
            w = waiting.popleft()
            if _fits(w, out):
                out.append(w)
            else:
                waiting.append(w)
        if _fits(c, out):
            out.append(c)
        else:
            waiting.append(c)
    while waiting:
        placed = False
        for _ in range(len(waiting)):
            w = waiting.popleft()
            if _fits(w, out):
                out.append(w)
                placed = True
            else:
                waiting.append(w)
        if not placed:
            out.extend(waiting)
            break
    return out
