from oae.core.product_builder import detect_domain


def test_online_shop_for_fashion_is_fashion_not_electronics():
    assert detect_domain("Build an online shop for my fashion business").key == "fashion"


def test_plain_online_shop_stays_shop():
    assert detect_domain("Build an online shop").key == "shop"
