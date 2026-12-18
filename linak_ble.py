"""
Linak BLE2LIN / DPG Desk Controller for Windows (Native WinRT GATT + Bleak Scanner).

Why native WinRT GATT?
On Windows, paired Linak BLE2LIN adapters often stay connected to the OS and stop
advertising, which causes standard BleakClient(address) scans to fail with
"Device was not found". Opening the paired device directly via WinRT
BluetoothLEDevice.from_bluetooth_address_async() connects immediately and reliably.
"""

import asyncio
import struct
import uuid
from dataclasses import dataclass
from typing import Callable, List, Optional

from bleak import BleakScanner
from winrt.windows.devices.bluetooth import (
    BluetoothCacheMode,
    BluetoothConnectionStatus,
    BluetoothLEDevice,
)
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue,
    GattCommunicationStatus,
    GattOpenStatus,
    GattSession,
    GattSharingMode,
    GattWriteOption,
)
from winrt.windows.devices.enumeration import DeviceInformation
from winrt.windows.storage.streams import DataReader, DataWriter

# Standard LINAK Desk BLE GATT UUIDs
UUID_CONTROL_SERVICE = uuid.UUID("99fa0001-338a-1024-8a49-009c0215f78a")
UUID_CONTROL_CMD = uuid.UUID("99fa0002-338a-1024-8a49-009c0215f78a")
UUID_CONTROL_ERR = uuid.UUID("99fa0003-338a-1024-8a49-009c0215f78a")

UUID_DPG_SERVICE = uuid.UUID("99fa0010-338a-1024-8a49-009c0215f78a")
UUID_DPG_CHAR = uuid.UUID("99fa0011-338a-1024-8a49-009c0215f78a")

UUID_REF_OUT_SERVICE = uuid.UUID("99fa0020-338a-1024-8a49-009c0215f78a")
UUID_REFERENCE_OUTPUT = uuid.UUID("99fa0021-338a-1024-8a49-009c0215f78a")  # Height + Speed

UUID_REF_IN_SERVICE = uuid.UUID("99fa0030-338a-1024-8a49-009c0215f78a")
UUID_REFERENCE_INPUT = uuid.UUID("99fa0031-338a-1024-8a49-009c0215f78a")  # Target Height

# Control command payloads (little-endian uint16)
CMD_UP = bytes([0x47, 0x00])
CMD_DOWN = bytes([0x46, 0x00])
CMD_STOP = bytes([0xFF, 0x00])
CMD_WAKEUP = bytes([0xFE, 0x00])
CMD_REF_STOP = bytes([0x01, 0x80])

LINAK_KEYWORDS = ("ble2lin", "desk", "linak", "dpg", "idasen")


@dataclass
class DiscoveredDesk:
    address: str
    name: str
    rssi: int
    paired: bool = False


def _mac_to_int(address: str) -> int:
    clean = address.replace(":", "").replace("-", "").strip()
    return int(clean, 16)


def _int_to_mac(addr_int: int) -> str:
    hex_str = f"{addr_int:012X}"
    return ":".join(hex_str[i : i + 2] for i in range(0, 12, 2))


def _buffer_to_bytes(ibuf) -> bytes:
    if ibuf is None or ibuf.length == 0:
        return b""
    reader = DataReader.from_buffer(ibuf)
    return bytes(reader.read_byte() for _ in range(ibuf.length))


def _bytes_to_buffer(data: bytes):
    writer = DataWriter()
    for b in data:
        writer.write_byte(b)
    return writer.detach_buffer()


class LinakDeskController:
    """Async WinRT BLE controller for Linak desks (BLE2LIN / DPG / Idasen)."""

    def __init__(
        self,
        base_height_cm: float = 62.0,
        on_height: Optional[Callable[[float, float, int], None]] = None,
        on_status: Optional[Callable[[bool, str], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ):
        self.base_height_cm = base_height_cm
        self.on_height = on_height  # (height_cm, raw_cm, speed)
        self.on_status = on_status  # (connected, message)
        self.on_log = on_log

        self._dev: Optional[BluetoothLEDevice] = None
        self._session: Optional[GattSession] = None
        self._services = []
        self._ctrl_char = None
        self._err_char = None
        self._dpg_char = None
        self._height_char = None
        self._ref_in_char = None
        self._notify_token = None
        self._err_token = None
        self._dpg_token = None
        self._conn_token = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        self._address: Optional[str] = None
        self._device_name: str = ""
        self._connected: bool = False
        self._move_task: Optional[asyncio.Task] = None
        self._keepalive_task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

        self.raw_height: int = 0  # in 0.1 mm units
        self.speed: int = 0
        self.has_ref_input: bool = False

    def _log(self, msg: str) -> None:
        if self.on_log:
            self.on_log(msg)

    def _set_status(self, connected: bool, msg: str) -> None:
        self._connected = connected
        if self.on_status:
            self.on_status(connected, msg)

    @property
    def is_connected(self) -> bool:
        return bool(self._connected and self._dev is not None and self._ctrl_char is not None)

    @property
    def height_cm(self) -> float:
        return self.base_height_cm + (self.raw_height / 100.0)

    def raw_to_cm(self, raw: int) -> float:
        return self.base_height_cm + (raw / 100.0)

    def cm_to_raw(self, cm: float) -> int:
        raw = int(round((cm - self.base_height_cm) * 100.0))
        return max(0, min(65000, raw))

    async def scan(self, timeout: float = 5.0) -> List[DiscoveredDesk]:
        """Find both Windows-paired Linak BLE devices and advertising BLE devices."""
        self._log("Eşli ve yakındaki Linak BLE cihazları aranıyor...")
        found_map = {}

        # 1. Check already-paired Windows BLE devices first (works even if not advertising)
        try:
            selector = BluetoothLEDevice.get_device_selector_from_pairing_state(True)
            infos = await DeviceInformation.find_all_async_aqs_filter(selector)
            for info in infos:
                name = info.name or ""
                if any(k in name.lower() for k in LINAK_KEYWORDS):
                    try:
                        ble_dev = await BluetoothLEDevice.from_id_async(info.id)
                        if ble_dev is not None:
                            mac = _int_to_mac(ble_dev.bluetooth_address)
                            found_map[mac] = DiscoveredDesk(
                                address=mac,
                                name=ble_dev.name or name,
                                rssi=0,
                                paired=True,
                            )
                            ble_dev.close()
                    except Exception:
                        pass
        except Exception as e:
            self._log(f"Eşli cihaz tarama uyarısı: {e}")

        # 2. Also scan for advertising BLE devices
        try:
            adv_devices = await BleakScanner.discover(timeout=timeout, return_adv=True)
            for addr, (dev, adv) in adv_devices.items():
                name = dev.name or adv.local_name or ""
                uuids = [u.lower() for u in (adv.service_uuids or [])]
                is_linak = any(k in name.lower() for k in LINAK_KEYWORDS) or any(
                    u.startswith("99fa") for u in uuids
                )
                if is_linak and addr.upper() not in found_map:
                    found_map[addr.upper()] = DiscoveredDesk(
                        address=addr.upper(),
                        name=name or "Linak Desk",
                        rssi=adv.rssi if adv.rssi is not None else -100,
                        paired=False,
                    )
        except Exception as e:
            self._log(f"BLE yayın tarama uyarısı: {e}")

        desks = list(found_map.values())
        desks.sort(key=lambda d: (not d.paired, -d.rssi))
        self._log(f"Tarama tamamlandı: {len(desks)} Linak cihazı bulundu.")
        return desks

    def _parse_height(self, raw: bytes) -> None:
        if len(raw) < 4:
            return
        raw_h, speed = struct.unpack("<Hh", raw[:4])
        self.raw_height = raw_h
        self.speed = speed
        if self.on_height:
            self.on_height(self.raw_to_cm(raw_h), raw_h / 100.0, speed)

    def _on_err_value_changed(self, _sender, args) -> None:
        try:
            raw = _buffer_to_bytes(args.characteristic_value)
            if raw and self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(
                    self._log, f"Masa durum/hata bildirimi (99fa0003): {raw.hex()}"
                )
        except Exception:
            pass

    def _on_height_value_changed(self, _sender, args) -> None:
        try:
            raw = _buffer_to_bytes(args.characteristic_value)
            if self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(self._parse_height, raw)
            else:
                self._parse_height(raw)
        except Exception:
            pass

    def _on_connection_status_changed(self, sender, _args) -> None:
        try:
            status = sender.connection_status
            if self._loop and self._loop.is_running():
                if status == BluetoothConnectionStatus.DISCONNECTED:
                    self._loop.call_soon_threadsafe(self._handle_disconnect_event)
                elif status == BluetoothConnectionStatus.CONNECTED:
                    self._loop.call_soon_threadsafe(self._handle_reconnect_event)
        except Exception:
            pass

    def _handle_disconnect_event(self) -> None:
        if self._connected:
            self._log("BLE bağlantısı geçici olarak koptu (yeniden bağlanılması bekleniyor)...")
            self._set_status(False, "Yeniden bağlanıyor...")

    def _handle_reconnect_event(self) -> None:
        if self._dev is not None and self._ctrl_char is not None and not self._connected:
            self._log(f"BLE bağlantısı geri geldi: {self._device_name}")
            self._set_status(True, f"Bağlı: {self._device_name}")
            if self._loop and self._loop.is_running():
                self._loop.create_task(self.read_height_once())

    def _start_keepalive(self) -> None:
        self._stop_keepalive()

        async def _ka():
            try:
                while self._dev is not None and self._ctrl_char is not None:
                    await asyncio.sleep(8.0)
                    if self.is_connected and (self._move_task is None or self._move_task.done()):
                        await self.read_height_once()
            except asyncio.CancelledError:
                pass

        if self._loop and self._loop.is_running():
            self._keepalive_task = self._loop.create_task(_ka())

    def _stop_keepalive(self) -> None:
        if self._keepalive_task and not self._keepalive_task.done():
            self._keepalive_task.cancel()
        self._keepalive_task = None

    async def _get_char(self, dev: BluetoothLEDevice, svc_uuid: uuid.UUID, char_uuid: uuid.UUID, cache_mode):
        svc_res = await dev.get_gatt_services_for_uuid_async(svc_uuid, cache_mode)
        if svc_res.status != GattCommunicationStatus.SUCCESS or not svc_res.services:
            return None, None, f"Servis alınamadı ({GattCommunicationStatus(svc_res.status).name})"
        svc = svc_res.services[0]
        self._services.append(svc)

        open_status = await svc.open_async(GattSharingMode.SHARED_READ_AND_WRITE)
        if open_status == GattOpenStatus.SHARING_VIOLATION:
            return svc, None, "SHARING_VIOLATION"

        ch_res = await svc.get_characteristics_for_uuid_async(char_uuid, cache_mode)
        if ch_res.status != GattCommunicationStatus.SUCCESS or not ch_res.characteristics:
            return svc, None, f"Karakteristik alınamadı ({GattCommunicationStatus(ch_res.status).name})"
        return svc, ch_res.characteristics[0], ""

    async def connect(
        self,
        address: str,
        name: str = "",
        use_cached_services: bool = False,
    ) -> bool:
        """Connect directly to a Linak BLE desk via WinRT and subscribe to height updates."""
        await self.disconnect()
        self._loop = asyncio.get_running_loop()

        self._address = address.upper()
        self._device_name = name or self._address
        self._set_status(False, f"{self._device_name} bağlanıyor...")
        self._log(f"WinRT ile bağlanılıyor: {self._device_name} ({self._address})...")

        cache_mode = (
            BluetoothCacheMode.CACHED
            if use_cached_services
            else BluetoothCacheMode.UNCACHED
        )

        try:
            addr_int = _mac_to_int(self._address)
            dev = None
            # Prefer opening via paired DeviceInformation ID if available (preserves Random address + keys)
            try:
                sel = BluetoothLEDevice.get_device_selector_from_pairing_state(True)
                infos = await DeviceInformation.find_all_async_aqs_filter(sel)
                mac_lower = self._address.lower()
                for info in infos:
                    if mac_lower in (info.id or "").lower():
                        dev = await BluetoothLEDevice.from_id_async(info.id)
                        break
            except Exception:
                pass
            if dev is None:
                dev = await BluetoothLEDevice.from_bluetooth_address_async(addr_int)
            if dev is None:
                raise RuntimeError("Cihaz Windows Bluetooth yığınında bulunamadı.")

            self._dev = dev
            if dev.name:
                self._device_name = dev.name

            # Keep BLE GATT session alive while connected
            try:
                session = await GattSession.from_device_id_async(dev.bluetooth_device_id)
                if session is not None:
                    session.maintain_connection = True
                    self._session = session
            except Exception:
                pass

            # Subscribe to connection status changes
            self._conn_token = dev.add_connection_status_changed(
                self._on_connection_status_changed
            )

            # 1. Control characteristic (required) — try requested cache mode, then fallback to CACHED
            ctrl_svc, ctrl_char, err = await self._get_char(
                dev, UUID_CONTROL_SERVICE, UUID_CONTROL_CMD, cache_mode
            )
            if ctrl_char is None and err != "SHARING_VIOLATION" and cache_mode != BluetoothCacheMode.CACHED:
                cache_mode = BluetoothCacheMode.CACHED
                ctrl_svc, ctrl_char, err = await self._get_char(
                    dev, UUID_CONTROL_SERVICE, UUID_CONTROL_CMD, cache_mode
                )
            if err == "SHARING_VIOLATION" or "ACCESS_DENIED" in err:
                raise RuntimeError(
                    "SHARING_VIOLATION: Başka bir uygulama (ör. Linak Desk Control) "
                    "BLE2LIN bağlantısını kilitli tutuyor. Lütfen onu kapatıp tekrar deneyin."
                )
            if ctrl_char is None:
                raise RuntimeError(
                    f"Linak kontrol servisi (99fa0002) açılamadı: {err}"
                )
            self._ctrl_char = ctrl_char

            # 1b. Control Error/Status characteristic (99fa0003) — many BLE2LIN units require CCCD enabled
            if ctrl_svc is not None:
                try:
                    err_res = await ctrl_svc.get_characteristics_for_uuid_async(
                        UUID_CONTROL_ERR, cache_mode
                    )
                    if err_res.status == GattCommunicationStatus.SUCCESS and err_res.characteristics:
                        err_char = err_res.characteristics[0]
                        self._err_char = err_char
                        self._err_token = err_char.add_value_changed(self._on_err_value_changed)
                        await err_char.write_client_characteristic_configuration_descriptor_async(
                            GattClientCharacteristicConfigurationDescriptorValue.NOTIFY
                        )
                except Exception:
                    pass

            # 1c. DPG characteristic (99fa0011) — enable NOTIFY if present
            try:
                _, dpg_char, _ = await self._get_char(
                    dev, UUID_DPG_SERVICE, UUID_DPG_CHAR, cache_mode
                )
                if dpg_char is not None:
                    self._dpg_char = dpg_char
                    self._dpg_token = dpg_char.add_value_changed(lambda _s, _a: None)
                    await dpg_char.write_client_characteristic_configuration_descriptor_async(
                        GattClientCharacteristicConfigurationDescriptorValue.NOTIFY
                    )
            except Exception:
                pass

            # 2. Height/Speed characteristic (read + notify) — MUST succeed live to confirm real radio link
            _, height_char, _ = await self._get_char(
                dev, UUID_REF_OUT_SERVICE, UUID_REFERENCE_OUTPUT, cache_mode
            )
            self._height_char = height_char
            if height_char is None:
                raise RuntimeError("Yükseklik servisi (99fa0021) bulunamadı.")

            read_res = await height_char.read_value_async(BluetoothCacheMode.UNCACHED)
            if read_res.status != GattCommunicationStatus.SUCCESS:
                raise RuntimeError(
                    f"Canlı radyo bağlantısı kurulamadı ({GattCommunicationStatus(read_res.status).name}, "
                    f"proto={read_res.protocol_error}). Windows Bluetooth eşleştirmesi bozuk/eski olabilir."
                )
            self._parse_height(_buffer_to_bytes(read_res.value))

            # Enable notifications
            self._notify_token = height_char.add_value_changed(
                self._on_height_value_changed
            )
            cccd_status = (
                await height_char.write_client_characteristic_configuration_descriptor_async(
                    GattClientCharacteristicConfigurationDescriptorValue.NOTIFY
                )
            )
            if cccd_status != GattCommunicationStatus.SUCCESS:
                self._log(f"Yükseklik bildirimi uyarısı (CCCD={cccd_status}).")

            # 3. Reference Input (target height) characteristic (optional)
            _, ref_in_char, _ = await self._get_char(
                dev, UUID_REF_IN_SERVICE, UUID_REFERENCE_INPUT, cache_mode
            )
            self._ref_in_char = ref_in_char
            self.has_ref_input = ref_in_char is not None

            self._log(
                f"Bağlandı: {self._device_name} | Yükseklik: {self.height_cm:.1f} cm "
                f"(RefInput: {'Var' if self.has_ref_input else 'Yok'})"
            )
            self._set_status(True, f"Bağlı: {self._device_name}")
            self._start_keepalive()
            return True

        except Exception as e:
            err_text = str(e)
            self._log(f"Bağlantı hatası: {err_text}")
            if "Unreachable" in err_text:
                self._log(
                    "İPUCU: Cihaza ulaşılamadı. Telefon bağlantısı varsa kapatın veya "
                    "masanın fişini 10 sn çekip takın."
                )
            await self._cleanup_handles()
            self._set_status(False, "Bağlantı hatası")
            return False

    async def _cleanup_handles(self) -> None:
        self._stop_keepalive()
        for ch, tok in (
            (self._height_char, self._notify_token),
            (self._err_char, self._err_token),
            (self._dpg_char, self._dpg_token),
        ):
            if ch is not None:
                try:
                    if tok is not None:
                        ch.remove_value_changed(tok)
                    await ch.write_client_characteristic_configuration_descriptor_async(
                        GattClientCharacteristicConfigurationDescriptorValue.NONE
                    )
                except Exception:
                    pass
        self._notify_token = None
        self._err_token = None
        self._dpg_token = None
        self._height_char = None
        self._err_char = None
        self._dpg_char = None
        self._ctrl_char = None
        self._ref_in_char = None
        self.has_ref_input = False

        for svc in self._services:
            try:
                svc.close()
            except Exception:
                pass
        self._services.clear()

        if self._session is not None:
            try:
                self._session.maintain_connection = False
                self._session.close()
            except Exception:
                pass
        self._session = None

        if self._dev is not None:
            try:
                if self._conn_token is not None:
                    self._dev.remove_connection_status_changed(self._conn_token)
                self._dev.close()
            except Exception:
                pass
        self._conn_token = None
        self._dev = None

    async def disconnect(self) -> None:
        """Stop any motion and cleanly release WinRT GATT handles."""
        await self.stop()
        await self._cleanup_handles()
        self._set_status(False, "Bağlı değil")

    async def _cancel_move_task(self) -> None:
        self._stop_event.set()
        if self._move_task and not self._move_task.done():
            self._move_task.cancel()
            try:
                await self._move_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._move_task = None
        self._stop_event.clear()

    async def _write_char(self, char, payload: bytes, with_response: bool = True, log_errors: bool = True) -> bool:
        if not self.is_connected or char is None:
            return False
        buf = _bytes_to_buffer(payload)
        opt = (
            GattWriteOption.WRITE_WITH_RESPONSE
            if with_response
            else GattWriteOption.WRITE_WITHOUT_RESPONSE
        )
        res = await char.write_value_with_result_async(buf, opt)
        if res.status == GattCommunicationStatus.SUCCESS:
            return True
        # Fallback to the other write option if first failed
        alt_opt = (
            GattWriteOption.WRITE_WITHOUT_RESPONSE
            if with_response
            else GattWriteOption.WRITE_WITH_RESPONSE
        )
        res2 = await char.write_value_with_result_async(buf, alt_opt)
        if res2.status == GattCommunicationStatus.SUCCESS:
            return True
        if log_errors:
            self._log(
                f"Yazma hatası ({payload.hex()}): "
                f"{GattCommunicationStatus(res.status).name} (proto={res.protocol_error})"
            )
        return False

    async def _wakeup_sequence(self) -> None:
        """Standard Linak preflight wakeup: 0xFE00 then 0xFF00."""
        await self._write_char(self._ctrl_char, CMD_WAKEUP, with_response=True)
        await asyncio.sleep(0.05)
        await self._write_char(self._ctrl_char, CMD_STOP, with_response=True)
        await asyncio.sleep(0.05)

    async def read_height_once(self) -> Optional[float]:
        """Manually poll current height from 99fa0021."""
        if not self.is_connected or self._height_char is None:
            return None
        try:
            res = await self._height_char.read_value_async(BluetoothCacheMode.UNCACHED)
            if res.status == GattCommunicationStatus.SUCCESS:
                self._parse_height(_buffer_to_bytes(res.value))
                return self.height_cm
        except Exception:
            pass
        return None

    async def stop(self) -> None:
        """Immediately stop desk movement."""
        await self._cancel_move_task()
        if self.is_connected:
            try:
                await self._write_char(self._ctrl_char, CMD_STOP)
                if self.has_ref_input:
                    await self._write_char(self._ref_in_char, CMD_REF_STOP)
            except Exception as e:
                self._log(f"Durdurma komutu hatası: {e}")

    async def start_manual_move(self, direction: str) -> None:
        """
        Continuously move desk 'up' or 'down' until stop() is called.
        Linak requires repeated commands every ~150 ms to keep moving.
        """
        if not self.is_connected:
            self._log("Hareket için önce masaya bağlanın.")
            return

        await self._cancel_move_task()
        cmd = CMD_UP if direction == "up" else CMD_DOWN
        label = "Yukarı" if direction == "up" else "Aşağı"

        async def _loop():
            self._log(f"Manuel hareket başladı: {label}")
            try:
                await self._wakeup_sequence()
                first = True
                while not self._stop_event.is_set() and self.is_connected:
                    ok = await self._write_char(
                        self._ctrl_char, cmd, with_response=True, log_errors=first
                    )
                    first = False
                    if not ok:
                        break
                    await asyncio.sleep(0.15)
            except asyncio.CancelledError:
                pass
            except Exception as e:
                self._log(f"Hareket hatası: {e}")
            finally:
                if self.is_connected:
                    try:
                        await self._write_char(self._ctrl_char, CMD_STOP, with_response=True, log_errors=False)
                    except Exception:
                        pass

        self._move_task = asyncio.create_task(_loop())

    async def move_to_height(
        self,
        target_cm: float,
        use_ref_input: bool = True,
        tolerance_cm: float = 0.3,
        max_seconds: float = 35.0,
    ) -> None:
        """Move desk smoothly to a target height in cm."""
        if not self.is_connected:
            self._log("Hedef yüksekliğe gitmek için önce masaya bağlanın.")
            return

        await self._cancel_move_task()
        target_raw = self.cm_to_raw(target_cm)
        tol_raw = int(round(tolerance_cm * 100.0))

        async def _loop():
            self._log(f"Hedef yüksekliğe gidiliyor: {target_cm:.1f} cm (raw={target_raw})")
            start_time = asyncio.get_running_loop().time()
            stalled_count = 0
            last_raw = self.raw_height

            try:
                await self._wakeup_sequence()

                first = True
                while not self._stop_event.is_set() and self.is_connected:
                    diff = target_raw - self.raw_height
                    if abs(diff) <= tol_raw:
                        self._log(f"Hedefe ulaşıldı: {self.height_cm:.1f} cm")
                        break

                    if asyncio.get_running_loop().time() - start_time > max_seconds:
                        self._log("Zaman aşımı: hareket durduruldu.")
                        break

                    if use_ref_input and self.has_ref_input:
                        payload = struct.pack("<H", target_raw)
                        ok = await self._write_char(
                            self._ref_in_char, payload, with_response=True, log_errors=first
                        )
                    else:
                        cmd = CMD_UP if diff > 0 else CMD_DOWN
                        ok = await self._write_char(
                            self._ctrl_char, cmd, with_response=True, log_errors=first
                        )
                    first = False
                    if not ok:
                        break

                    await asyncio.sleep(0.18)

                    # Detect stall / physical limit / anti-collision
                    if abs(self.raw_height - last_raw) < 3 and self.speed == 0:
                        stalled_count += 1
                        if stalled_count >= 12:
                            self._log(
                                f"Masa hareket etmiyor (limit veya engel). "
                                f"Durduruldu: {self.height_cm:.1f} cm"
                            )
                            break
                    else:
                        stalled_count = 0
                        last_raw = self.raw_height

            except asyncio.CancelledError:
                self._log("Hedef hareket iptal edildi.")
            except Exception as e:
                self._log(f"Hedef hareket hatası: {e}")
            finally:
                if self.is_connected:
                    try:
                        await self._write_char(self._ctrl_char, CMD_STOP)
                        if self.has_ref_input:
                            await self._write_char(self._ref_in_char, CMD_REF_STOP)
                    except Exception:
                        pass

        self._move_task = asyncio.create_task(_loop())
