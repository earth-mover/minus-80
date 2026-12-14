"""Levels of TIFFs written by tifffile, read back through Icechunk, compared with tifffile's decode."""

import imagecodecs
import numpy as np
import pytest
import tifffile
from virtualizarr.manifests import ManifestGroup

from minus80.core import as_url, registry_for
from minus80.core.icechunk_io import commit, create_repo, open_repo
from minus80.parsers.tiff import TiffParser


def _levels(path):
    url = as_url(path)
    return TiffParser()(url, registry_for(url)).group


def _picture(shape, seed=0):
    """Smooth content, so JPEG has something to compress that is not noise."""
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[: shape[0], : shape[1]]
    base = (np.sin(y / 17) + np.cos(x / 23)) * 60 + 128
    planes = [base + rng.normal(0, 4, base.shape) + 20 * k for k in range(shape[2] if len(shape) == 3 else 1)]
    return np.clip(np.stack(planes, -1).squeeze(), 0, 255).astype(np.uint8)


def _roundtrip(tmp_path, path, arrays):
    repo_path = tmp_path / "repo"
    repo = create_repo(repo_path, [path.as_uri()])
    session = repo.writable_session("main")
    ManifestGroup(arrays=arrays).to_icechunk(session.store)
    commit(session, "test")
    return open_repo(repo_path)


@pytest.mark.parametrize("photometric", ["rgb", "ycbcr"])
def test_jpeg_rgb_tiles_read_back_channel_first(tmp_path, photometric):
    path = tmp_path / "rgb.tif"
    tifffile.imwrite(path, _picture((300, 520, 3)), tile=(128, 128), compression="jpeg",
                     photometric=photometric)
    arr = _levels(path)["0"]
    assert arr.metadata.dimension_names == ("c", "y", "x")
    assert arr.metadata.attributes["channel_names"] == ["R", "G", "B"]
    got = _roundtrip(tmp_path, path, {"0": arr})["0"][:]
    np.testing.assert_array_equal(got, np.moveaxis(tifffile.imread(path), -1, 0))


def test_lzw_pyramid_levels_read_back(tmp_path):
    data = _picture((700, 900))
    path = tmp_path / "grey.tif"
    with tifffile.TiffWriter(path) as tw:
        tw.write(data, tile=(256, 256), compression="lzw", subifds=1)
        tw.write(data[::2, ::2], tile=(256, 256), compression="lzw", subfiletype=1)
    root = _roundtrip(tmp_path, path, _levels(path))
    with tifffile.TiffFile(path) as tf:
        want = [level.asarray() for level in tf.series[0].levels]
    assert len(want) == 2
    for i, w in enumerate(want):
        assert root[str(i)].metadata.dimension_names == ("y", "x")
        np.testing.assert_array_equal(root[str(i)][:], w)


def test_multipage_ome_series_stacks_pages_on_leading_axes(tmp_path):
    data = np.stack([np.stack([_picture((64, 80), seed=4 * c + z) for z in range(3)]) for c in range(2)])
    path = tmp_path / "stack.ome.tif"
    tifffile.imwrite(path, data, ome=True, tile=(32, 32), compression="lzw",
                     metadata={"axes": "CZYX"})
    arr = _levels(path)["0"]
    assert arr.shape == (2, 3, 64, 80) and arr.metadata.chunks == (1, 1, 32, 32)
    assert arr.metadata.dimension_names == ("c", "z", "y", "x")
    np.testing.assert_array_equal(_roundtrip(tmp_path, path, {"0": arr})["0"][:], data)


def test_empty_tiles_are_missing_chunks(tmp_path):
    path = tmp_path / "partial.tif"
    tiles = [np.full((32, 32), 5, np.uint16), None, np.full((32, 32), 7, np.uint16), None]
    with tifffile.TiffWriter(path) as tw:
        tw.write(iter(tiles), shape=(64, 64), dtype=np.uint16, tile=(32, 32), compression="lzw")
    arr = _levels(path)["0"]
    assert sorted(arr.manifest.dict()) == ["0.0", "1.0"]
    np.testing.assert_array_equal(_roundtrip(tmp_path, path, {"0": arr})["0"][:], tifffile.imread(path))


def _ndpi(path, image, tile_width):
    """A one-page NDPI: one JPEG with a restart marker after every ``tile_width`` pixels of each MCU row.

    libjpeg can't be asked for restart markers through imagecodecs, so each restart interval is
    encoded as its own JPEG and the entropy-coded segments are joined with RST markers. That is
    what a restart does: the DC predictors reset and the bits are padded to a byte. The tables
    are libjpeg's defaults, the same in every piece. McuStarts holds where each interval starts,
    counted from the start of the strip, as Hamamatsu writes it. tifffile takes a file named
    .ndpi to use NDPI's 64-bit offsets, which it cannot write, so the fixture is named .tif;
    the page's NDPI tags are what make tifffile split it at McuStarts.
    """
    height, width, _ = image.shape
    pieces = [imagecodecs.jpeg8_encode(image[y:y + 8, x:x + tile_width], level=90, subsampling="444")
              for y in range(0, height, 8) for x in range(0, width, tile_width)]
    sos = pieces[0].index(b"\xff\xda")
    header_end = sos + 2 + int.from_bytes(pieces[0][sos + 2:sos + 4], "big")
    sof = pieces[0].index(b"\xff\xc0")
    header = bytearray(pieces[0][:header_end])
    header[sof + 5:sof + 9] = height.to_bytes(2, "big") + width.to_bytes(2, "big")
    restart = b"\xff\xdd\x00\x04" + (tile_width // 8).to_bytes(2, "big")
    jpeg, starts = bytearray(header[:sof] + restart + header[sof:]), []
    for i, piece in enumerate(pieces):
        if i:
            jpeg += bytes([0xFF, 0xD0 + (i - 1) % 8])
        starts.append(len(jpeg))
        jpeg += piece[piece.index(b"\xff\xda") + header_end - sos:-2]
    jpeg += b"\xff\xd9"
    tifffile.imwrite(path, iter([bytes(jpeg)]), shape=image.shape, dtype=np.uint8, compression="jpeg",
                     photometric="ycbcr", subsampling=(1, 1), rowsperstrip=height,
                     extratags=[(271, "s", 0, "Hamamatsu", True), (65420, "I", 1, 1, True),
                                (65426, "I", len(starts), starts, True)])


def test_ndpi_restart_interval_tiles_read_back(tmp_path):
    path = tmp_path / "ndpi.tif"
    _ndpi(path, _picture((48, 256, 3)), tile_width=64)
    with tifffile.TiffFile(path) as tf:
        page = tf.pages[0]
        assert page.is_ndpi and page.jpegheader is not None
        assert (page.tilelength, page.tilewidth) == (8, 64)
        want = tf.asarray()
    arr = _levels(path)["0"]
    assert arr.metadata.chunks == (3, 8, 64)
    got = _roundtrip(tmp_path, path, {"0": arr})["0"][:]
    np.testing.assert_array_equal(got, np.moveaxis(want, -1, 0))


def test_single_strip_is_one_chunk(tmp_path):
    path = tmp_path / "strip.tif"
    tifffile.imwrite(path, _picture((90, 140, 3)), compression="jpeg", photometric="rgb", rowsperstrip=90)
    arr = _levels(path)["0"]
    assert arr.metadata.chunks == (3, 90, 140)
    got = _roundtrip(tmp_path, path, {"0": arr})["0"][:]
    np.testing.assert_array_equal(got, np.moveaxis(tifffile.imread(path), -1, 0))


def test_short_final_strip_refused(tmp_path):
    path = tmp_path / "strips.tif"
    tifffile.imwrite(path, _picture((100, 64)), compression="lzw", rowsperstrip=30)
    with pytest.raises(NotImplementedError, match="short final strip"):
        _levels(path)


def test_scale_only_from_a_stated_resolution_unit(tmp_path):
    stated, unitless = tmp_path / "stated.tif", tmp_path / "unitless.tif"
    tifffile.imwrite(stated, _picture((16, 16)), resolution=(4.0, 2.0), resolutionunit="MICROMETER")
    tifffile.imwrite(unitless, _picture((16, 16)), resolution=(4.0, 2.0), resolutionunit="NONE")
    attrs = _levels(stated)["0"].metadata.attributes
    assert attrs["scale"] == pytest.approx({"y": 0.5, "x": 0.25})
    assert attrs["units"] == {"y": "micrometer", "x": "micrometer"}
    assert "scale" not in _levels(unitless)["0"].metadata.attributes


def test_ome_physical_sizes_win_over_resolution_tags(tmp_path):
    path = tmp_path / "sized.ome.tif"
    tifffile.imwrite(path, np.zeros((3, 16, 16), np.uint8), ome=True,
                     resolution=(4.0, 4.0), resolutionunit="MICROMETER",
                     metadata={"axes": "ZYX", "PhysicalSizeX": 200, "PhysicalSizeXUnit": "nm",
                               "PhysicalSizeY": 0.3, "PhysicalSizeZ": 2.0})
    attrs = _levels(path)["0"].metadata.attributes
    assert attrs["scale"] == pytest.approx({"z": 2.0, "y": 0.3, "x": 0.2})
    assert attrs["units"] == {"z": "micrometer", "y": "micrometer", "x": "micrometer"}


def test_imagej_unit_and_spacing_give_scale(tmp_path):
    path = tmp_path / "hyperstack.tif"
    tifffile.imwrite(path, np.zeros((3, 2, 16, 16), np.uint16), imagej=True, resolution=(5, 5),
                     metadata={"spacing": 0.2, "unit": "um", "axes": "ZCYX"})
    attrs = _levels(path)["0"].metadata.attributes
    assert attrs["scale"] == pytest.approx({"z": 0.2, "y": 0.2, "x": 0.2})
    assert attrs["units"] == {"z": "micrometer", "y": "micrometer", "x": "micrometer"}


def test_imagej_without_unit_gets_no_scale(tmp_path):
    path = tmp_path / "unitless.tif"
    tifffile.imwrite(path, np.zeros((3, 2, 16, 16), np.uint16), imagej=True, resolution=(5, 5),
                     metadata={"spacing": 0.2, "axes": "ZCYX"})
    assert "scale" not in _levels(path)["0"].metadata.attributes


def test_ome_tiff_stating_no_size_gets_no_scale(tmp_path):
    path = tmp_path / "unsized.ome.tif"
    tifffile.imwrite(path, np.zeros((3, 16, 16), np.uint8), ome=True, metadata={"axes": "ZYX"})
    attrs = _levels(path)["0"].metadata.attributes
    assert "scale" not in attrs and "units" not in attrs
