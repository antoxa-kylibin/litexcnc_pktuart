# =============================================================================
# ФАЙЛ 1: config/pktuart.py
# 
# ЧТО ДЕЛАЕТ ЭТОТ ФАЙЛ:
# Описывает структуру JSON конфигурации для модуля PktUART.
# Когда вы запускаете `litexcnc build_firmware my_config.json`,
# этот файл читает секцию "pktuart" из JSON и проверяет что всё правильно.
#
# АНАЛОГИЯ: Это как бланк анкеты — задаёт какие поля обязательны,
# какие необязательны и какие значения допустимы.
# =============================================================================

import os
try:
    from typing import ClassVar, List, Literal, Optional
except ImportError:
    from typing import ClassVar, List, Optional
    from typing_extensions import Literal

from pydantic import Field, validator
from litexcnc.config.modules import ModuleBaseModel, ModuleInstanceBaseModel


class PktUARTInstanceConfig(ModuleInstanceBaseModel):
    """
    Конфигурация одного канала PktUART (одна RS485 шина).
    Каждый канал — это отдельный UART в прошивке FPGA.
    """

    # Имя канала — используется в HAL пинах LinuxCNC.
    # Например name="servos" даст пины litexcnc.pktuart.servos.send-data и т.д.
    name: str = Field(
        None,
        description="Имя канала UART, используется в именах HAL пинов."
    )

    # Пин TX — по этому пину FPGA ОТПРАВЛЯЕТ данные на RS485 модуль (вход DI модуля MAX485)
    pin_tx: str = Field(
        description="Пин FPGA для передачи данных (TX). Подключается к DI на MAX485."
    )

    # Пин RX — по этому пину FPGA ПРИНИМАЕТ данные от RS485 модуля (выход RO модуля MAX485)
    pin_rx: str = Field(
        description="Пин FPGA для приёма данных (RX). Подключается к RO на MAX485."
    )

    # Пин DE (Driver Enable) — управляет направлением RS485.
    # HIGH = передача (FPGA отправляет), LOW = приём (FPGA слушает).
    # На модуле MAX485 пины DE и RE обычно соединены вместе.
    pin_de: str = Field(
        description="Пин FPGA для управления направлением RS485 (DE/RE на MAX485)."
    )

    # Скорость передачи данных в бодах.
    # Для сервоприводов T3D и большинства VFD — 9600.
    # Возможные значения: 1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200
    baudrate: int = Field(
        9600,
        description="Скорость RS485 шины в бодах. По умолчанию 9600."
    )

    # Максимальный размер пакета в байтах.
    # Для Modbus RTU максимальный пакет = 256 байт, но обычно достаточно 64.
    max_packet_size: int = Field(
        64,
        description="Максимальный размер пакета в байтах. Для Modbus RTU достаточно 64."
    )

    # Стандарт напряжения на пинах FPGA.
    # Плата 5A-75E работает на 3.3В, модули MAX485 для Arduino тоже 3.3В совместимы.
    io_standard: str = Field(
        "LVCMOS33",
        description="Стандарт напряжения на пинах FPGA. Для 5A-75E — LVCMOS33."
    )

    # HAL пины которые будут видны в LinuxCNC.
    # send-data    — данные для отправки (пишет HAL компонент modbus)
    # send-length  — количество байт для отправки
    # recv-data    — принятые данные
    # recv-length  — количество принятых байт
    # busy         — флаг: TRUE пока идёт передача/приём
    # error        — флаг ошибки (таймаут, битый пакет и т.д.)
    hal_pins: ClassVar[List[str]] = [
        "send-data",
        "send-length",
        "recv-data",
        "recv-length",
        "busy",
        "error"
    ]

    @validator("baudrate")
    def check_baudrate(cls, v):
        """Проверяем что baudrate имеет допустимое значение."""
        allowed = [1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200]
        if v not in allowed:
            raise ValueError(
                f"Baudrate {v} не поддерживается. "
                f"Допустимые значения: {allowed}"
            )
        return v

    @validator("max_packet_size")
    def check_packet_size(cls, v):
        """Размер пакета должен быть от 8 до 256 байт."""
        if not 8 <= v <= 256:
            raise ValueError("max_packet_size должен быть от 8 до 256 байт.")
        return v


class PktUARTModuleConfig(ModuleBaseModel):
    """
    Модуль PktUART для LitexCNC.
    Один модуль может содержать несколько независимых каналов UART.
    Каждый канал — отдельная RS485 шина со своими пинами и baudrate.
    """

    # Тип модуля — должен совпадать со строкой в JSON файле конфига.
    module_type: Literal['pktuart'] = 'pktuart'

    # Уникальный идентификатор модуля в прошивке FPGA.
    # Строка 'pku_' в шестнадцатеричном представлении ASCII.
    # FPGA использует его чтобы найти модуль в памяти.
    module_id: ClassVar[int] = 0x706b755f  # 'pku_' в hex

    # C-файлы драйвера которые будут скомпилированы при install_driver.
    driver_files: ClassVar[List[str]] = [
        os.path.dirname(__file__) + '/../../driver/modules/litexcnc_pktuart.c',
        os.path.dirname(__file__) + '/../../driver/modules/litexcnc_pktuart.h'
    ]

    # Список экземпляров (каналов UART).
    # Минимум 1, максимум ограничен ресурсами FPGA (обычно 4 достаточно).
    instances: List[PktUARTInstanceConfig] = Field(
        [],
        item_type=PktUARTInstanceConfig,
        unique_items=True
    )

    def create_from_config(self, soc, watchdog):
        """Создаёт модуль UART в прошивке FPGA."""
        from litexcnc_pktuart.firmware.pktuart import PktUARTModule
        PktUARTModule.create_from_config(soc, watchdog, self)

    def add_mmio_config_registers(self, mmio):
        """
        Регистры конфигурации в памяти FPGA (MMIO).
        Здесь хранятся baudrate и размер буфера — они записываются
        один раз при старте и не меняются во время работы.
        """
        from litexcnc_pktuart.firmware.pktuart import PktUARTModule
        PktUARTModule.add_mmio_config_registers(mmio, self)

    def add_mmio_write_registers(self, mmio):
        """
        Регистры ЗАПИСИ — LinuxCNC пишет сюда данные для отправки по RS485.
        """
        from litexcnc_pktuart.firmware.pktuart import PktUARTModule
        PktUARTModule.add_mmio_write_registers(mmio, self)

    def add_mmio_read_registers(self, mmio):
        """
        Регистры ЧТЕНИЯ — LinuxCNC читает отсюда принятые данные от RS485.
        """
        from litexcnc_pktuart.firmware.pktuart import PktUARTModule
        PktUARTModule.add_mmio_read_registers(mmio, self)

    @property
    def config_size(self):
        """
        Размер блока конфигурации в байтах.

        ВАЖНО: должен точно совпадать с тем, что реально читает
        litexcnc_pktuart_init() в C-драйвере — required_config_buffer()
        там жёстко возвращает 8 (2 слова по 4 байта: num_channels,
        max_packet_size). C-драйвер хранит max_packet_size ОДНИМ
        скаляром на весь модуль, а не по каналам — поэтому здесь
        считаем не "4 + instances*8", а фиксированные 8 байт.
        """
        return 8

    @validator("instances")
    def check_uniform_max_packet_size(cls, v):
        """
        Драйвер поддерживает единый max_packet_size на все каналы модуля
        (litexcnc_pktuart_t.max_packet_size — скаляр). Если у каналов
        разные значения, конфигурация некорректна и должна быть отклонена
        на этапе сборки прошивки, а не тихо давать 0/мусор на драйвере.
        """
        if v and len({inst.max_packet_size for inst in v}) > 1:
            raise ValueError(
                "Все каналы PktUART должны иметь одинаковый max_packet_size "
                "(ограничение текущего C-драйвера)."
            )
        return v

    def store_config(self, mmio):
        """
        Сохраняет конфигурацию модуля в регистры FPGA.

        Формат должен побайтово совпадать с тем, что читает
        litexcnc_pktuart_init():
            uint32_t num_channels    = be32toh(*(uint32_t*)*config); config += 4;
            uint32_t max_packet_size = be32toh(*(uint32_t*)*config); config += 4;

        Раньше здесь создавался ОДИН большой CSRStatus на config_size*8 бит
        с reset=len(self.instances) — то есть реальные данные (max_packet_size)
        никогда не записывались, драйвер читал нули. Теперь пишем два
        явных 32-битных регистра, по аналогии с name1..name4 выше в mmio.py.
        """
        from litex.soc.interconnect.csr import CSRStatus

        num_channels = len(self.instances)
        max_packet_size = self.instances[0].max_packet_size if self.instances else 0

        mmio.pktuart_config_num_channels = CSRStatus(
            size=32,
            reset=num_channels,
            description="PktUART: количество каналов."
        )
        mmio.pktuart_config_max_packet_size = CSRStatus(
            size=32,
            reset=max_packet_size,
            description="PktUART: максимальный размер пакета (байт), общий для всех каналов."
        )
