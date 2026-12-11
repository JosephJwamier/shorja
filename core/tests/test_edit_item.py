"""The seller's edit screen: section, pictures and place were sent with every
save and none of them kept, while the app said «تم حفظ التعديلات»."""
import io

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from core.models import Category, Item, ItemImage, ItemLocationHistory, Location, User

pytestmark = pytest.mark.django_db


def picture(name='p.png'):
    from PIL import Image
    data = io.BytesIO()
    Image.new('RGB', (8, 8), (10, 120, 200)).save(data, 'PNG')
    return SimpleUploadedFile(name, data.getvalue(), content_type='image/png')


def place(user, name='محل'):
    return Location.objects.create(
        user=user, name=name, address_line1='شارع', city='c', state='بغداد',
        contact_person='p', contact_phone='07701234567', latitude=33.3, longitude=44.4)


def section(name):
    return Category.objects.create(name=name, name_ar=name, slug=name)


@pytest.fixture
def seller():
    return User.objects.create_user(username='edit_seller', password='x')


@pytest.fixture
def item(seller):
    made = Item.objects.create(
        owner=seller, current_holder=seller, title='قميص', description='d',
        category=section('ملابس'), condition='new', quantity=3, status='active',
        current_location=place(seller))
    for order in range(2):
        ItemImage.objects.create(item=made, image=picture(), order=order)
    return made


def edit(user, item, **fields):
    client = APIClient()
    client.force_authenticate(user)
    return client.patch(f'/api/items/{item.id}/', {'title': item.title, **fields},
                        format='multipart')


def test_a_new_section_is_kept_as_the_app_sends_it(seller, item):
    shoes = section('أحذية')
    assert edit(seller, item, category=shoes.id).status_code == 200
    item.refresh_from_db()
    assert item.category_id == shoes.id


def test_and_under_its_own_name(seller, item):
    shoes = section('أحذية')
    assert edit(seller, item, category_id=shoes.id).status_code == 200
    item.refresh_from_db()
    assert item.category_id == shoes.id


def test_pictures_added_and_removed_in_the_same_save(seller, item):
    first, second = item.images.order_by('order')
    answer = edit(seller, item, remove_image_ids=f'{first.id}', images=[picture(), picture()])
    assert answer.status_code == 200, answer.data
    left = list(ItemImage.objects.filter(item=item).order_by('order'))
    assert [image.id for image in left][0] == second.id and len(left) == 3
    # New ones come after the ones kept, not among them.
    assert [image.order for image in left] == sorted({image.order for image in left})
    assert len(answer.data['images']) == 3 and 'image_errors' not in answer.data


def test_the_last_picture_cannot_be_removed(seller, item):
    ids = ','.join(str(pk) for pk in item.images.values_list('id', flat=True))
    answer = edit(seller, item, remove_image_ids=ids, title='اسم جديد')
    assert answer.status_code == 400
    item.refresh_from_db()
    assert item.images.count() == 2 and item.title == 'قميص'


def test_another_items_picture_is_left_alone(seller, item):
    other = Item.objects.create(
        owner=seller, current_holder=seller, title='آخر', description='d',
        category=item.category, condition='new', quantity=1, status='active')
    theirs = ItemImage.objects.create(item=other, image=picture(), order=0)
    assert edit(seller, item, remove_image_ids=str(theirs.id)).status_code == 200
    assert ItemImage.objects.filter(id=theirs.id).exists()


def test_a_picture_that_is_not_one_is_reported_not_hidden(seller, item):
    fake = SimpleUploadedFile('a.png', b'<svg><script>1</script></svg>', content_type='image/png')
    answer = edit(seller, item, images=[fake, picture()], title='جديد')
    assert answer.status_code == 200
    assert len(answer.data['image_errors']) == 1
    item.refresh_from_db()
    assert item.title == 'جديد' and item.images.count() == 3


def test_a_new_place_is_kept_with_its_trail(seller, item):
    shop = place(seller, 'المخزن')
    assert edit(seller, item, current_location_id=shop.id).status_code == 200
    item.refresh_from_db()
    assert item.current_location_id == shop.id
    assert ItemLocationHistory.objects.filter(item=item, location=shop, moved_by=seller).exists()


def test_someone_elses_place_is_refused(seller, item):
    stranger = User.objects.create_user(username='stranger', password='x')
    before = item.current_location_id
    assert edit(seller, item, current_location_id=place(stranger).id).status_code == 400
    item.refresh_from_db()
    assert item.current_location_id == before


def test_bad_picture_numbers_are_refused(seller, item):
    assert edit(seller, item, remove_image_ids='4,x').status_code == 400


def test_swapping_every_picture_for_a_bad_one_changes_nothing(seller, item):
    ids = ','.join(str(pk) for pk in item.images.values_list('id', flat=True))
    fake = SimpleUploadedFile('a.png', b'<svg><script>1</script></svg>', content_type='image/png')
    answer = edit(seller, item, remove_image_ids=ids, images=[fake], title='جديد')
    assert answer.status_code == 400
    item.refresh_from_db()
    assert item.images.count() == 2 and item.title == 'قميص'
