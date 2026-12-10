"""Which representation fetch downloads (2026-12-10: a 1080p Commons original came down as its 480p transcode)."""
from __future__ import annotations

from proproom.core.fetch import choose_offer
from proproom.sdk.types import RepresentationOffer as Offer

VP9 = 'video/webm; codecs="vp9, opus"'


def test_a_sharper_web_original_beats_low_transcodes():
    original = Offer("original", "video/webm", "o", 1920, 1080)
    offers = [Offer("vp9_1080", VP9, "t480", 854, 480), original, Offer("other", VP9, "t240", 426, 240)]
    assert choose_offer(offers) is original


def test_a_transcode_as_sharp_as_the_original_is_preferred():
    transcode = Offer("vp9_1080", VP9, "t", 1920, 1080)
    assert choose_offer([transcode, Offer("original", "video/webm", "o", 1920, 1080)]) is transcode


def test_an_original_taller_than_1080p_gives_way_to_the_1080p_transcode():
    transcode = Offer("vp9_1080", VP9, "t", 1920, 1080)
    assert choose_offer([transcode, Offer("original", "video/webm", "o", 3840, 2160)]) is transcode


def test_an_original_outside_a_web_container_gives_way_to_a_transcode():
    transcode = Offer("vp9_1080", VP9, "t", 640, 360)
    assert choose_offer([transcode, Offer("original", "application/ogg", "o", 854, 480)]) is transcode


def test_a_photo_keeps_its_original_even_when_the_thumbnail_is_short():
    original = Offer("original", "image/jpeg", "o", 6000, 2400)
    assert choose_offer([original, Offer("thumb_2000", "image/jpeg", "t", 2000, 800)]) is original


def test_no_original_and_no_video_falls_back_to_the_first_offer():
    first = Offer("snapshot", "image/png", "s", 1200, 900)
    assert choose_offer([first]) is first and choose_offer([]) is None
