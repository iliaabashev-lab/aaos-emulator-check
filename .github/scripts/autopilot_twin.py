"""Кнопка АВТОПИЛОТ-ELS27 на двойнике: Android и adb настоящие, модельный только адаптер.

Двойник не умеет быть машиной с разъёмом OBD, поэтому ELS27 и блок ГУ заменяет FakeELS27 из
тестов. Дальше работает та же программа, что у машины: служебная процедура, ожидание adb,
проверка кабеля 1 МБ, запись, перезагрузка, приёмка, а с ключом --undo откат.

    python .github/scripts/autopilot_twin.py --serial emulator-5558 --adb-port 5040 --vin VIN ...
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bz3x_studio import cli_autopilot, cli_obd
from bz3x_studio.cli import main
from bz3x_studio.obd.power import LaptopPower
from tests.obd.fake_els27 import FakeELS27, HeadUnit


def run() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--serial", required=True)
    parser.add_argument("--adb-port", type=int, required=True)
    parser.add_argument("--vin", required=True)
    twin, rest = parser.parse_known_args()

    fake = FakeELS27(HeadUnit(vin=twin.vin))
    cli_obd.TRANSPORT = lambda _port: fake
    cli_obd.PORTS = lambda: [fake.name]
    cli_obd.LATENCY = lambda _port: None
    cli_obd.CLOCK = fake.clock
    cli_obd.LAPTOP = lambda: LaptopPower(80, True)
    # Эмулятор автопилот за машину не принимает: до процедуры его «не видно», после видно.
    cli_autopilot.ADB_VISIBLE = lambda _args, _bound, _vin: fake.unit.usb_enabled
    cli_autopilot.ADB_STATES = lambda _args: {}
    button = cli_autopilot.cmd_autopilot

    def on_twin(args: argparse.Namespace) -> int:
        args.serial, args.adb_port, args.allow_emulator = twin.serial, twin.adb_port, True
        return button(args)

    cli_autopilot.cmd_autopilot = on_twin
    code = main(["autopilot", "--non-interactive", "--yes", *rest])
    print(f"ELS27: процедура USB вызвана {len(fake.procedure_state)} раз")
    for problem in fake.violations:
        print(f"НЕТ запрещённая команда адаптеру: {problem}")
    return 3 if fake.violations else code


if __name__ == "__main__":
    sys.exit(run())
