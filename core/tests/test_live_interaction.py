"""Live stream interaction: floating hearts, the pinned comment, the
seller's badge on comments, and the «فلان انضم» notice."""
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from rest_framework.test import APIClient

from core.models import LiveSession, LiveSessionComment, LiveSessionLike, LiveSessionModerator
from core.tests.test_live_shopping import make_session, make_store, make_user

pytestmark = pytest.mark.django_db


def api(user=None):
    c = APIClient()
    if user is not None:
        c.force_authenticate(user=user)
    return c


@pytest.fixture
def live():
    seller = make_user('li_seller')
    store = make_store(seller)
    session = make_session(store)
    return seller, session


def _events(mock):
    return [c.args[1] for c in mock.call_args_list]


# ---- hearts -----------------------------------------------------------------

def test_hearts_are_counted_and_broadcast(live):
    _, session = live
    viewer = make_user('li_viewer')
    with patch('core.views.broadcast_live_event') as b:
        r = api(viewer).post(f'/api/live-sessions/{session.id}/hearts/', {'count': 7}, format='json')
    assert r.status_code == 200 and r.data['counted'] == 7
    session.refresh_from_db()
    assert session.hearts_count == 7
    b.assert_any_call(session.id, 'hearts', {'count': 7, 'user_id': viewer.id})


def test_whoever_sends_hearts_is_an_admirer_once(live):
    from django.core.cache import cache
    _, session = live
    viewer = make_user('li_admirer')
    url = f'/api/live-sessions/{session.id}/'
    with patch('core.views.broadcast_live_event') as b:
        for _ in range(3):
            cache.clear()   # the next second
            r = api(viewer).post(url + 'hearts/', {'count': 9}, format='json')
            assert (r.data['is_liked'], r.data['likes_count']) == (True, 1)
    session.refresh_from_db()
    assert (session.likes_count, session.hearts_count) == (1, 27)
    assert list(LiveSessionLike.objects.values_list('session', 'user')) == [(session.id, viewer.id)]
    assert _events(b).count('like_update') == 1   # the room is told once
    assert api(viewer).get(url).data['is_liked_by_me'] is True


def test_the_like_button_after_hearts_adds_no_second_like(live):
    _, session = live
    viewer = make_user('li_both')
    url = f'/api/live-sessions/{session.id}/'
    api(viewer).post(url + 'hearts/', {'count': 1}, format='json')
    assert api(viewer).post(url + 'like/').data['likes_count'] == 1
    assert api(viewer).post(url + 'unlike/').data['likes_count'] == 0
    assert not LiveSessionLike.objects.exists()


def test_a_batch_is_capped(live):
    _, session = live
    r = api(make_user('li_greedy')).post(
        f'/api/live-sessions/{session.id}/hearts/', {'count': 10_000}, format='json')
    assert r.data['counted'] == 30


def test_a_second_batch_within_the_second_is_not_counted(live, monkeypatch):
    from core.views import LiveSessionViewSet
    # The real window is one second; a slow test machine can outlast it.
    monkeypatch.setattr(LiveSessionViewSet, 'HEARTS_BATCH_EVERY_SECONDS', 60)
    _, session = live
    viewer = make_user('li_fast')
    api(viewer).post(f'/api/live-sessions/{session.id}/hearts/', {'count': 5}, format='json')
    with patch('core.views.broadcast_live_event') as b:
        r = api(viewer).post(f'/api/live-sessions/{session.id}/hearts/', {'count': 5}, format='json')
    assert r.status_code == 200 and r.data['counted'] == 0
    b.assert_not_called()
    session.refresh_from_db()
    assert session.hearts_count == 5


def test_rubbish_count_is_one_heart(live):
    _, session = live
    r = api(make_user('li_rubbish')).post(
        f'/api/live-sessions/{session.id}/hearts/', {'count': 'lots'}, format='json')
    assert r.data['counted'] == 1


def test_no_hearts_when_not_on_air(live):
    seller, _ = live
    ended = make_session(make_store(make_user('li_other_seller')), status='ended')
    r = api(make_user('li_late')).post(f'/api/live-sessions/{ended.id}/hearts/', {'count': 1}, format='json')
    assert r.status_code == 400


def test_hearts_need_an_account(live):
    _, session = live
    assert api().post(f'/api/live-sessions/{session.id}/hearts/', {'count': 1}).status_code in (401, 403)


def test_summary_reports_hearts(live):
    seller, session = live
    LiveSession.objects.filter(pk=session.pk).update(hearts_count=42)
    r = api(seller).get(f'/api/live-sessions/{session.id}/summary/')
    assert r.data['data']['hearts_count'] == 42


# ---- pinned comment ---------------------------------------------------------

def test_seller_pins_a_comment_for_everyone(live):
    seller, session = live
    comment = LiveSessionComment.objects.create(session=session, user=make_user('li_asker'), content='كم السعر؟')
    with patch('core.views.broadcast_live_event') as b:
        r = api(seller).post(f'/api/live-sessions/{session.id}/pin-comment/',
                             {'comment_id': comment.id}, format='json')
    assert r.status_code == 200
    session.refresh_from_db()
    assert session.pinned_comment_id == comment.id
    assert 'comment_pinned' in _events(b)
    detail = api(make_user('li_newcomer')).get(f'/api/live-sessions/{session.id}/')
    assert detail.data['pinned_comment']['id'] == comment.id


def test_a_session_moderator_may_pin(live):
    _, session = live
    mod = make_user('li_mod')
    LiveSessionModerator.objects.create(session=session, user=mod, added_by=session.store.user)
    comment = LiveSessionComment.objects.create(session=session, user=mod, content='خصم لأول 5')
    r = api(mod).post(f'/api/live-sessions/{session.id}/pin-comment/', {'comment_id': comment.id}, format='json')
    assert r.status_code == 200


def test_a_viewer_may_not_pin(live):
    _, session = live
    viewer = make_user('li_pushy')
    comment = LiveSessionComment.objects.create(session=session, user=viewer, content='انظروا إليّ')
    r = api(viewer).post(f'/api/live-sessions/{session.id}/pin-comment/', {'comment_id': comment.id}, format='json')
    assert r.status_code == 403
    session.refresh_from_db()
    assert session.pinned_comment_id is None


def test_another_streams_comment_cannot_be_pinned(live):
    seller, session = live
    other = make_session(make_store(make_user('li_rival')))
    foreign = LiveSessionComment.objects.create(session=other, user=make_user('li_x'), content='x')
    r = api(seller).post(f'/api/live-sessions/{session.id}/pin-comment/', {'comment_id': foreign.id}, format='json')
    assert r.status_code == 404


def test_unpin(live):
    seller, session = live
    comment = LiveSessionComment.objects.create(session=session, user=seller, content='عرض')
    LiveSession.objects.filter(pk=session.pk).update(pinned_comment=comment)
    with patch('core.views.broadcast_live_event') as b:
        r = api(seller).delete(f'/api/live-sessions/{session.id}/pin-comment/')
    assert r.status_code == 200
    session.refresh_from_db()
    assert session.pinned_comment_id is None
    assert 'comment_unpinned' in _events(b)


def test_deleting_the_pinned_comment_unpins_it(live):
    seller, session = live
    comment = LiveSessionComment.objects.create(session=session, user=make_user('li_rude'), content='...')
    LiveSession.objects.filter(pk=session.pk).update(pinned_comment=comment)
    with patch('core.views.broadcast_live_event') as b:
        r = api(seller).delete(f'/api/live-sessions/{session.id}/comments/{comment.id}/')
    assert r.status_code == 200
    session.refresh_from_db()
    assert session.pinned_comment_id is None
    assert _events(b) == ['comment_deleted', 'comment_unpinned']


# ---- the seller's badge -----------------------------------------------------

def test_comments_say_which_are_the_sellers(live):
    seller, session = live
    viewer = make_user('li_talker')
    api(seller).post(f'/api/live-sessions/{session.id}/comments/', {'content': 'أهلاً'})
    api(viewer).post(f'/api/live-sessions/{session.id}/comments/', {'content': 'مرحبا'})
    rows = api().get(f'/api/live-sessions/{session.id}/comments/').data['data']
    by_user = {row['user_id']: row['is_host'] for row in rows}
    assert by_user == {seller.id: True, viewer.id: False}


# ---- «فلان انضم» ------------------------------------------------------------

def _consumer(user, session_id):
    from core.consumers import LiveSessionConsumer
    c = LiveSessionConsumer()
    c.user = user
    c.session_id = session_id
    return c


def test_join_is_announced_once_per_viewer(live):
    _, session = live
    viewer = make_user('li_joiner')
    first = async_to_sync(_consumer(viewer, session.id).should_announce_join)()
    again = async_to_sync(_consumer(viewer, session.id).should_announce_join)()
    assert first is True and again is False


def test_joins_are_spaced_out_for_the_room(live, monkeypatch):
    from core.consumers import LiveSessionConsumer
    # Users first, and a wide window: creating one can outlast three seconds.
    monkeypatch.setattr(LiveSessionConsumer, 'JOIN_NOTICE_ROOM_EVERY_SECONDS', 60)
    _, session = live
    first, second = make_user('li_a'), make_user('li_b')
    a = async_to_sync(_consumer(first, session.id).should_announce_join)()
    b = async_to_sync(_consumer(second, session.id).should_announce_join)()
    assert a is True and b is False


def test_anonymous_viewers_are_not_announced(live):
    from django.contrib.auth.models import AnonymousUser
    _, session = live
    assert async_to_sync(_consumer(AnonymousUser(), session.id).should_announce_join)() is False


# ---- «فلان حجز» needs the item's name ---------------------------------------

def test_reservation_event_carries_the_item_title():
    import inspect
    from core.views import LiveSessionViewSet
    source = inspect.getsource(LiveSessionViewSet.reserve)
    assert "'item_title': item.title" in source
