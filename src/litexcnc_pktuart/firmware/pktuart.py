# =============================================================================
# firmware/pktuart.py — версия 3, с правильным добавлением пинов
# =============================================================================

from migen import *
from litex.soc.interconnect.csr import *
from litex.build.generic_platform import Pins, IOStandard, Subsignal
from functools import reduce as _reduce


# Кодировка режима чётности — используется и в TX, и в RX части
# RS485PHY, а также в CSR-регистре uart-parity-mode.
PARITY_NONE  = 0
PARITY_EVEN  = 1
PARITY_ODD   = 2
PARITY_MARK  = 3   # бит чётности всегда 1 (константа, без реальной защиты)
PARITY_SPACE = 4   # бит чётности всегда 0 (константа, без реальной защиты)


class RS485PHY(Module):
    """
    Простой UART PHY для RS485.
    Реализован вручную — стартовый бит, 8 бит данных, опциональный бит
    чётности (None/Even/Odd/Mark/Space), стоповый бит.

    ЗАДЕЛ НА БУДУЩЕЕ: ширина tx_shift/rx_shift и вся логика длины кадра
    рассчитаны на 12 бит (старт + 8 данных + parity + до 2 стоп-бит),
    хотя сейчас реализован только 1 стоп-бит. Это осознанный запас —
    добавление настраиваемого количества стоп-бит впоследствии не
    потребует расширения регистров, только новый CSR-параметр stop_bits
    и правку вычисления длины кадра.
    """

    def __init__(self, tx_pad, rx_pad, clk_freq, baudrate):
        # ИЗМЕНЕНО (runtime baudrate): tuning_word раньше был Python-int,
        # вычисленным один раз на этапе элаборации и "впаянным" в Verilog
        # как литерал — смена baudrate требовала пересборки прошивки.
        # Теперь это Signal(32), значение в него защёлкивается снаружи
        # (см. PktUARTModule) через CSR, но ТОЛЬКО когда FSM в состоянии
        # IDLE — иначе смена фазового приращения посреди передачи/приёма
        # мгновенно ломает битовые границы уже идущего кадра.
        #
        # reset= выставляем в значение по умолчанию из JSON (instance.
        # baudrate), чтобы поведение "как раньше" сохранялось, если никто
        # runtime-настройку не трогает.
        default_tuning_word = int((baudrate / clk_freq) * 2**32)
        self.tuning_word = Signal(32, reset=default_tuning_word)

        # НОВОЕ: runtime parity — тот же принцип, что и tuning_word:
        # Signal, а не Python-константа, защёлкивается снаружи только
        # в IDLE. reset=PARITY_NONE сохраняет прежнее поведение (8N1)
        # для тех, кто runtime-настройку не трогает.
        self.parity_mode = Signal(3, reset=PARITY_NONE)

        # --- TX интерфейс ---
        self.tx_data  = Signal(8)
        self.tx_valid = Signal()
        self.tx_ready = Signal()

        # --- RX интерфейс ---
        self.rx_data  = Signal(8)
        self.rx_valid = Signal()
        self.rx_reset = Signal()  # принудительный сброс приёмника (например, при входе в RX_WAIT)
        self.rx_parity_error = Signal()  # НОВОЕ: пульс на 1 такт вместе с
                                          # rx_valid, если бит чётности
                                          # принятого байта не совпал с
                                          # ожидаемым (актуально только
                                          # когда parity_mode != NONE)

        # has_parity — вычисляется один раз из активного parity_mode,
        # используется и в TX, и в RX ниже, чтобы решить, нужен ли в
        # кадре 10 или 11 бит.
        has_parity = Signal()
        self.comb += has_parity.eq(self.parity_mode != PARITY_NONE)

        # =================================================================
        # TX логика
        # =================================================================
        # ВАЖНО: тик генерируется по ПЕРЕПОЛНЕНИЮ (carry) аккумулятора,
        # а не по уровню старшего бита. tx_phase[31] был true примерно
        # на половине битового периода (тысячи тактов подряд), из-за чего
        # весь 10-битный кадр прокручивался почти мгновенно — в сотни раз
        # быстрее заданного baudrate. Приёмник, слушающий на правильной
        # скорости, видел на линии короткий импульсный шум на фоне HIGH
        # и декодировал это как сплошные единицы, т.е. 0xFF.
        tx_phase      = Signal(32)
        tx_phase_next = Signal(33)
        tx_tick       = Signal()
        # ИЗМЕНЕНО (parity): было Signal(10) — ровно под старт+8+стоп.
        # Теперь 12 бит — задел под старт+8+parity+до 2 стоп-бит (стоп-биты
        # пока не реализованы, но регистр уже под них рассчитан, см.
        # докстринг класса). Незадействованные старшие биты просто не
        # участвуют в выдвижении, т.к. tx_count останавливается раньше.
        tx_shift = Signal(12)
        tx_count = Signal(4)
        tx_busy  = Signal()

        # НОВОЕ: бит чётности передатчика — комбинационно считается из
        # tx_data и активного parity_mode, защёлкивается в tx_shift в
        # момент старта передачи вместе с остальным кадром.
        tx_data_xor = Signal()
        self.comb += tx_data_xor.eq(_reduce(
            lambda a, b: a ^ b, [self.tx_data[i] for i in range(8)]))

        tx_parity_bit = Signal()
        self.comb += Case(self.parity_mode, {
            PARITY_EVEN:  tx_parity_bit.eq(tx_data_xor),
            PARITY_ODD:   tx_parity_bit.eq(~tx_data_xor),
            PARITY_MARK:  tx_parity_bit.eq(1),
            PARITY_SPACE: tx_parity_bit.eq(0),
            "default":    tx_parity_bit.eq(0),  # PARITY_NONE — бит не
                                                 # используется в кадре,
                                                 # значение не важно
        })

        # ИЗМЕНЕНО (parity): индекс последнего бита кадра теперь
        # переменный — 9 (10-битный кадр, как раньше) без чётности,
        # 10 (11-битный кадр) с чётностью. Именно на этом индексе
        # tx_busy сбрасывается в 0.
        tx_last_bit_index = Signal(4)
        self.comb += tx_last_bit_index.eq(Mux(has_parity, 10, 9))

        self.comb += [
            self.tx_ready.eq(~tx_busy),
            tx_phase_next.eq(tx_phase + self.tuning_word),
            tx_tick.eq(tx_phase_next[32]),  # carry-out = ровно один тик за период
        ]

        self.sync += [
            If(~tx_busy,
                tx_pad.eq(1),   # линия в покое = HIGH
                If(self.tx_valid,
                    # ИЗМЕНЕНО (parity): кадр собирается по-разному в
                    # зависимости от has_parity. Без чётности — ровно
                    # как раньше (Cat(0, data, 1), 10 бит). С чётностью
                    # добавляется tx_parity_bit перед стоп-битом (11 бит).
                    # Verilog-семантика Cat(...) короче ширины Signal(12)
                    # автоматически дополняется нулями сверху — эти
                    # старшие биты никогда не выдвигаются, т.к. tx_count
                    # останавливается на tx_last_bit_index раньше, чем
                    # до них дойдёт очередь.
                    If(has_parity,
                        tx_shift.eq(Cat(0, self.tx_data, tx_parity_bit, 1))
                    ).Else(
                        tx_shift.eq(Cat(0, self.tx_data, 1))
                    ),
                    tx_count.eq(0),
                    tx_phase.eq(0),
                    tx_busy.eq(1)
                )
            ).Else(
                tx_phase.eq(tx_phase_next[:32]),
                If(tx_tick,
                    tx_pad.eq(tx_shift[0]),
                    tx_shift.eq(Cat(tx_shift[1:], 1)),
                    tx_count.eq(tx_count + 1),
                    # ИЗМЕНЕНО (parity): было "== 9" константой, теперь —
                    # переменная граница в зависимости от has_parity.
                    If(tx_count == tx_last_bit_index,
                        tx_busy.eq(0)
                    )
                )
            )
        ]

        # =================================================================
        # RX логика
        # =================================================================
        rx_phase      = Signal(32)
        rx_phase_next = Signal(33)
        rx_tick       = Signal()
        rx_shift = Signal(8)
        rx_count = Signal(4)
        rx_busy  = Signal()
        rx_sync  = Signal(2, reset=0b11)  # покой линии = HIGH, не 0 — иначе фантомный старт-бит при включении

        # НОВОЕ: отдельный регистр для сэмпла бита чётности приёмника —
        # НЕ используется тот же rx_shift, чтобы не портить уже собранные
        # 8 бит данных лишним сдвигом (см. комментарий в блоке ниже).
        rx_parity_sample = Signal()

        # Ожидаемый бит чётности, пересчитанный из уже принятых 8 бит
        # данных (rx_shift на момент проверки уже содержит финальный
        # байт — см. почему ниже) — тот же принцип, что и на TX-стороне.
        rx_data_xor = Signal()
        self.comb += rx_data_xor.eq(_reduce(
            lambda a, b: a ^ b, [rx_shift[i] for i in range(8)]))

        rx_expected_parity = Signal()
        self.comb += Case(self.parity_mode, {
            PARITY_EVEN:  rx_expected_parity.eq(rx_data_xor),
            PARITY_ODD:   rx_expected_parity.eq(~rx_data_xor),
            PARITY_MARK:  rx_expected_parity.eq(1),
            PARITY_SPACE: rx_expected_parity.eq(0),
            "default":    rx_expected_parity.eq(0),  # PARITY_NONE — не используется
        })

        self.sync += rx_sync.eq(Cat(rx_pad, rx_sync[0]))

        self.comb += [
            rx_phase_next.eq(rx_phase + self.tuning_word),
            rx_tick.eq(rx_phase_next[32]),
        ]

        self.sync += [
            self.rx_valid.eq(0),
            self.rx_parity_error.eq(0),
            If(self.rx_reset,
                rx_busy.eq(0),
                rx_count.eq(0)
            ).Elif(~rx_busy,
                If(~rx_sync[1],
                    rx_busy.eq(1),
                    rx_phase.eq(0x80000000),  # ровно половина битового периода (не tuning_word>>1!)
                    rx_count.eq(0)
                )
            ).Else(
                rx_phase.eq(rx_phase_next[:32]),
                If(rx_tick,
                    rx_count.eq(rx_count + 1),
                    # Захват 8 бит данных — ПОЛНОСТЬЮ КАК РАНЬШЕ, без
                    # изменений. Этот этап не зависит от parity вообще.
                    If(rx_count < 9,
                        rx_shift.eq(Cat(rx_shift[1:], rx_sync[1]))
                    # ИЗМЕНЕНО (parity): count==9 раньше был всегда
                    # стоп-битом и точкой завершения кадра. Теперь, если
                    # has_parity, это САМ БИТ ЧЁТНОСТИ — сохраняем его
                    # отдельно (rx_parity_sample), НЕ трогая rx_shift
                    # (там уже лежат ровно 8 финальных бит данных — их
                    # состав на этом шаге больше не меняется), и ждём ещё
                    # один такт для настоящего стоп-бита. Без чётности —
                    # поведение бит-в-бит как в исходной версии.
                    ).Elif(rx_count == 9,
                        If(has_parity,
                            rx_parity_sample.eq(rx_sync[1])
                        ).Else(
                            If(rx_sync[1],
                                self.rx_data.eq(rx_shift),
                                self.rx_valid.eq(1)
                            ),
                            rx_busy.eq(0)
                        )
                    # НОВОЕ: этот шаг наступает только когда has_parity
                    # было true на предыдущем такте (иначе rx_busy уже
                    # сброшен в 0 в ветке count==9 выше, rx_tick для
                    # этого приёмника больше не генерируется, т.к. фаза
                    # не продвигается при ~rx_busy). Здесь — настоящий
                    # стоп-бит; параллельно сверяем сохранённый
                    # rx_parity_sample с пересчитанным ожиданием.
                    ).Elif(rx_count == 10,
                        If(rx_sync[1],
                            self.rx_data.eq(rx_shift),
                            self.rx_valid.eq(1),
                            self.rx_parity_error.eq(
                                rx_parity_sample != rx_expected_parity)
                        ),
                        rx_busy.eq(0)
                    )
                )
            )
        ]


class PktUARTModule(Module, AutoCSR):
    """
    Модуль PktUART для LitexCNC.
    Два независимых канала RS485/Modbus RTU.
    """

    @classmethod
    def create_from_config(cls, soc, watchdog, config):
        for i, instance in enumerate(config.instances):

            clk_freq = soc.sys_clk_freq

            # Добавляем пины на платформу через add_extension —
            # точно так же как это делает GPIO модуль.
            # Каждый канал получает три пина: TX (выход), RX (вход), DE (выход).
            soc.platform.add_extension([
                (f"pktuart{i}_tx", 0,
                    Pins(instance.pin_tx),
                    IOStandard(instance.io_standard)),
                (f"pktuart{i}_rx", 0,
                    Pins(instance.pin_rx),
                    IOStandard(instance.io_standard)),
                (f"pktuart{i}_de", 0,
                    Pins(instance.pin_de),
                    IOStandard(instance.io_standard)),
            ])

            # Запрашиваем пины по именам которые только что добавили
            tx_pad = soc.platform.request(f"pktuart{i}_tx")
            rx_pad = soc.platform.request(f"pktuart{i}_rx")
            de_pad = soc.platform.request(f"pktuart{i}_de")

            # Создаём UART PHY
            phy = RS485PHY(tx_pad, rx_pad, clk_freq, instance.baudrate)
            soc.submodules += phy

            # DE пин подключаем к сигналу из FSM
            de_sig = Signal(name=f"pktuart{i}_de_sig")
            soc.comb += de_pad.eq(de_sig)

            # Буферы TX и RX — обычные списки Signal, БЕЗ Array. Динамическая
            # индексация Array в Migen (tx_buffer[tx_ptr]) диагностирована
            # как неработающая в этом окружении — заменена на явный Case/If.
            tx_buffer = [
                Signal(8, name=f"pktuart{i}_tx_byte_{j}")
                for j in range(instance.max_packet_size)
            ]
            # Защёлкнутая копия tx_buffer — захватывается ОДИН РАЗ при
            # старте передачи (см. IDLE->TX_START). tx_buffer сам по себе
            # "живой" (comb, следует за CSR постоянно), а драйвер обнуляет
            # содержимое CSR на следующем же цикле после сброса send-length
            # (~1мс) — при передаче на 9600 бод один байт идёт ~1.14мс,
            # то есть tx_buffer реально обнулялся ПРЯМО ВО ВРЕМЯ передачи,
            # портя байты с индексом 2+ (см. диагностику выше). FSM теперь
            # читает не tx_buffer, а tx_buffer_latched.
            tx_buffer_latched = [
                Signal(8, name=f"pktuart{i}_tx_byte_latched_{j}")
                for j in range(instance.max_packet_size)
            ]
            rx_buffer = [
                Signal(8, name=f"pktuart{i}_rx_byte_{j}")
                for j in range(instance.max_packet_size)
            ]
            # ОТЛАДОЧНЫЙ снимок: сюда FSM реально пишет байт, который был
            # подан в PHY во время настоящей передачи (не статика, а то,
            # что происходит динамически в момент TX_SEND).
            tx_debug_capture = [
                Signal(8, name=f"pktuart{i}_tx_debug_{j}")
                for j in range(instance.max_packet_size)
            ]

            # Управляющие сигналы
            tx_length = Signal(8,  name=f"pktuart{i}_tx_length")
            tx_len_latched = Signal(8, name=f"pktuart{i}_tx_len_latched")
            tx_ptr    = Signal(8,  name=f"pktuart{i}_tx_ptr")
            rx_length = Signal(8,  name=f"pktuart{i}_rx_length")
            rx_ptr    = Signal(8,  name=f"pktuart{i}_rx_ptr")
            busy      = Signal(name=f"pktuart{i}_busy")
            error     = Signal(name=f"pktuart{i}_error")
            # НОВОЕ (parity): отдельный от общего error бит — общий error
            # по-прежнему means "таймаут ожидания ответа" (не трогаем
            # существующую семантику/уже подключённые net'ы вроде
            # t3d0-uart-error). parity_error — более специфичная
            # диагностика, дублирует состояние rx_parity_error PHY уровня,
            # защёлкнутое синхронно с приёмом байта.
            parity_error = Signal(name=f"pktuart{i}_parity_error")

            # ИЗМЕНЕНО (runtime baudrate): silence_ticks раньше был Python-
            # int, вычисленным из instance.baudrate один раз при сборке.
            # Если baudrate теперь можно менять в рантайме, а порог паузы
            # (3.5 символа Modbus RTU) остаётся зашит под старую скорость,
            # граница конца кадра будет определяться неверно — например,
            # при переключении с 9600 на 19200 реальная пауза в 3.5 символа
            # физически вдвое короче, а порог останется прежним, и часть
            # ответов будет либо резаться раньше времени, либо ждать вдвое
            # дольше нужного.
            #
            # Решение: silence_ticks_max задаёт РАЗМЕР регистра под худший
            # случай (самый низкий поддерживаемый baudrate, т.е. самый
            # длинный по тактам порог) — это по-прежнему compile-time,
            # т.к. Migen должен знать ширину Signal при элаборации.
            # Конкретное же ПОРОГОВОЕ значение (silence_ticks) — Signal,
            # управляемый через CSR синхронно с tuning_word, защёлкивается
            # в IDLE вместе с ним.
            MIN_SUPPORTED_BAUDRATE = 1200
            silence_ticks_max = int(clk_freq * 3.5 * 11 / MIN_SUPPORTED_BAUDRATE)
            default_silence_ticks = int(clk_freq * 3.5 * 11 / instance.baudrate)
            silence_ticks = Signal(
                max=silence_ticks_max + 1,
                reset=default_silence_ticks,
                name=f"pktuart{i}_silence_ticks"
            )
            silence_cnt   = Signal(max=silence_ticks_max + 1, name=f"pktuart{i}_silence_cnt")
            silence_done  = Signal(name=f"pktuart{i}_silence_done")
            soc.comb += silence_done.eq(silence_cnt >= silence_ticks)

            # Таймаут ожидания ответа (100ms) НЕ зависит от baudrate —
            # это фиксированный предел по времени, не по символам линии,
            # поэтому остаётся compile-time константой без изменений.
            timeout_ticks = int(clk_freq * 0.1)
            timeout_cnt   = Signal(max=timeout_ticks + 1, name=f"pktuart{i}_timeout_cnt")

            # НОВОЕ: turn-around guard — защита от "фантомного" байта в
            # начале ответа. Причина: реальный RS485-трансивер (обвязка
            # КР559ИП11/ИП12) физически не переключается с TX на RX
            # мгновенно — есть переходный процесс на линии, пока DE
            # снимается и линия успокаивается на реальном idle-уровне
            # HIGH. Раньше phy.rx_reset снимался в ТОТ ЖЕ такт, что FSM
            # входит в RX_WAIT — RX-приёмник сразу начинал искать
            # старт-бит и мог поймать этот переходный процесс как ложный
            # старт, получая на выходе один лишний байт ПЕРЕД реальным
            # ответом (воспроизводимо подтверждено на реальном железе:
            # один и тот же байт 0x20 в начале ответа, независимо от
            # содержимого реального пакета и совпадения/несовпадения
            # parity — то есть это НЕ рассинхрон framing, а именно
            # аппаратный артефакт момента переключения).
            #
            # Решение: держим phy.rx_reset поднятым ещё turnaround_ticks
            # тактов ПОСЛЕ входа в RX_WAIT, прежде чем реально разрешить
            # приёмнику слушать линию. Время выбрано с запасом (2 мкс) и
            # НЕ зависит от baudrate — переходный процесс на линии
            # определяется физикой трансивера, а не скоростью протокола,
            # поэтому это compile-time константа, а не runtime CSR (в
            # отличие от baud/parity, где сама структура кадра требует
            # runtime-настройки).
            turnaround_ticks = int(clk_freq * 2e-6)  # 2 мкс
            turnaround_cnt = Signal(max=turnaround_ticks + 1, name=f"pktuart{i}_turnaround_cnt")
            in_turnaround  = Signal(name=f"pktuart{i}_in_turnaround")
            soc.comb += in_turnaround.eq(turnaround_cnt < turnaround_ticks)

            # =========================================================
            # НОВОЕ: runtime-настройка baudrate.
            #
            # pending_* — "живые" сигналы, напрямую связанные с CSR (см.
            # блок связывания MMIO ниже) — драйвер пишет туда желаемое
            # значение baudrate (через tuning_word) в любой момент.
            # baud_apply — bit-триггер: пока не поднят, pending-значения
            # никак не влияют на реальную работу PHY. Как только baud_apply
            # поднят И FSM в IDLE И нет незавершённого запуска передачи
            # (tx_length == 0 в этом же такте) — pending-значения
            # ЗАЩЁЛКИВАЮТСЯ в активные phy.tuning_word / silence_ticks.
            # Это тот же паттерн защиты от гонки, что уже применён для
            # tx_buffer_latched — конфиг нельзя менять посреди активной
            # RS485-транзакции, иначе фаза TX/RX-таймера собьётся
            # прямо в середине кадра.
            pending_tuning_word  = Signal(32, name=f"pktuart{i}_pending_tuning_word")
            pending_silence_ticks = Signal(32, name=f"pktuart{i}_pending_silence_ticks")
            baud_apply = Signal(name=f"pktuart{i}_baud_apply")

            # =========================================================
            # НОВОЕ: runtime-настройка parity — тот же паттерн, что и
            # baud выше, но с отдельным независимым триггером apply, чтобы
            # можно было менять baud и parity по отдельности, не пересылая
            # заново то, что не менялось.
            pending_parity_mode = Signal(3, name=f"pktuart{i}_pending_parity_mode")
            parity_apply = Signal(name=f"pktuart{i}_parity_apply")

            # Конечный автомат
            fsm = FSM(reset_state="IDLE")
            soc.submodules += fsm

            # Держим приёмник PHY принудительно сброшенным, пока сами
            # передаём (включая возможное эхо от RS485-трансивера на
            # выходе RO при DE=1) — иначе к моменту входа в RX_WAIT
            # приёмник может оказаться "застрявшим" в середине обработки
            # собственного эха, и первым, что он поймает, будет не
            # реальный ответ, а хвост своей же передачи.
            #
            # ИЗМЕНЕНО: добавлена ветка (RX_WAIT & in_turnaround) — см.
            # комментарий про turnaround_ticks выше. Приёмник остаётся
            # сброшенным ещё некоторое время ПОСЛЕ входа в RX_WAIT, а не
            # отпускается в тот же такт, что и переключение DE.
            soc.comb += phy.rx_reset.eq(
                fsm.ongoing("TX_START") | fsm.ongoing("TX_SEND") | fsm.ongoing("TX_DONE")
                | (fsm.ongoing("RX_WAIT") & in_turnaround)
            )

            fsm.act("IDLE",
                NextValue(de_sig, 0),
                NextValue(busy, 0),
                NextValue(tx_ptr, 0),
                NextValue(rx_ptr, 0),
                # rx_length НЕ сбрасываем здесь каждый цикл — драйвер читает
                # плату раз в ~1мс (серво-цикл), а IDLE обновляется каждый
                # такт (~25нс при 40МГц). Если сбрасывать rx_length сразу,
                # окно валидности данных для драйвера практически нулевое —
                # драйвер почти никогда не успеет прочитать реальное значение.
                # Сбрасываем только в момент старта НОВОЙ передачи (ниже).
                If(tx_length > 0,
                    NextValue(busy, 1),
                    NextValue(error, 0),
                    NextValue(parity_error, 0),
                    NextValue(timeout_cnt, 0),
                    NextValue(tx_len_latched, tx_length),
                    [NextValue(tx_buffer_latched[j], tx_buffer[j]) for j in range(instance.max_packet_size)],
                    NextState("TX_START")
                # ИСПРАВЛЕНО: baud_apply и parity_apply были в одной
                # Elif-цепочке — при одновременно поднятых обоих
                # триггерах (например, если драйвер/скрипт не опускает
                # baud-apply после применения, что мы сами же допускали
                # как "безопасное" поведение) parity_apply никогда не
                # получал бы очередь, т.к. Elif проверяется по приоритету
                # и останавливается на первом истинном условии. Теперь
                # оба — независимые If ВНУТРИ общего Else (не считая
                # старта TX) — могут применяться в один и тот же такт,
                # не мешая друг другу, т.к. трогают разные сигналы
                # (phy.tuning_word/silence_ticks против phy.parity_mode).
                ).Else(
                    If(baud_apply,
                        NextValue(phy.tuning_word, pending_tuning_word),
                        NextValue(silence_ticks, pending_silence_ticks),
                    ),
                    If(parity_apply,
                        NextValue(phy.parity_mode, pending_parity_mode),
                    ),
                )
            )

            fsm.act("TX_START",
                NextValue(de_sig, 1),   # RS485 → режим передачи
                NextState("TX_SEND")
            )

            fsm.act("TX_SEND",
                Case(tx_ptr, {j: [phy.tx_data.eq(tx_buffer_latched[j])] for j in range(instance.max_packet_size)}),
                phy.tx_valid.eq(tx_ptr < tx_len_latched),
                If(phy.tx_ready & (tx_ptr < tx_len_latched),
                    # ОТЛАДКА: реально фиксируем, что подавали в phy.tx_data
                    # именно в момент, когда PHY его принял (phy.tx_ready).
                    [If(tx_ptr == j, NextValue(tx_debug_capture[j], tx_buffer_latched[j]))
                     for j in range(instance.max_packet_size)],
                    NextValue(tx_ptr, tx_ptr + 1)
                ).Elif(phy.tx_ready & (tx_ptr >= tx_len_latched),
                    NextState("TX_DONE")
                )
            )

            fsm.act("TX_DONE",
                If(phy.tx_ready,
                    NextValue(de_sig, 0),   # RS485 → режим приёма
                    NextValue(silence_cnt, 0),
                    NextValue(timeout_cnt, 0),
                    NextValue(turnaround_cnt, 0),  # НОВОЕ: старт отсчёта guard-паузы
                    NextState("RX_WAIT")
                )
            )

            fsm.act("RX_WAIT",
                NextValue(timeout_cnt, timeout_cnt + 1),
                # НОВОЕ: продолжаем считать turnaround, пока не достигли
                # порога — дальше просто перестаём инкрементировать
                # (насыщение), phy.rx_reset уже снят через in_turnaround.
                If(in_turnaround,
                    NextValue(turnaround_cnt, turnaround_cnt + 1)
                ),
                If(phy.rx_valid,
                    NextValue(silence_cnt, 0),
                    # ВАЖНО: первый принятый байт нужно сохранить ЗДЕСЬ же —
                    # раньше он просто терялся при переходе в RX_RECV (тот
                    # успевал среагировать только на ВТОРОЙ и последующие
                    # байты, т.к. rx_valid — это импульс длиной 1 такт,
                    # который к моменту входа в RX_RECV уже погас).
                    NextValue(rx_buffer[0], phy.rx_data),
                    NextValue(rx_ptr, 1),
                    # НОВОЕ (parity): фиксируем ошибку чётности первого
                    # байта тем же способом — иначе, как и с самим байтом
                    # данных выше, потеряли бы её при переходе в RX_RECV.
                    If(phy.rx_parity_error, NextValue(parity_error, 1)),
                    NextState("RX_RECV")
                ).Elif(timeout_cnt >= timeout_ticks,
                    NextValue(error, 1),
                    NextValue(tx_len_latched, 0),
                    NextValue(rx_length, 0),  # таймаут — данных точно нет, теперь можно честно обнулить
                    NextState("IDLE")
                )
            )

            fsm.act("RX_RECV",
                NextValue(silence_cnt, silence_cnt + 1),
                If(phy.rx_valid,
                    NextValue(silence_cnt, 0),
                    If(rx_ptr < instance.max_packet_size,
                        [If(rx_ptr == j, NextValue(rx_buffer[j], phy.rx_data))
                         for j in range(instance.max_packet_size)],
                        NextValue(rx_ptr, rx_ptr + 1)
                    ),
                    # НОВОЕ (parity): накопительно — если хотя бы один
                    # байт в пакете пришёл с ошибкой чётности, весь пакет
                    # помечается как содержащий ошибку (parity_error не
                    # сбрасывается здесь в 0 при отсутствии ошибки —
                    # только устанавливается в 1, если она есть).
                    If(phy.rx_parity_error, NextValue(parity_error, 1)),
                ).Elif(silence_done,
                    NextValue(rx_length, rx_ptr),
                    NextState("RX_DONE")
                )
            )

            fsm.act("RX_DONE",
                NextValue(busy, 0),
                NextValue(tx_len_latched, 0),
                NextState("IDLE")
            )

            # Сохраняем сигналы для MMIO
            setattr(soc, f"pktuart{i}_tx_buffer", tx_buffer)
            setattr(soc, f"pktuart{i}_rx_buffer", rx_buffer)
            setattr(soc, f"pktuart{i}_tx_length", tx_length)
            setattr(soc, f"pktuart{i}_rx_length", rx_length)
            setattr(soc, f"pktuart{i}_busy",      busy)
            setattr(soc, f"pktuart{i}_error",     error)
            setattr(soc, f"pktuart{i}_parity_error", parity_error)

            # =============================================================
            # ГЛАВНОЕ: связываем реальные CSR-регистры (то, что пишет/читает
            # LinuxCNC через Etherbone) с внутренними сигналами FSM выше.
            # Без этого блока FSM работает со своими локальными Signal(...),
            # которые совпадают по имени с CSR-регистрами только в текстовом
            # виде (для Verilog), но НЕ являются одним и тем же проводом —
            # данные из send-data/send-length никогда не доходили до FSM,
            # а busy/error/recv-data никогда не доходили обратно до HAL.
            # Именно поэтому передача всегда выглядела одинаково (idle),
            # независимо от содержимого пакета.
            # =============================================================
            mmio = soc.MMIO_inst
            mmio_tx_length = getattr(mmio, f"pktuart{i}_tx_length")
            mmio_status    = getattr(mmio, f"pktuart{i}_status")
            mmio_rx_length = getattr(mmio, f"pktuart{i}_rx_length")

            num_words = (instance.max_packet_size + 3) // 4
            mmio_tx_data_words = [getattr(mmio, f"pktuart{i}_tx_data{w}") for w in range(num_words)]
            mmio_rx_data_words = [getattr(mmio, f"pktuart{i}_rx_data{w}") for w in range(num_words)]

            # НОВОЕ: runtime baudrate — связываем pending-сигналы (куда
            # драйвер пишет желаемые значения) и эхо активных значений
            # (откуда драйвер читает то, что реально применено прямо
            # сейчас в PHY — используется для echo-валидации применения
            # конфига, тот же принцип, что уже применяется для
            # cfg-write echo в t3d_multidrop).
            mmio_baud_tuning_word   = getattr(mmio, f"pktuart{i}_baud_tuning_word")
            mmio_baud_silence_ticks = getattr(mmio, f"pktuart{i}_baud_silence_ticks")
            mmio_baud_apply         = getattr(mmio, f"pktuart{i}_baud_apply")
            mmio_baud_tuning_word_active   = getattr(mmio, f"pktuart{i}_baud_tuning_word_active")
            mmio_baud_silence_ticks_active = getattr(mmio, f"pktuart{i}_baud_silence_ticks_active")

            # НОВОЕ (parity): аналогично baud — pending/apply/active.
            mmio_parity_mode        = getattr(mmio, f"pktuart{i}_parity_mode")
            mmio_parity_apply       = getattr(mmio, f"pktuart{i}_parity_apply")
            mmio_parity_mode_active = getattr(mmio, f"pktuart{i}_parity_mode_active")

            soc.comb += [
                tx_length.eq(mmio_tx_length.storage),
                # ИЗМЕНЕНО (parity, Вариант Б): добавлен третий бит в уже
                # существующий 32-битный status-регистр — было занято
                # только 2 из 32 бит, менять regmap/добавлять новый CSR
                # не потребовалось. Бит 0=busy, бит 1=error (таймаут,
                # поведение НЕ изменилось), бит 2=parity_error (новое,
                # отдельная более специфичная диагностика).
                mmio_status.status.eq(Cat(busy, error, parity_error)),
                mmio_rx_length.status.eq(rx_length),
                pending_tuning_word.eq(mmio_baud_tuning_word.storage),
                pending_silence_ticks.eq(mmio_baud_silence_ticks.storage),
                baud_apply.eq(mmio_baud_apply.storage),
                # Эхо — ВСЕГДА отражает реально активное значение в PHY,
                # независимо от того, было применение только что или
                # давно. Драйвер сравнивает это с тем, что он писал в
                # pending, чтобы подтвердить успешное применение.
                mmio_baud_tuning_word_active.status.eq(phy.tuning_word),
                mmio_baud_silence_ticks_active.status.eq(silence_ticks),
                pending_parity_mode.eq(mmio_parity_mode.storage),
                parity_apply.eq(mmio_parity_apply.storage),
                mmio_parity_mode_active.status.eq(phy.parity_mode),
            ]
            # Побайтовое присваивание через отдельные 32-битные регистры
            # (не многословные) — каждое слово адресуется явно по индексу w.
            for j in range(instance.max_packet_size):
                w = j // 4
                b = j % 4
                soc.comb += tx_buffer[j].eq(mmio_tx_data_words[w].storage[b*8:b*8+8])
            for j in range(instance.max_packet_size):
                w = j // 4
                b = j % 4
                soc.comb += mmio_rx_data_words[w].status[b*8:b*8+8].eq(rx_buffer[j])

    @classmethod
    def add_mmio_config_registers(cls, mmio, config):
        from litex.soc.interconnect.csr import CSRStatus
        mmio.pktuart_num_channels = CSRStatus(
            8,
            reset=len(config.instances),
            description="Количество каналов PktUART."
        )
        # МАРКЕР ДЛЯ ПРОВЕРКИ ВЕРСИИ — ищи "0xCA5E7A11" в csr.csv после сборки
        mmio.pktuart_canary_v7 = CSRStatus(
            32,
            reset=0xCA5E7A11,
            description="Канарейка для проверки, что использована актуальная версия firmware."
        )

    @classmethod
    def add_mmio_write_registers(cls, mmio, config):
        from litex.soc.interconnect.csr import CSRStorage
        for i, instance in enumerate(config.instances):
            # ВАЖНО: tx_data объявлен ПЕРЕД tx_length специально — tx_length
            # это "триггер" (FSM реагирует на него мгновенно), а tx_data —
            # реальные данные. Если тригер физически идёт раньше данных
            # в общем write-буфере/адресном пространстве, FSM может
            # защёлкнуть tx_buffer ДО того, как свежие данные реально
            # долетели по Ethernet (гонка) — отсюда искажённые/пустые
            # байты при реальной передаче. Теперь данные гарантированно
            # приходят первыми, а триггер — последним.
            num_words = (instance.max_packet_size + 3) // 4
            for w in range(num_words):
                reg = CSRStorage(32, name=f"pktuart{i}_tx_data{w}",
                    description=f"TX данные канала {i}, слово {w}")
                setattr(mmio, f"pktuart{i}_tx_data{w}", reg)
            tx_length = CSRStorage(32, name=f"pktuart{i}_tx_length",
                description=f"Длина TX пакета канала {i}")
            setattr(mmio, f"pktuart{i}_tx_length", tx_length)

            # НОВОЕ: runtime baudrate — записываемые (write) регистры.
            # baud_tuning_word и baud_silence_ticks — "ожидающие"
            # значения, ничего не меняют сами по себе. baud_apply —
            # bit-триггер: FSM защёлкивает pending-значения в активные
            # ТОЛЬКО когда этот бит поднят И канал в IDLE. Порядок здесь
            # (данные раньше триггера) — тот же принцип, что и для
            # tx_data/tx_length выше: триггер должен физически прийти
            # последним, чтобы FSM не защёлкнула ещё не долетевшие
            # по Etherbone данные.
            baud_tuning_word = CSRStorage(32, name=f"pktuart{i}_baud_tuning_word",
                description=f"Канал {i}: желаемое значение tuning_word "
                            f"(фазовое приращение PHY, определяет baudrate). "
                            f"Применяется только после baud_apply.")
            setattr(mmio, f"pktuart{i}_baud_tuning_word", baud_tuning_word)

            baud_silence_ticks = CSRStorage(32, name=f"pktuart{i}_baud_silence_ticks",
                description=f"Канал {i}: желаемый порог паузы (в тактах) "
                            f"для определения конца Modbus-кадра (3.5 "
                            f"символа), должен соответствовать новому "
                            f"baudrate. Применяется только после baud_apply.")
            setattr(mmio, f"pktuart{i}_baud_silence_ticks", baud_silence_ticks)

            baud_apply = CSRStorage(1, name=f"pktuart{i}_baud_apply",
                description=f"Канал {i}: триггер применения нового "
                            f"baudrate. Драйвер поднимает этот бит, пока "
                            f"не увидит подтверждение в baud_*_active, "
                            f"затем опускает — по аналогии с send-length.")
            setattr(mmio, f"pktuart{i}_baud_apply", baud_apply)

            # НОВОЕ (parity) — тот же паттерн: pending-значение + триггер.
            # Кодировка parity_mode: 0=None, 1=Even, 2=Odd, 3=Mark, 4=Space
            # (см. константы PARITY_* в начале файла).
            parity_mode = CSRStorage(32, name=f"pktuart{i}_parity_mode",
                description=f"Канал {i}: желаемый режим чётности "
                            f"(0=None, 1=Even, 2=Odd, 3=Mark, 4=Space). "
                            f"Применяется только после parity_apply.")
            setattr(mmio, f"pktuart{i}_parity_mode", parity_mode)

            parity_apply = CSRStorage(1, name=f"pktuart{i}_parity_apply",
                description=f"Канал {i}: триггер применения нового "
                            f"режима чётности. Независим от baud_apply — "
                            f"можно менять baud и parity по отдельности.")
            setattr(mmio, f"pktuart{i}_parity_apply", parity_apply)

    @classmethod
    def add_mmio_read_registers(cls, mmio, config):
        from litex.soc.interconnect.csr import CSRStatus
        for i, instance in enumerate(config.instances):
            status = CSRStatus(32, name=f"pktuart{i}_status",
                description=f"Статус канала {i}: [0]=busy [1]=error "
                            f"[2]=parity_error")
            setattr(mmio, f"pktuart{i}_status", status)
            rx_length = CSRStatus(32, name=f"pktuart{i}_rx_length",
                description=f"Длина RX пакета канала {i}")
            setattr(mmio, f"pktuart{i}_rx_length", rx_length)
            # ИЗМЕНЕНО: отдельные 32-битные регистры вместо одного
            # многословного CSRStatus (см. комментарий в add_mmio_write_registers)
            num_words = (instance.max_packet_size + 3) // 4
            for w in range(num_words):
                reg = CSRStatus(32, name=f"pktuart{i}_rx_data{w}",
                    description=f"RX данные канала {i}, слово {w}")
                setattr(mmio, f"pktuart{i}_rx_data{w}", reg)

            # НОВОЕ: runtime baudrate — эхо активных значений (read-only).
            # Всегда отражают то, что ПРЯМО СЕЙЧАС используется в PHY —
            # не то, что драйвер недавно записал в pending. Если после
            # baud_apply эти значения совпали с тем, что драйвер писал
            # в baud_tuning_word/baud_silence_ticks — конфиг применён
            # успешно, можно опускать baud_apply.
            baud_tuning_word_active = CSRStatus(32, name=f"pktuart{i}_baud_tuning_word_active",
                description=f"Канал {i}: активное значение tuning_word "
                            f"в PHY прямо сейчас (эхо для валидации).")
            setattr(mmio, f"pktuart{i}_baud_tuning_word_active", baud_tuning_word_active)

            baud_silence_ticks_active = CSRStatus(32, name=f"pktuart{i}_baud_silence_ticks_active",
                description=f"Канал {i}: активный порог паузы конца кадра "
                            f"прямо сейчас (эхо для валидации).")
            setattr(mmio, f"pktuart{i}_baud_silence_ticks_active", baud_silence_ticks_active)

            # НОВОЕ (parity) — эхо активного режима чётности.
            parity_mode_active = CSRStatus(32, name=f"pktuart{i}_parity_mode_active",
                description=f"Канал {i}: активный режим чётности прямо "
                            f"сейчас (эхо для валидации).")
            setattr(mmio, f"pktuart{i}_parity_mode_active", parity_mode_active)
