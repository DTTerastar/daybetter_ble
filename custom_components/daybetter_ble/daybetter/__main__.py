"""Print what every strip in range reports: python -m daybetter [-v]. Changes nothing."""
import asyncio
import logging
import sys

from bleak import BleakScanner

from . import Strip


async def main() -> None:
    found = await BleakScanner.discover(10, return_adv=True)
    strips = [(d, a) for d, a in found.values() if (a.local_name or d.name or "").startswith("P06C_")]
    if not strips:
        print("no strips found")
    for device, adv in strips:
        strip = Strip(device.address, lambda device=device: device)
        try:
            state = await strip.read()
            print(adv.local_name or device.name, f"{adv.rssi} dBm", state or "connected, but no answer")
        except Exception as err:  # noqa: BLE001 - go on with the next strip
            print(adv.local_name or device.name, f"{adv.rssi} dBm", f"failed: {err!r}")
        finally:
            await strip.disconnect()


if "-v" in sys.argv:
    logging.basicConfig(format="%(asctime)s %(message)s")
    logging.getLogger("daybetter").setLevel(logging.DEBUG)
asyncio.run(main())
