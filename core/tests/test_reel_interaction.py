"""Reels interaction: liking comments, the seller's pinned comment, the order
comments are read in, the comment shown under the caption, following from
the avatar, and «غير مهتم»."""
import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import (
    Category, Item, Reel, ReelComment, ReelCommentLike, ReelNotInterested,
    StoreFollow, UserCategoryAffinity,
)
from core.tests.test_reel_comment_replies import as_user, make_user, post

pytestmark = pytest.mark.django_db


@pytest.fixture
def seller():
    return make_user('ri_seller', '07701111111')


@pytest.fixture
def buyer():
    return make_user('ri_buyer', '07801111111')


@pytest.fixture
def other():
    return make_user('ri_other', '07901111111')


@pytest.fixture
def store(seller):
    from core.models import UserStore
    return UserStore.objects.create(user=seller, name='متجر', is_active=True)


def make_reel(store, **extra):
    return Reel.objects.create(
        store=store, status='published',
        video_key=f'reels/{store.id}/x/video.mp4', thumbnail_key=f'reels/{store.id}/x/t.jpg',
        duration_seconds=15, published_at=timezone.now(), **extra)


@pytest.fixture
def reel(store):
    return make_reel(store)


def listing(reel, user=None):
    client = as_user(user) if user else APIClient()
    return client.get(f'/api/reels/{reel.id}/comments/').data['data']


# ---- liking a comment -------------------------------------------------------

def test_like_and_unlike_a_comment(reel, buyer, other):
    c = post(buyer, reel, 'كم السعر؟').data['data']
    url = f'/api/reels/{reel.id}/comments/{c["id"]}/like/'

    r = as_user(other).post(url)
    assert r.status_code == 200 and r.data['likes_count'] == 1
    as_user(other).post(url)  # twice is still one
    assert ReelComment.objects.get(id=c['id']).likes_count == 1

    mine = listing(reel, other)[0]
    assert mine['is_liked_by_me'] is True and mine['likes_count'] == 1
    assert listing(reel, buyer)[0]['is_liked_by_me'] is False

    r = as_user(other).delete(url)
    assert r.data['likes_count'] == 0
    assert not ReelCommentLike.objects.exists()


def test_liking_a_reply(reel, seller, buyer, other):
    q = post(buyer, reel, 'متوفر؟').data['data']
    a = post(seller, reel, 'نعم', parent_id=q['id']).data['data']
    as_user(other).post(f'/api/reels/{reel.id}/comments/{a["id"]}/like/')
    reply = listing(reel, other)[0]['replies'][0]
    assert reply['likes_count'] == 1 and reply['is_liked_by_me'] is True


def test_another_reels_comment_cannot_be_liked_through_this_one(store, reel, buyer, other):
    elsewhere = make_reel(store)
    c = post(buyer, elsewhere, 'x').data['data']
    r = as_user(other).post(f'/api/reels/{reel.id}/comments/{c["id"]}/like/')
    assert r.status_code == 404


def test_a_guest_cannot_like(reel, buyer):
    c = post(buyer, reel, 'x').data['data']
    r = APIClient().post(f'/api/reels/{reel.id}/comments/{c["id"]}/like/')
    assert r.status_code in (401, 403)


# ---- the order comments are read in -----------------------------------------

def test_pinned_then_seller_then_most_liked_then_newest(reel, seller, buyer, other):
    old_popular = post(buyer, reel, 'قديم مشهور').data['data']
    newest = post(other, reel, 'أحدث').data['data']
    seller_says = post(seller, reel, 'من البائع').data['data']
    pinned = post(buyer, reel, 'سؤال مثبّت').data['data']
    ReelComment.objects.filter(id=old_popular['id']).update(likes_count=5)
    as_user(seller).post(f'/api/reels/{reel.id}/pin-comment/', {'comment_id': pinned['id']}, format='json')

    order = [c['id'] for c in listing(reel)]
    assert order == [pinned['id'], seller_says['id'], old_popular['id'], newest['id']]
    assert listing(reel)[0]['is_pinned'] is True


# ---- pinning ----------------------------------------------------------------

def test_only_the_seller_pins(reel, buyer):
    c = post(buyer, reel, 'x').data['data']
    r = as_user(buyer).post(f'/api/reels/{reel.id}/pin-comment/', {'comment_id': c['id']}, format='json')
    assert r.status_code == 403
    reel.refresh_from_db()
    assert reel.pinned_comment_id is None


def test_a_reply_cannot_be_pinned(reel, seller, buyer):
    q = post(buyer, reel, 'سؤال').data['data']
    a = post(seller, reel, 'جواب', parent_id=q['id']).data['data']
    r = as_user(seller).post(f'/api/reels/{reel.id}/pin-comment/', {'comment_id': a['id']}, format='json')
    assert r.status_code == 404


def test_unpin_and_deleting_the_pinned_comment(reel, seller, buyer):
    c = post(buyer, reel, 'x').data['data']
    as_user(seller).post(f'/api/reels/{reel.id}/pin-comment/', {'comment_id': c['id']}, format='json')
    assert as_user(seller).delete(f'/api/reels/{reel.id}/pin-comment/').status_code == 200
    reel.refresh_from_db()
    assert reel.pinned_comment_id is None

    as_user(seller).post(f'/api/reels/{reel.id}/pin-comment/', {'comment_id': c['id']}, format='json')
    as_user(buyer).delete(f'/api/reels/{reel.id}/comments/{c["id"]}/')
    reel.refresh_from_db()
    assert reel.pinned_comment_id is None


# ---- the comment under the caption ------------------------------------------

def test_top_comment_is_the_most_liked(reel, buyer, other):
    post(buyer, reel, 'عادي')
    liked = post(other, reel, 'أفضل سؤال').data['data']
    ReelComment.objects.filter(id=liked['id']).update(likes_count=3)
    top = APIClient().get(f'/api/reels/{reel.id}/').data['top_comment']
    assert top['content'] == 'أفضل سؤال' and top['username'] == 'ri_other'


def test_top_comment_is_the_pinned_one(reel, seller, buyer, other):
    pinned = post(buyer, reel, 'المثبّت').data['data']
    liked = post(other, reel, 'محبوب').data['data']
    ReelComment.objects.filter(id=liked['id']).update(likes_count=9)
    as_user(seller).post(f'/api/reels/{reel.id}/pin-comment/', {'comment_id': pinned['id']}, format='json')
    assert APIClient().get(f'/api/reels/{reel.id}/').data['top_comment']['content'] == 'المثبّت'


def test_top_comment_in_the_feed(reel, buyer):
    post(buyer, reel, 'في الخلاصة')
    rows = APIClient().get('/api/reels/').data['results']
    row = next(r for r in rows if r['id'] == reel.id)
    assert row['top_comment']['content'] == 'في الخلاصة'


def test_no_comments_no_top_comment(reel):
    assert APIClient().get(f'/api/reels/{reel.id}/').data['top_comment'] is None


def test_feed_page_top_comments_cost_a_fixed_number_of_queries(store, buyer, django_assert_max_num_queries):
    for i in range(6):
        r = make_reel(store)
        post(buyer, r, f'تعليق {i}')
    from core.views import ReelViewSet
    reels = list(Reel.objects.select_related('store'))
    with django_assert_max_num_queries(2):
        ReelViewSet.attach_top_comments(reels)
    assert all(r.top_comment_obj is not None for r in reels)


# ---- following from the avatar ----------------------------------------------

def test_reel_says_whether_i_follow_its_store(reel, store, buyer):
    assert as_user(buyer).get(f'/api/reels/{reel.id}/').data['is_following_store'] is False
    StoreFollow.objects.create(follower=buyer, store=store)
    assert as_user(buyer).get(f'/api/reels/{reel.id}/').data['is_following_store'] is True


# ---- «غير مهتم» -------------------------------------------------------------

def test_not_interested_leaves_the_feed(store, reel, buyer):
    kept = make_reel(store)
    r = as_user(buyer).post(f'/api/reels/{reel.id}/not-interested/')
    assert r.status_code == 200
    assert ReelNotInterested.objects.filter(user=buyer, reel=reel).exists()
    ids = [row['id'] for row in as_user(buyer).get('/api/reels/').data['results']]
    assert reel.id not in ids and kept.id in ids


def test_not_interested_is_per_viewer(store, reel, buyer, other):
    as_user(buyer).post(f'/api/reels/{reel.id}/not-interested/')
    ids = [row['id'] for row in as_user(other).get('/api/reels/').data['results']]
    assert reel.id in ids


def test_not_interested_lowers_the_category_once(store, buyer):
    category = Category.objects.create(name='ملابس', slug='clothes')
    item = Item.objects.create(owner=store.user, title='قميص', description='d', category=category,
                               condition='new', quantity=3, status='active')
    reel = make_reel(store, item=item)
    UserCategoryAffinity.objects.create(user=buyer, category=category, score=5)

    as_user(buyer).post(f'/api/reels/{reel.id}/not-interested/')
    as_user(buyer).post(f'/api/reels/{reel.id}/not-interested/')

    assert UserCategoryAffinity.objects.get(user=buyer, category=category).score == 3


def test_not_interested_never_drives_the_score_below_zero(store, buyer):
    category = Category.objects.create(name='أحذية', slug='shoes')
    item = Item.objects.create(owner=store.user, title='حذاء', description='d', category=category,
                               condition='new', quantity=3, status='active')
    reel = make_reel(store, item=item)
    UserCategoryAffinity.objects.create(user=buyer, category=category, score=1)
    as_user(buyer).post(f'/api/reels/{reel.id}/not-interested/')
    assert UserCategoryAffinity.objects.get(user=buyer, category=category).score == 0


def test_not_interested_needs_an_account(reel):
    assert APIClient().post(f'/api/reels/{reel.id}/not-interested/').status_code in (401, 403)
