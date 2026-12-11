"""What the home page shows first, for one person.

Each candidate listing gets a score out of 100:

    interest 40  how much this person cares about its category (a parent
                 category counts half)
    nearby   20  in their governorate: delivery there is cheaper and faster
    quality  20  rating weighted by how many reviewed it, so one 5-star
                 review does not beat a hundred 4.8s
    fresh    20  a new item gets a lift that fades over two weeks, so the new
                 ones get seen at all

and, when the person said whether they are a man or a woman, one more term:

    made for them      +10  the item is for their sex: the seller said so,
                            or else its category is tagged that way
    made for the other -30  for the other sex, and they never looked at such
                            things in that category. Pushed down, never
                            hidden: a man buys his wife a bag, and once he
                            opens one the penalty is gone for women's bags

Interest alone does not lift that penalty. A man who likes «أحذية», or picked
the whole of «ملابس وأزياء», has said nothing about women's shoes; opening a
pair of them has (`crossed`, worked out by the caller).

Then the list is spread out: no more than two in a row from one store, no
more than three of one category in any ten.

«اكتشف المزيد» (discover_order) is the whole catalogue in four bands, each
ranked as above: what they care about, then their governorate, then the
rest, then what was made for the other sex.

Kept free of the ORM so the arithmetic is testable on plain rows.
"""
import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

W_INTEREST, W_NEAR, W_QUALITY, W_FRESH = 40, 20, 20, 20
W_MADE_FOR_THEM, W_MADE_FOR_OTHER = 10, 30

# User.gender → the Category.audience made for it.
AUDIENCE_FOR = {'male': 'men', 'female': 'women'}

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
    # 'men', 'women' or 'all': the seller's choice on the item, else
    # Category.effective_audience() of its category.
    audience: str = 'all'
    score: float = 0.0


def bayes_rating(rating, reviews):
    reviews = max(0, reviews or 0)
    return (PRIOR_WEIGHT * PRIOR_MEAN + float(rating or 0) * reviews) / (PRIOR_WEIGHT + reviews)


def audience_fit(c, gender, crossed=()):
    """+1 made for this person's sex, -1 made for the other one, 0 when either
    side is unknown or 'all' — or when the category is in `crossed`: those
    where this person did look at what was made for the other sex."""
    want = AUDIENCE_FOR.get(gender or '')
    if not want or c.audience not in ('men', 'women'):
        return 0
    if c.audience == want:
        return 1
    return 0 if c.category_id in crossed else -1


def interest_of(c, affinity, max_affinity):
    if max_affinity <= 0:
        return 0.0
    own = affinity.get(c.category_id, 0)
    parent = affinity.get(c.parent_category_id, 0) / 2
    return min(1.0, max(own, parent) / max_affinity)


def score(c, *, affinity, max_affinity, governorate, now, gender='', crossed=()):
    interest = interest_of(c, affinity, max_affinity)

    if governorate:
        near = 1.0 if c.governorate == governorate else 0.0
    else:
        near = 0.5  # nobody's address known: no one gains or loses by it

    quality = bayes_rating(c.rating, c.reviews) / 5

    age_days = max(0.0, (now - c.created_at).total_seconds() / 86400)
    fresh = math.exp(-age_days / FRESH_DAYS)

    fit = audience_fit(c, gender, crossed)
    made_for = W_MADE_FOR_THEM if fit > 0 else (-W_MADE_FOR_OTHER if fit < 0 else 0)

    return (W_INTEREST * interest + W_NEAR * near
            + W_QUALITY * quality + W_FRESH * fresh + made_for)


def rank(candidates, *, affinity, governorate, now, gender='', crossed=()):
    """Best first. `affinity` maps category id → score; `crossed` is in
    audience_fit."""
    max_affinity = max(affinity.values(), default=0)
    for c in candidates:
        c.score = score(c, affinity=affinity, max_affinity=max_affinity,
                        governorate=governorate, now=now, gender=gender, crossed=crossed)
    # Newest wins a tie, then the higher pk: a stable order across requests.
    return sorted(candidates, key=lambda c: (c.score, c.created_at, c.pk), reverse=True)


BAND_INTEREST, BAND_NEAR, BAND_REST, BAND_OTHER_SEX = range(4)


def band(c, *, affinity, governorate, gender, crossed=()):
    """Which of the four «اكتشف المزيد» bands a listing falls in. The other
    sex's is asked first: liking shoes does not bring women's shoes up."""
    if audience_fit(c, gender, crossed) < 0:
        return BAND_OTHER_SEX
    if affinity.get(c.category_id, 0) > 0 or affinity.get(c.parent_category_id, 0) > 0:
        return BAND_INTEREST
    if governorate and c.governorate == governorate:
        return BAND_NEAR
    return BAND_REST


def discover_order(candidates, *, affinity, governorate, now, gender='', crossed=()):
    """Every candidate, once: their interests, their governorate, everything
    else, then what was made for the other sex. Each band ranked and spread
    on its own, so a crowded first band cannot push the order of the next."""
    bands = [[] for _ in range(4)]
    for c in rank(candidates, affinity=affinity, governorate=governorate,
                  now=now, gender=gender, crossed=crossed):
        bands[band(c, affinity=affinity, governorate=governorate, gender=gender,
                   crossed=crossed)].append(c)
    return [c for b in bands for c in diversify(b)]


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
