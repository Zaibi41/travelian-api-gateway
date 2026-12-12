"""Hotel photos from RateHawk's Content API: only RateHawk's image server, sized, main photo first, at most 10."""

from app.vendors.hotels.ratehawk import normalize

CDN = "https://cdn.worldota.net/t/{size}/content/85/bf/"


def test_photos_are_sized_and_kept_in_order():
    raw = {"hid": 1, "name": "Hotel A", "images_ext": [{"url": f"{CDN}a.jpeg", "category_slug": "exterior"}, {"url": f"{CDN}b.jpeg"}]}
    assert normalize.content(raw).images == (
        "https://cdn.worldota.net/t/640x400/content/85/bf/a.jpeg", "https://cdn.worldota.net/t/640x400/content/85/bf/b.jpeg")


def test_older_images_list_is_used_when_there_is_no_images_ext():
    assert normalize.images({"images": [f"{CDN}c.jpeg"]}) == ("https://cdn.worldota.net/t/640x400/content/85/bf/c.jpeg",)


def test_other_hosts_and_odd_urls_are_dropped():
    raw = {"images_ext": [{"url": "https://evil.example/t/{size}/content/x.jpeg"}, {"url": "http://cdn.worldota.net/t/{size}/content/x.jpeg"},
                          {"url": f'{CDN}x.jpeg" onerror="alert(1)'}, {"url": None}, "not a dict", {"url": f"{CDN}ok.jpeg"}]}
    assert normalize.images(raw) == ("https://cdn.worldota.net/t/640x400/content/85/bf/ok.jpeg",)


def test_at_most_ten_photos_and_none_when_missing():
    raw = {"images_ext": [{"url": f"{CDN}{n}.jpeg"} for n in range(50)]}
    assert len(normalize.images(raw)) == 10
    assert normalize.content({"hid": 2, "name": "No photos"}).images == ()
