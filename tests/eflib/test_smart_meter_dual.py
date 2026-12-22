import struct

import pytest
from pytest_mock import MockerFixture

from custom_components.ef_ble.eflib.devices.smart_meter_dual import Device
from custom_components.ef_ble.eflib.packet import Packet
from custom_components.ef_ble.eflib.pb import bk622_common_pb2

# CT2 field numbers, see the comment at the top of smart_meter_dual.py
VOLTAGE, CURRENT, POWER, FLAG, TOTAL = 985, 988, 991, 994, 998


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _float_field(number: int, value: float) -> bytes:
    return _varint(number << 3 | 5) + struct.pack("<f", value)


def _flag_field(number: int, value: bool) -> bytes:
    return _varint(number << 3) + _varint(int(value))


def _ct1(active=(True, True, True)) -> bytes:
    msg = bk622_common_pb2.DisplayPropertyUpload()
    msg.grid_connection_vol_L1 = 231.5
    msg.grid_connection_amp_L1 = 1.25
    msg.grid_connection_power_L1 = 289.0
    msg.grid_connection_flag_L1 = active[0]
    msg.grid_connection_flag_L2 = active[1]
    msg.grid_connection_flag_L3 = active[2]
    return msg.SerializeToString()


def _ct2(
    volts=(230.0, 229.0, 228.0),
    amps=(1.0, 2.0, 3.0),
    watts=(100.0, 200.0, 300.0),
    flags=(True, True, True),
    total=600.0,
) -> bytes:
    out = b""
    for i in range(3):
        out += _float_field(VOLTAGE + i, volts[i])
        out += _float_field(CURRENT + i, amps[i])
        out += _float_field(POWER + i, watts[i])
        out += _flag_field(FLAG + i, flags[i])
    return out + _float_field(TOTAL, total)


def _packet(payload: bytes) -> Packet:
    return Packet(0x02, 0x20, 0xFE, 0x15, payload)


@pytest.fixture
def device(mocker: MockerFixture):
    ble_dev = mocker.Mock()
    ble_dev.address = "AA:BB:CC:DD:EE:FF"
    adv_data = mocker.MagicMock()
    device = Device(ble_dev, adv_data, "ES81Z00000000000")
    device._conn = mocker.AsyncMock()
    return device


async def test_ct2_fields_land_on_the_right_clamp(device):
    assert await device.data_parse(_packet(_ct1() + _ct2())) is True

    assert device.ct2_l1_voltage == 230.0
    assert device.ct2_l2_voltage == 229.0
    assert device.ct2_l3_voltage == 228.0
    assert device.ct2_l1_current == 1.0
    assert device.ct2_l2_current == 2.0
    assert device.ct2_l3_current == 3.0
    assert device.ct2_l1_power == 100.0
    assert device.ct2_l2_power == 200.0
    assert device.ct2_l3_power == 300.0
    assert device.ct2_l1_active is True


async def test_ct1_decode_is_unchanged(device):
    await device.data_parse(_packet(_ct1() + _ct2()))

    assert device.l1_voltage == 231.5
    assert device.l1_current == 1.25
    assert device.l1_power == 289.0


async def test_channel_total_is_kept(device):
    watts = (100.0, 200.0, 312.34)
    await device.data_parse(_packet(_ct1() + _ct2(watts=watts, total=612.34)))

    assert device.pv_power_sum == 612.3


async def test_inactive_flag_zeroes_only_its_clamp(device):
    await device.data_parse(_packet(_ct1() + _ct2(flags=(True, False, True))))

    assert device.ct2_l2_active is False
    assert device.ct2_l2_power == 0
    assert device.ct2_l2_current == 0
    assert device.ct2_l2_voltage == 0
    assert device.ct2_l1_power == 100.0
    assert device.ct2_l3_power == 300.0


async def test_payload_without_ct2_leaves_fields_untouched(device):
    await device.data_parse(_packet(_ct1() + _ct2()))
    await device.data_parse(_packet(_ct1()))

    assert device.ct2_l1_power == 100.0
    assert device.ct2_l3_voltage == 228.0
    assert device.pv_power_sum == 600.0


async def test_payload_without_ct2_on_new_device_sets_nothing(device):
    await device.data_parse(_packet(_ct1()))

    assert device.ct2_l1_power is None
    assert device.ct2_l1_active is None
    assert device.pv_power_sum is None


@pytest.mark.parametrize("cut", [1, 2, 3, 5, 9])
async def test_truncated_payload_does_not_raise(device, cut):
    payload = _ct1() + _ct2()
    await device.data_parse(_packet(payload[:-cut]))


def _ct1_l3(volt=228.9, amp=4.93, watt=1118.6, total=1118.6, flag=True) -> bytes:
    msg = bk622_common_pb2.DisplayPropertyUpload()
    msg.pow_get_sys_grid = total
    for phase in (1, 2):
        setattr(msg, f"grid_connection_vol_L{phase}", 228.7)
        setattr(msg, f"grid_connection_amp_L{phase}", 0.0)
        setattr(msg, f"grid_connection_power_L{phase}", 0.0)
        setattr(msg, f"grid_connection_flag_L{phase}", True)
    msg.grid_connection_vol_L3 = volt
    msg.grid_connection_amp_L3 = amp
    msg.grid_connection_power_L3 = watt
    msg.grid_connection_flag_L3 = flag
    return msg.SerializeToString()


# Shapes seen on a real meter on 2026-12-22: a frame that passes every checksum and
# parses to its last byte, with garbage in some of its floats
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(_ct1_l3(watt=9.78e32) + _ct2(), id="huge-power"),
        pytest.param(_ct1_l3(total=1.5e31) + _ct2(), id="huge-total"),
        pytest.param(_ct1_l3(volt=-4.5e-08, amp=782.465) + _ct2(), id="bad-current"),
        pytest.param(_ct1_l3(volt=float("nan")) + _ct2(), id="nan"),
        pytest.param(_ct1_l3(watt=float("inf")) + _ct2(), id="inf"),
        pytest.param(_ct1_l3(watt=0.0) + _ct2(), id="phase-lost-from-total"),
        pytest.param(_ct1_l3() + _ct2(amps=(3.8e-37, 2.0, 3.0)), id="ct2-denormal"),
        pytest.param(_ct1_l3() + _ct2(watts=(100.0, -8.9e23, 300.0)), id="ct2-power"),
    ],
)
async def test_corrupt_frame_is_dropped_whole(device, payload):
    good = _ct1_l3() + _ct2()
    await device.data_parse(_packet(good))
    before = {name: getattr(device, name) for name in ("l3_power", "l3_current")}
    before |= {f"ct2_l{n}_power": getattr(device, f"ct2_l{n}_power") for n in (1, 2, 3)}
    before["l3_voltage"] = device.l3_voltage

    assert await device.data_parse(_packet(payload)) is True

    assert {name: getattr(device, name) for name in before} == before
    assert device.updated_fields <= {"corrupt_frames"}


async def test_good_frame_after_a_corrupt_one_is_used(device):
    await device.data_parse(_packet(_ct1_l3(watt=9.78e32) + _ct2()))
    await device.data_parse(_packet(_ct1_l3(watt=1100.0, total=1100.0) + _ct2()))

    assert device.l3_power == 1100.0


@pytest.mark.parametrize(
    ("volt", "amp", "watt"),
    [(0.0, 0.0, 0.0), (229.0, 0.0, 0.0), (229.0, 32.0, -7328.0), (229.0, 0.05, 0.4)],
)
async def test_physical_frames_are_kept(device, volt, amp, watt):
    await device.data_parse(_packet(_ct1_l3(volt, amp, watt, watt) + _ct2()))

    assert device.l3_power == pytest.approx(watt, abs=0.01)


async def test_corrupt_frames_are_counted_from_zero(device):
    await device.data_parse(_packet(_ct1_l3() + _ct2()))
    assert device.corrupt_frames == 0

    seen = []
    device.register_state_update_callback(seen.append, "corrupt_frames")
    for _ in range(3):
        await device.data_parse(_packet(_ct1_l3(watt=9.78e32) + _ct2()))

    assert device.corrupt_frames == 3
    assert seen == [1, 2, 3]
    assert device.l3_power == pytest.approx(1118.6, abs=0.01)


async def test_a_good_frame_keeps_the_count(device):
    await device.data_parse(_packet(_ct1_l3(watt=9.78e32) + _ct2()))
    await device.data_parse(_packet(_ct1_l3() + _ct2()))

    assert device.corrupt_frames == 1
