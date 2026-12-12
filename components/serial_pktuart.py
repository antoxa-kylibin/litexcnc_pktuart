#!/usr/bin/env python3
"""
serial_pktuart.py — userspace-мост между виртуальным serial-портом
(PTY) и каналом litexcnc pktuart, чтобы стандартные компоненты
LinuxCNC вроде mb2hal могли работать с pktuart как с обычным
/dev/ttyUSB0, ничего не зная о том, что за ним на самом деле FPGA-канал.

Идея: mb2hal (через pyserial) открывает slave-часть PTY и работает с
ней как с настоящим COM-портом — пишет запрос, читает ответ, с обычными
serial-таймаутами. Мост на другом конце (master-часть PTY) видит эти
байты, дожидается "тишины" на линии (как реальный Modbus RTU
определяет конец кадра — 3.5 символа паузы), одним куском прогоняет
накопленный запрос через pktuart.NN.send-data/send-length, ждёт ответа,
пишет его обратно в PTY.

Запуск:
    python3 serial_pktuart.py -c pktuart.00 --symlink /tmp/serial_pktuart0

(Baud rate здесь не параметр моста — PTY не эмулирует реальную скорость
линии, и реальное ограничение по времени задаётся физикой RS485-
транзакции через pktuart (см. serial_pktuart_baud_calc.py, если нужно
менять реальную скорость линии — это делается отдельно, через
baud-tuning-word/baud-apply канала pktuart, а не здесь). Baud в
mb2hal.ini можно указывать любой разумный — на работу моста он не
влияет.)

После запуска в mb2hal.ini (или где у тебя настроен mb2hal) указываешь
DEVICE = /tmp/serial_pktuart0 — и всё, дальше это обычный Modbus master
поверх serial, mb2hal ничего специального знать не должен.

ВАЖНО: мост должен быть запущен и создать симлинк ДО того, как mb2hal
попытается открыть порт (например, отдельным loadusr в .hal-файле перед
загрузкой mb2hal, или systemd-сервисом, стартующим раньше LinuxCNC).

--- О доступе к HAL-пинам (важно для понимания кода ниже) ---

hal.component.__getitem__ (h[...]) работает ТОЛЬКО с пинами, которые
принадлежат ЭТОМУ компоненту (созданы через h.newpin()) — и для чтения,
и для записи. Пины канала pktuart.NN принадлежат другому компоненту
(litexcnc-driver), поэтому:
  - ЧИТАТЬ их (busy, error, recv-length, recv-data-*) можно глобально
    через hal.get_value('полное.имя') — не требует владения;
  - ПИСАТЬ в чужой IN-пин (send-data-*, send-length) напрямую нельзя.
    Мост заводит СВОИ OUT-пины и ОДИН РАЗ при старте связывает их
    (halcmd net) с целевыми IN-пинами канала — дальше запись в СВОЙ
    пин доходит до цели через HAL-сеть быстро, без повторных вызовов
    halcmd на каждую транзакцию (сеть создаётся один раз, не в hot path).

Это та же модель, что уже проверена и работает в pktuart_set_baud.py.
"""

import argparse
import os
import pty
import select
import subprocess
import sys
import time
import tty

import hal


def _halcmd(*args):
    """Запускает halcmd с переданными аргументами, бросает исключение
    с понятным сообщением при ошибке."""
    result = subprocess.run(
        ['halcmd', *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(
            f"halcmd {' '.join(args)} завершился с ошибкой: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout


def check_channel_pins(channel: str, max_packet_size: int, h: hal.component):
    """Проверяет, что все нужные HAL-пины канала pktuart существуют,
    ДО того как мост уйдёт в основной цикл. Читает глобально через
    hal.get_value() — работает для пинов любой направленности и
    владения. ВАЖНО: hal.get_value() требует уже созданного компонента
    (h передаётся сюда только чтобы корректно закрыть его через h.exit()
    при ошибке — сам get_value не привязан к владению).

    Без этой проверки опечатка в --channel или незагруженный компонент
    pktuart.NN приводит либо к ошибке при попытке netting чуть позже
    (менее понятной), либо к молчаливым "таймаутам" транзакций.
    """
    required = ['send-length', 'busy', 'error', 'recv-length']
    for idx in range(max_packet_size):
        required.append(f'send-data-{idx:02d}')
        required.append(f'recv-data-{idx:02d}')

    missing = []
    for name in required:
        pin = f'{channel}.{name}'
        try:
            hal.get_value(pin)
        except Exception:
            missing.append(pin)

    if missing:
        sys.stderr.write(
            f"Ошибка: канал '{channel}' не найден или неполон — "
            f"отсутствуют HAL-пины: {', '.join(missing[:6])}"
            + (f" и ещё {len(missing) - 6}" if len(missing) > 6 else "")
            + ".\n"
            "Проверь, что --channel указан верно (например 'pktuart.00' — "
            "с ведущим нулём в индексе канала) и что компонент pktuart "
            "уже загружен в HAL до запуска моста.\n"
        )
        # Компонент уже создан (hal.component() был вызван раньше, это
        # требование hal.get_value()) — закрываем его перед выходом,
        # иначе следующий запуск скрипта наткнётся на конфликт имён
        # в HAL ("component already exists").
        h.exit()
        sys.exit(1)


def setup_channel_link(h: hal.component, channel: str, max_packet_size: int,
                        comp_name: str):
    """Создаёт собственные OUT-пины моста (send-data-*, send-length) и
    ОДИН РАЗ связывает их с целевыми IN-пинами канала pktuart через
    halcmd net. Должно вызываться ДО h.ready().

    Возвращает список полных имён целевых пинов — нужен позже, чтобы
    корректно отвязать их (unlinkp) при завершении работы моста.
    """
    for idx in range(max_packet_size):
        h.newpin(f'send-data-{idx:02d}', hal.HAL_U32, hal.HAL_OUT)
    h.newpin('send-length', hal.HAL_U32, hal.HAL_OUT)


def link_channel_pins(channel: str, max_packet_size: int, comp_name: str):
    """Собственно связывание (halcmd net) — вызывается ПОСЛЕ h.ready(),
    т.к. до этого момента наши пины ещё не видны в HAL для команды net.
    Возвращает список связанных целевых пинов (для последующей отвязки)."""
    linked = []
    targets = {f'send-data-{idx:02d}': f'{channel}.send-data-{idx:02d}'
               for idx in range(max_packet_size)}
    targets['send-length'] = f'{channel}.send-length'

    for our_pin, target_pin in targets.items():
        sig_name = f'{comp_name}_{our_pin.replace("-", "_")}_sig'
        _halcmd('net', sig_name, f'{comp_name}.{our_pin}', target_pin)
        linked.append(target_pin)
    return linked


def unlink_channel_pins(linked, comp_name: str):
    """Отвязывает целевые пины канала (unlinkp) — чтобы следующий
    запуск моста (или любой другой инструмент) не наткнулся на "пин
    уже занят сигналом"."""
    for target_pin in linked:
        try:
            _halcmd('unlinkp', target_pin)
        except RuntimeError as e:
            sys.stderr.write(f"[{comp_name}] предупреждение: не удалось "
                              f"отвязать {target_pin}: {e}\n")


def make_transact(h: hal.component, channel: str):
    """Возвращает функцию transact(request_bytes) -> response_bytes для
    указанного канала pktuart. Запись — в СВОИ пины (уже связанные с
    каналом через net, см. link_channel_pins). Чтение — глобально через
    hal.get_value(), без ограничений по владению."""

    def transact(request: bytes, max_packet_size: int, timeout_s: float = 0.5):
        if len(request) > max_packet_size:
            # Молчаливо обрежем — реальный Modbus-кадр обычно укладывается
            # в разумный max_packet_size, но подстрахуемся от переполнения.
            request = request[:max_packet_size]

        for idx, b in enumerate(request):
            h[f'send-data-{idx:02d}'] = int(b)
        for idx in range(len(request), max_packet_size):
            h[f'send-data-{idx:02d}'] = 0
        h['send-length'] = len(request)

        t0 = time.monotonic()
        started = False
        while time.monotonic() - t0 < timeout_s:
            busy = hal.get_value(f'{channel}.busy')
            if busy:
                started = True
            elif started:
                break
            time.sleep(0.0005)
        else:
            return b''

        if hal.get_value(f'{channel}.error'):
            return b''

        recv_len = int(hal.get_value(f'{channel}.recv-length'))
        recv_len = max(0, min(recv_len, max_packet_size))
        return bytes(
            int(hal.get_value(f'{channel}.recv-data-{idx:02d}')) & 0xFF
            for idx in range(recv_len)
        )

    return transact


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('-n', '--name', default='serial_pktuart',
                     help='Имя HAL-компонента моста')
    ap.add_argument('-c', '--channel', default='pktuart.00',
                     help="Префикс HAL-пинов канала pktuart (например "
                          "'pktuart.00' — индекс канала с ведущим нулём)")
    ap.add_argument('--max-packet-size', type=int, default=16)
    ap.add_argument('--symlink', default='/tmp/serial_pktuart0',
                     help="Куда положить стабильный симлинк на slave-часть "
                          "PTY. По умолчанию /tmp — там обычно нет проблем "
                          "с правами доступа (в отличие от /dev, который "
                          "часто требует root/специальных udev-правил). "
                          "Без симлинка путь будет вида /dev/pts/N и "
                          "меняется при каждом перезапуске.")
    # Таймер "тишины" для определения конца кадра — тот же принцип 3.5
    # символа, что и в самой прошивке pktuart, но со стороны PTY можно
    # взять с запасом (мы работаем с уже собранными байтами от mb2hal,
    # а не с реальным UART-таймингом).
    ap.add_argument('--silence-ms', type=float, default=8.0,
                     help='Пауза без новых байт от mb2hal, после которой '
                          'считаем кадр запроса завершённым')
    ap.add_argument('--debug', action='store_true',
                    help='Печатать каждую транзакцию (запрос/ответ) для отладки')

    args = ap.parse_args()

    h = hal.component(args.name)

    # ВАЖНО: hal.get_value() требует уже созданного компонента (иначе
    # "RuntimeError: Cannot call before creating component") — поэтому
    # проверка пинов идёт ПОСЛЕ hal.component(), но ДО h.ready()/до
    # создания наших собственных пинов моста.
    check_channel_pins(args.channel, args.max_packet_size, h)

    setup_channel_link(h, args.channel, args.max_packet_size, args.name)
    h.ready()

    linked = []
    master_fd = None
    try:
        linked = link_channel_pins(args.channel, args.max_packet_size, args.name)
        transact = make_transact(h, args.channel)

        master_fd, slave_fd = pty.openpty()
        slave_path = os.ttyname(slave_fd)

        # НОВОЕ: переводим slave-сторону PTY в raw-режим ДО закрытия
        # нашего дескриптора. По умолчанию pty.openpty() создаёт пару с
        # обычными терминальными настройками — канонический режим
        # (построчная буферизация), эхо, трансляция управляющих
        # символов. Это рассчитано на интерактивный ввод человеком, а
        # не на бинарный протокол — и объясняет "фантомный" байт,
        # который воспроизводимо появлялся в начале каждого реального
        # ответа (эхо/обработка линейной дисциплины терминала, не
        # связанная ни с платой, ни с HAL — там всё было чисто).
        # tty.setraw() отключает ICANON/ECHO/ISIG и делает канал
        # 8-битным прозрачным. Настройки применяются к самому
        # устройству PTY, поэтому сохраняются и после того, как мы
        # закроем свой дескриптор slave_fd ниже — mb2hal/pyserial,
        # открывающие slave_path позже, унаследуют этот raw-режим.
        tty.setraw(slave_fd)

        os.close(slave_fd)  # мосту сама slave-сторона не нужна, её откроет mb2hal

        if args.symlink:
            try:
                if os.path.islink(args.symlink) or os.path.exists(args.symlink):
                    os.remove(args.symlink)
            except OSError:
                pass
            os.symlink(slave_path, args.symlink)
            print(f"[{args.name}] симлинк {args.symlink} -> {slave_path}")

        print(f"[{args.name}] PTY готов: {slave_path}")
        print(f"[{args.name}] канал pktuart: {args.channel}, "
              f"max_packet_size={args.max_packet_size}")
        print(f"[{args.name}] в mb2hal.ini укажи "
              f"DEVICE = {args.symlink or slave_path}")

        silence_s = args.silence_ms / 1000.0
        buf = bytearray()

        while True:
            r, _, _ = select.select([master_fd], [], [], silence_s if buf else 1.0)
            if master_fd in r:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    chunk = b''
                if chunk:
                    buf.extend(chunk)
                    continue  # ещё пришли байты — не считаем кадр завершённым

            if buf:
                # тишина после накопленных байт — считаем это одним
                # Modbus RTU кадром запроса, отправляем через pktuart
                request = bytes(buf)
                buf.clear()
                # ДИАГНОСТИКА (временно): печатаем каждый этап
                # транзакции, чтобы понять, откуда берётся лишний байт
                # в ответе, который видит клиент — раз на уровне HAL
                # (halcmd show pin) recv-length и recv-data подтверждены
                # чистыми, значит источник либо здесь в мосте, либо в
                # PTY-слое уже ПОСЛЕ os.write().
                if args.debug:
                    print(f"[{args.name}] DEBUG: запрос от клиента "
                          f"({len(request)} байт): {request.hex(' ')}")
                response = transact(request, args.max_packet_size)
                if args.debug:
                    print(f"[{args.name}] DEBUG: ответ от pktuart "
                          f"({len(response)} байт): {response.hex(' ')}")
                if response:
                    try:
                        if args.debug:
                            print(f"[{args.name}] DEBUG: пишу в PTY "
                                  f"({len(response)} байт): {response.hex(' ')}")
                        os.write(master_fd, response)
                    except OSError:
                        pass
            # если буфер пуст и просто истёк долгий select-таймаут — не
            # делаем ничего, ждём следующего запроса от mb2hal

    except KeyboardInterrupt:
        pass
    finally:
        if args.symlink:
            try:
                os.remove(args.symlink)
            except OSError:
                pass
        if master_fd is not None:
            os.close(master_fd)
        unlink_channel_pins(linked, args.name)
        h.exit()


if __name__ == '__main__':
    main()
