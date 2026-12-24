"""Read temperature and humidity from a Bosch BME680 over I2C or SPI.

Usage (on the Raspberry Pi):
    python3 bme680.py i2c            # address 0x77 (default)
    python3 bme680.py i2c --addr 0x76
    python3 bme680.py spi            # SPI bus 0, CE0

The BME680 picks its interface at power-up: if CS is ever pulled low it locks
into SPI mode until the next power cycle. So wire it for one bus at a time.

I2C wiring:  VIN->3V3 (pin 1), GND->GND (pin 6), SCK->SCL (pin 5), SDI->SDA (pin 3)
             SDO selects the address: GND = 0x76, 3V3 = 0x77. Leave CS unconnected or tied to 3V3.
SPI wiring:  VIN->3V3 (pin 1), GND->GND (pin 6), SCK->SCLK (pin 23),
             SDI->MOSI (pin 19), SDO->MISO (pin 21), CS->CE0 (pin 24)

Every register address, bit and constant below comes from the Bosch BME680
datasheet, BST-BME680-DS001-09, revision 1.9 (February 2024):
https://www.bosch-sensortec.com/media/boschsensortec/downloads/datasheets/bst-bme680-ds001.pdf
The comments cite its section and table numbers ("DS 5.3.1.6" = section
5.3.1.6). Table 20 (section 5.2, "Memory map") lists all registers in one place.
"""

import argparse
import struct
import time
from typing import Protocol

CHIP_ID = 0x61  # DS 5.3.1.6 "Chip id"

REG_CHIP_ID = 0xD0  # DS 5.3.1.6
REG_RESET = 0xE0  # DS 5.3.1.5 "Reset"
REG_STATUS = 0x73  # DS 5.3.1.4: spi_mem_page is bit 4; reachable from both SPI pages
REG_CTRL_GAS_1 = 0x71  # DS 5.3.3.6: run_gas is bit 4
REG_CTRL_HUM = 0x72  # DS 5.3.2.1: osrs_h is bits 2:0
REG_CTRL_MEAS = 0x74  # DS 5.3.2.2 / 5.3.1.3: osrs_t bits 7:5, osrs_p bits 4:2, mode bits 1:0
REG_MEAS_STATUS = 0x1D  # DS 5.3.5.1; data follows: press 0x1F-0x21, temp 0x22-0x24, hum 0x25-0x26 (DS 5.3.4)

SOFT_RESET_CMD = 0xB6  # DS 5.3.1.5
NEW_DATA = 0x80  # DS 5.3.5.1: new_data_0 is bit 7 of meas_status_0

# Oversampling codes (DS 5.3.2.1-5.3.2.3) and the forced mode code (DS 5.3.1.3)
OSRS_X1 = 0b001
OSRS_X2 = 0b010
MODE_FORCED = 0b01


class Bus(Protocol):
    """What BME680 needs from a bus: register reads and writes."""

    def read(self, reg: int, length: int) -> bytes: ...
    def write(self, reg: int, value: int) -> None: ...
    def close(self) -> None: ...


class I2CBus:
    # DS 6.2: the address is 0x76 with SDO tied to GND, 0x77 with SDO tied to VDDIO.
    def __init__(self, bus: int = 1, addr: int = 0x77) -> None:
        from smbus2 import SMBus

        self.bus = SMBus(bus)
        self.addr = addr

    def read(self, reg: int, length: int) -> bytes:
        return bytes(self.bus.read_i2c_block_data(self.addr, reg, length))

    def write(self, reg: int, value: int) -> None:
        self.bus.write_byte_data(self.addr, reg, value)

    def close(self) -> None:
        self.bus.close()


class SPIBus:
    """SPI access to the BME680's split register map.

    SPI addresses are only 7 bits, so the 256 registers are split into two
    pages: page 0 holds 0x80-0xFF and page 1 holds 0x00-0x7F. Bit 4 of the
    status register (0x73) selects the page. Bit 7 of the address byte is 1
    for a read and 0 for a write.

    See DS 5.1 and Table 19 for paging, DS 6.3 for the SPI framing (it
    accepts SPI modes 0 and 3), and DS 6.1 for how CS picks the interface.
    """

    def __init__(self, bus: int = 0, device: int = 0, speed_hz: int = 1_000_000) -> None:
        import spidev

        self.spi = spidev.SpiDev()
        self.spi.open(bus, device)
        self.spi.mode = 0
        self.spi.max_speed_hz = speed_hz
        self.page: int | None = None

    def _raw_read(self, addr: int, length: int) -> bytes:
        return bytes(self.spi.xfer2([addr | 0x80] + [0] * length)[1:])

    def _raw_write(self, addr: int, value: int) -> None:
        self.spi.xfer2([addr & 0x7F, value])

    def _select_page(self, reg: int) -> None:
        page = 0 if reg >= 0x80 else 1
        if page != self.page:
            status = self._raw_read(REG_STATUS, 1)[0]
            self._raw_write(REG_STATUS, (status & ~0x10) | (page << 4))
            self.page = page

    def read(self, reg: int, length: int) -> bytes:
        self._select_page(reg)
        return self._raw_read(reg & 0x7F, length)

    def write(self, reg: int, value: int) -> None:
        self._select_page(reg)
        self._raw_write(reg & 0x7F, value)
        if reg == REG_RESET and value == SOFT_RESET_CMD:
            self.page = 0  # a reset returns the sensor to page 0

    def close(self) -> None:
        self.spi.close()


class BME680:
    def __init__(self, bus: Bus) -> None:
        self.bus = bus

        chip_id = bus.read(REG_CHIP_ID, 1)[0]
        if chip_id != CHIP_ID:
            raise RuntimeError(
                f"Unexpected chip ID 0x{chip_id:02X} (expected 0x{CHIP_ID:02X}); check wiring"
            )

        bus.write(REG_RESET, SOFT_RESET_CMD)
        time.sleep(0.01)
        self._read_calibration()

    def _read_calibration(self) -> None:
        # Addresses: DS Table 11 (temperature) and Table 13 (humidity).
        c1 = self.bus.read(0x8A, 3)   # par_t2 (0x8A-0x8B), par_t3 (0x8C)
        c2 = self.bus.read(0xE1, 10)  # humidity coefficients, then par_t1 (0xE9-0xEA)

        self.par_t2: int
        self.par_t3: int
        self.par_t2, self.par_t3 = struct.unpack("<hb", c1)
        self.par_t1: int = struct.unpack("<H", c2[8:10])[0]

        self.par_h1: int = (c2[2] << 4) | (c2[1] & 0x0F)
        self.par_h2: int = (c2[0] << 4) | (c2[1] >> 4)
        self.par_h3: int
        self.par_h4: int
        self.par_h5: int
        self.par_h3, self.par_h4, self.par_h5 = struct.unpack("<bbb", c2[3:6])
        self.par_h6: int = c2[6]
        self.par_h7: int = struct.unpack("<b", c2[7:8])[0]

    def read(self) -> tuple[float, float]:
        """Take one forced-mode measurement. Returns (temperature_C, humidity_%)."""
        self.bus.write(REG_CTRL_GAS_1, 0x00)  # gas sensor off
        self.bus.write(REG_CTRL_HUM, OSRS_X1)
        # Writing ctrl_meas starts the measurement (pressure skipped).
        self.bus.write(REG_CTRL_MEAS, (OSRS_X2 << 5) | MODE_FORCED)

        for _ in range(100):
            time.sleep(0.01)
            data = self.bus.read(REG_MEAS_STATUS, 10)
            if data[0] & NEW_DATA:
                break
        else:
            raise TimeoutError("BME680 measurement did not complete")

        # DS 5.3.4.2-5.3.4.3: temperature is 20 bits (msb, lsb, top 4 bits of xlsb),
        # humidity 16 bits.
        temp_adc = (data[5] << 12) | (data[6] << 4) | (data[7] >> 4)
        hum_adc = (data[8] << 8) | data[9]

        temperature = self._compensate_temperature(temp_adc)
        humidity = self._compensate_humidity(hum_adc, temperature)
        return temperature, humidity

    # Floating-point compensation formulas: DS 3.3.1 "Temperature measurement"
    # and DS 3.3.3 "Humidity measurement".
    def _compensate_temperature(self, temp_adc: int) -> float:
        var1 = (temp_adc / 16384.0 - self.par_t1 / 1024.0) * self.par_t2
        var2 = (temp_adc / 131072.0 - self.par_t1 / 8192.0) ** 2 * (self.par_t3 * 16.0)
        t_fine = var1 + var2
        return t_fine / 5120.0

    def _compensate_humidity(self, hum_adc: int, temp_comp: float) -> float:
        var1 = hum_adc - (self.par_h1 * 16.0 + (self.par_h3 / 2.0) * temp_comp)
        var2 = var1 * (
            (self.par_h2 / 262144.0)
            * (
                1.0
                + (self.par_h4 / 16384.0) * temp_comp
                + (self.par_h5 / 1048576.0) * temp_comp * temp_comp
            )
        )
        var3 = self.par_h6 / 16384.0
        var4 = self.par_h7 / 2097152.0
        humidity = var2 + (var3 + var4 * temp_comp) * var2 * var2
        return min(max(humidity, 0.0), 100.0)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("interface", choices=["i2c", "spi"])
    parser.add_argument("--addr", type=lambda s: int(s, 0), default=0x77,
                        help="I2C address (0x76 or 0x77, default 0x77)")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="seconds between readings (default 1)")
    args = parser.parse_args()

    bus: Bus = I2CBus(addr=args.addr) if args.interface == "i2c" else SPIBus()
    try:
        sensor = BME680(bus)
        print(f"BME680 found over {args.interface.upper()}. Ctrl+C to stop.")
        while True:
            temperature, humidity = sensor.read()
            fahrenheit = temperature * 9 / 5 + 32
            print(f"Temperature: {fahrenheit:6.2f} °F   Humidity: {humidity:6.2f} %")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        bus.close()


if __name__ == "__main__":
    main()
