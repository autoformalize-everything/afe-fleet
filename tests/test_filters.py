from afe_fleet.coord import matches_filters


def test_no_filters_take_everything():
    assert matches_filters("bzip2/verify/vst/bsW", ())


def test_including_filters():
    assert matches_filters("zlib/a", ["zlib/*"])
    assert not matches_filters("bzip2/a", ["zlib/*"])


def test_excluding_filters():
    assert not matches_filters("bzip2/verify/vst/bsW", ["!bzip2/verify/*"])
    assert matches_filters("bzip2/proofs/crc", ["!bzip2/verify/*"])
    assert not matches_filters("bzip2/verify/vst/bsW", ["bzip2/*", "!bzip2/verify/*"])
    assert matches_filters("bzip2/spec/x", ["bzip2/*", "!bzip2/verify/*"])
