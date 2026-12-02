from pathlib import Path

import pytest

from fpv_flasher import firmware
from fpv_flasher.messages import UserError

from conftest import BOARD, FLASH_BASE, firmware_bytes, make_hex


def test_hex_is_parsed_with_its_own_address(tmp_path):
    data = firmware_bytes()
    path = tmp_path / "fw.hex"
    path.write_text(make_hex(FLASH_BASE, data))
    image = firmware.load_firmware(path)
    assert image.fmt == "hex"
    assert image.segments == [(FLASH_BASE, data)]


def test_hex_checksum_error_names_the_line(tmp_path):
    lines = make_hex(FLASH_BASE, firmware_bytes()).splitlines()
    lines[2] = lines[2][:-2] + ("00" if lines[2][-2:] != "00" else "01")
    path = tmp_path / "fw.hex"
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(UserError) as err:
        firmware.load_firmware(path)
    assert err.value.code == "E_HEX_CORRUPT"
    assert "line 3" in err.value.rendered.what


def test_truncated_hex_is_refused(tmp_path):
    text = make_hex(FLASH_BASE, firmware_bytes())
    path = tmp_path / "fw.hex"
    path.write_text("\n".join(text.splitlines()[:-1]) + "\n")
    with pytest.raises(UserError) as err:
        firmware.load_firmware(path)
    assert err.value.code == "E_HEX_CORRUPT"
    assert "cut short" in err.value.rendered.what


def test_separate_blocks_stay_separate(tmp_path):
    path = tmp_path / "fw.hex"
    path.write_text(make_hex(0x1000, b"\x01" * 32, (0x1020, b"\x02" * 16), (0x7000, b"\x03" * 16)))
    image = firmware.load_firmware(path)
    # touching blocks are joined; the gap before 0x7000 is kept, never filled
    assert image.segments == [(0x1000, b"\x01" * 32 + b"\x02" * 16), (0x7000, b"\x03" * 16)]
    assert image.size == 64


def test_overlapping_segments_are_refused():
    with pytest.raises(UserError) as err:
        firmware.normalize_segments([(0x1000, b"\x01" * 16), (0x1008, b"\x02" * 16)])
    assert err.value.code == "E_HEX_CORRUPT"


def test_hex_text_named_bin_is_refused(tmp_path):
    path = tmp_path / "fw.bin"
    path.write_text(make_hex(FLASH_BASE, firmware_bytes()))
    with pytest.raises(UserError) as err:
        firmware.load_firmware(path)
    assert err.value.code == "E_HEX_AS_BIN"


def test_bin_has_no_address_until_resolved(tmp_path):
    path = tmp_path / "fw.bin"
    path.write_bytes(firmware_bytes())
    image = firmware.load_firmware(path)
    assert image.fmt == "bin" and image.base_address is None


@pytest.mark.parametrize("name,code", [("fw.bin", "E_BIN_EMPTY"), ("fw.txt", "E_FILE_TYPE"), ("missing.hex", "E_FILE_MISSING")])
def test_bad_files(tmp_path, name, code):
    path = tmp_path / name
    if name != "missing.hex":
        path.write_bytes(b"")
    with pytest.raises(UserError) as err:
        firmware.load_firmware(path)
    assert err.value.code == code


def test_store_part_keeps_the_original(tmp_path):
    path = tmp_path / "fw.hex"
    text = make_hex(FLASH_BASE, firmware_bytes())
    path.write_text(text)
    image = firmware.load_firmware(path)
    stored = firmware.store_part(image.data, tmp_path / "cache")
    assert stored.read_bytes() == image.data
    assert path.read_text() == text


@pytest.mark.parametrize("stem,version,target", [
    ("betaflight_2026.6.2_STM32G474_BETAFPVG473_V3_06f80064", "2026.6.2", "BETAFPVG473_V3"),
    ("betaflight_4.4.2_STM32F405_SPEEDYBEEF405V3", "4.4.2", "SPEEDYBEEF405V3"),
    ("pavo20", None, None),
])
def test_file_name_hints(stem, version, target):
    assert firmware.parse_name(Path(stem + ".hex")) == (version, target)


def _image(tmp_path, name, board_in_image):
    path = tmp_path / name
    path.write_bytes(firmware_bytes(board_in_image))
    return firmware.load_firmware(path)


def test_target_match_from_contents(tmp_path):
    verdict, evidence = firmware.match_target(BOARD, _image(tmp_path, "anything.bin", BOARD))
    assert verdict == firmware.MATCH_LIKELY and evidence


def test_target_prefix_is_not_a_match(tmp_path):
    # TESTBOARD must not match an image built for TESTBOARD_V2
    verdict, _ = firmware.match_target("TESTBOARD", _image(tmp_path, "anything.bin", "TESTBOARD_V2"))
    assert verdict == firmware.UNKNOWN


def test_target_mismatch_from_file_name(tmp_path):
    image = _image(tmp_path, "betaflight_4.5.1_STM32F405_OTHERBOARD.bin", "OTHERBOARD")
    verdict, _ = firmware.match_target(BOARD, image)
    assert verdict == firmware.MISMATCH_LIKELY


def test_target_unknown_without_evidence(tmp_path):
    verdict, _ = firmware.match_target(BOARD, _image(tmp_path, "custom.bin", "NOPE"))
    assert verdict == firmware.UNKNOWN
