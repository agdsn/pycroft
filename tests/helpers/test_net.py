import pytest

from pycroft.helpers import net


@pytest.mark.parametrize("value", ["141.30.228.39", "2001:db8::1", "2001:DB8:0:5:0:0:0:123"])
def test_good_ips(value: str):
    assert net.is_ip_address(value)


@pytest.mark.parametrize(
    "value",
    [
        "141.3330.228.39",
        "141.3330.228.39.",
        "141.30.228.256",
        "ddddddd",
        "00:de:ad:be:ef:00",
        "2001:db8::/64",
        "fe80::1%eth0",
        "",
    ],
)
def test_bad_ips(value: str):
    assert not net.is_ip_address(value)
