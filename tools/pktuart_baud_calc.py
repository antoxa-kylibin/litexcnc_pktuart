#!/usr/bin/env python3
"""
pktuart_baud_calc.py — калькулятор значений для пинов
baud-tuning-word / baud-silence-ticks канала pktuart.

Чистый расчёт, без HAL — просто печатает числа, которые дальше можно
вручную подставить через halcmd setp (или другой инструмент).

Формулы идентичны тем, что используются в самой прошивке
(firmware/pktuart.py, RS485PHY.__init__ и create_from_config):

    tuning_word    = int((baudrate / clk_freq) * 2**32)
    silence_ticks  = int(clk_freq * 3.5 * 11 / baudrate)   # 3.5 символа паузы

Использование:
    python3 pktuart_baud_calc.py 19200
    python3 pktuart_baud_calc.py 19200 --clk-freq 40000000
    python3 pktuart_baud_calc.py 1200 2400 4800 9600 19200 38400 57600 115200
"""

import argparse
import sys

# Colorlight 5A-75E: системная частота SoC согласно твоему JSON-конфигу
# сборки прошивки ("clock_frequency": 40000000). Если соберёшь прошивку
# под другую частоту — передай --clk-freq явно.
DEFAULT_CLK_FREQ = 40_000_000

# Должно совпадать с MIN_SUPPORTED_BAUDRATE в firmware/pktuart.py — под
# это значение зарезервирована ширина регистра silence_ticks.
MIN_SUPPORTED_BAUDRATE = 1200

STANDARD_BAUDRATES = [1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200]


def compute_baud_registers(baudrate: int, clk_freq: int):
    if baudrate < MIN_SUPPORTED_BAUDRATE:
        raise ValueError(
            f"baudrate={baudrate} ниже MIN_SUPPORTED_BAUDRATE="
            f"{MIN_SUPPORTED_BAUDRATE} — под него в прошивке не "
            f"зарезервирована ширина регистра silence_ticks."
        )

    tuning_word = int((baudrate / clk_freq) * 2**32) & 0xFFFFFFFF
    if tuning_word == 0:
        raise ValueError(
            f"baudrate={baudrate} слишком мал относительно clk_freq="
            f"{clk_freq} — tuning_word округлился до 0."
        )

    silence_ticks = int(clk_freq * 3.5 * 11 / baudrate)

    return tuning_word, silence_ticks


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('baudrates', type=int, nargs='+',
                     help=f"Один или несколько baudrate для расчёта. "
                          f"Стандартные: {STANDARD_BAUDRATES}")
    ap.add_argument('--clk-freq', type=int, default=DEFAULT_CLK_FREQ,
                     help=f"Системная тактовая частота SoC в Гц "
                          f"(по умолчанию {DEFAULT_CLK_FREQ})")
    args = ap.parse_args()

    for baudrate in args.baudrates:
        if baudrate not in STANDARD_BAUDRATES:
            print(f"# предупреждение: {baudrate} — нестандартное значение",
                  file=sys.stderr)
        try:
            tuning_word, silence_ticks = compute_baud_registers(
                baudrate, args.clk_freq)
        except ValueError as e:
            print(f"baudrate={baudrate}: ОШИБКА — {e}", file=sys.stderr)
            continue

        print(f"baudrate={baudrate}  (clk_freq={args.clk_freq})")
        print(f"  baud-tuning-word    = {tuning_word}   (0x{tuning_word:08X})")
        print(f"  baud-silence-ticks  = {silence_ticks}")
        print()


if __name__ == '__main__':
    main()
