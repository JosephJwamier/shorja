"""Reels round: account deletion takes the reels, the tagged product follows
its stock, the first-like push is sent once, and the owner sees how many
watched to the end."""
from unittest.mock import patch

import pytest

from core.models import Reel, ReelLike, ReelView, Report
from core.notifications import notify_reel_liked
from core.services.reels import delete_user_reels
from core.tests.test_reels import (
    make_item, make_published_reel, make_store, make_user,
)
from rest_framework.test import APIClient

pytestmark = pytest.mark.django_db


@pytest.fixture
def client():
    return APIClient()


# ---- 64: an account's reels go with it --------------------------------------

@patch('core.aws_utils.delete_object')
def test_deleting_an_account_removes_its_reels_and_their_videos(mock_delete, django_capture_on_commit_callbacks):
    owner = make_user('gone_owner')
    store = make_store(owner)
    plain = make_published_reel(store)
    reported = make_published_reel(store)
    Report.objects.create(reporter=make_user('gone_reporter'), reported_reel=reported, reason='inappropriate')
    keys = {plain.video_key, plain.thumbnail_key, reported.video_key, reported.thumbnail_key}

    with django_capture_on_commit_callbacks(execute=True):
        delete_user_reels(owner)

    assert not Reel.objects.filter(id=plain.id).exists()
    reported.refresh_from_db()
    # Reported: the row stays for the moderation trail, the media does not.
    assert reported.status == 'deleted' and reported.video_key == ''
    assert {c.args[0] for c in mock_delete.call_args_list} == keys


@patch('core.aws_utils.delete_object')
def test_deleting_an_account_leaves_other_stores_reels(mock_delete, django_capture_on_commit_callbacks):
    owner = make_user('gone_owner2')
    other = make_user('stays_owner')
    kept = make_published_reel(make_store(other))
    make_published_reel(make_store(owner))

    with django_capture_on_commit_callbacks(execute=True):
        delete_user_reels(owner)

    assert Reel.objects.filter(id=kept.id, status='published').exists()


def test_delete_account_view_calls_the_reel_cleanup():
    """The endpoint is wired to it (the refusals before it are covered in
    test_account_security). Since the web deletion page (2026-12-05) both
    go through services/account_deletion, which does the cleanup."""
    import inspect
    from core.services import account_deletion
    from core.views import UserViewSet
    view = inspect.getsource(UserViewSet.delete_account)
    assert 'delete_account as soft_delete' in view and 'soft_delete(user)' in view
    assert 'delete_user_reels(user)' in inspect.getsource(account_deletion.delete_account)


# ---- 65: the tagged product follows its stock -------------------------------

def _feed_item(client, reel):
    response = client.get(f'/api/reels/{reel.id}/')
    assert response.status_code == 200
    return response.data['item']


def test_sold_out_item_is_marked_on_the_reel(client):
    owner = make_user('tag_owner1')
    item = make_item(owner)
    item.quantity = 0
    item.save(update_fields=['quantity'])
    reel = make_published_reel(make_store(owner), item=item)
    client.force_authenticate(user=make_user('tag_viewer1'))

    data = _feed_item(client, reel)
    assert data is not None and data['sold_out'] is True


def test_item_in_stock_is_not_marked(client):
    owner = make_user('tag_owner2')
    reel = make_published_reel(make_store(owner), item=make_item(owner))
    client.force_authenticate(user=make_user('tag_viewer2'))

    assert _feed_item(client, reel)['sold_out'] is False


@pytest.mark.parametrize('gone', ['sold', 'archived', 'transferred', 'draft'])
def test_item_no_longer_for_sale_is_hidden_from_viewers(client, gone):
    owner = make_user(f'tag_owner_{gone}')
    item = make_item(owner)
    item.status = gone
    item.save(update_fields=['status'])
    reel = make_published_reel(make_store(owner), item=item)
    client.force_authenticate(user=make_user(f'tag_viewer_{gone}'))

    assert _feed_item(client, reel) is None


def test_owner_still_sees_the_gone_item_marked(client):
    owner = make_user('tag_owner_self')
    item = make_item(owner)
    item.status = 'archived'
    item.save(update_fields=['status'])
    reel = make_published_reel(make_store(owner), item=item)
    client.force_authenticate(user=owner)

    data = _feed_item(client, reel)
    assert data is not None and data['sold_out'] is True


# ---- 66: one size cap -------------------------------------------------------

def test_one_reel_size_setting():
    from django.conf import settings
    assert not hasattr(settings, 'REEL_MAX_VIDEO_SIZE_BYTES')
    assert settings.REEL_MAX_VIDEO_BYTES > 0


# ---- 67: each like milestone is pushed once ---------------------------------

@patch('core.notifications.notify_push')
def test_unlike_and_like_again_does_not_repeat_the_push(mock_push):
    owner = make_user('like_owner')
    reel = make_published_reel(make_store(owner))
    liker = make_user('like_toggler')
    reel.likes_count = 1

    notify_reel_liked(reel, liker)
    notify_reel_liked(reel, liker)  # back to 0, then 1 again
    notify_reel_liked(reel, liker)

    assert mock_push.call_count == 1


@patch('core.notifications.notify_push')
def test_each_milestone_is_still_pushed(mock_push):
    owner = make_user('like_owner2')
    reel = make_published_reel(make_store(owner))
    liker = make_user('like_someone')
    for count in (1, 10):
        reel.likes_count = count
        notify_reel_liked(reel, liker)

    assert mock_push.call_count == 2


@patch('core.notifications.notify_push')
def test_toggling_through_the_endpoint_pushes_once(mock_push, client):
    owner = make_user('like_owner3')
    reel = make_published_reel(make_store(owner))
    liker = make_user('like_toggler3')
    client.force_authenticate(user=liker)

    for _ in range(3):
        client.post(f'/api/reels/{reel.id}/like/')
        client.post(f'/api/reels/{reel.id}/unlike/')

    assert not ReelLike.objects.filter(reel=reel).exists()
    assert mock_push.call_count == 1


# ---- 68: completion rate in my reels ----------------------------------------

def test_my_reels_carries_the_completion_rate(client):
    owner = make_user('rate_owner')
    store = make_store(owner)
    reel = make_published_reel(store)
    unseen = make_published_reel(store)
    for i, completed in enumerate((True, True, True, False)):
        ReelView.objects.create(reel=reel, user=make_user(f'rate_viewer{i}'), completed=completed)
    client.force_authenticate(user=owner)

    response = client.get('/api/reels/my_reels/')

    assert response.status_code == 200
    rows = {row['id']: row for row in response.data['results']}
    assert rows[reel.id]['completion_rate'] == 75
    assert rows[unseen.id]['completion_rate'] is None


def test_completion_rate_is_null_outside_my_reels(client):
    owner = make_user('rate_owner2')
    reel = make_published_reel(make_store(owner))
    ReelView.objects.create(reel=reel, user=make_user('rate_viewer_x'), completed=True)
    client.force_authenticate(user=owner)

    assert client.get(f'/api/reels/{reel.id}/').data.get('completion_rate') is None
