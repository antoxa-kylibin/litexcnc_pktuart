litexcnc_pktuart
================

Packet-UART module for LiteX-CNC.

Adds a packet-based UART to the LiteX-CNC SoC: the FPGA firmware
implements a serial port with hardware buffering, and the LinuxCNC
driver exposes it through HAL pins, so real-time code can talk to
serial devices (servo drives, VFDs, custom peripherals) without
touching the host serial ports.

Features
--------
- Multiple independent instances per SoC (e.g. ``servos``, ``vfd``)
- RS-485 direction control via a dedicated DE pin
- Runtime baud rate tuning from HAL: desired values are latched
  by the firmware only in IDLE state, applied values are echoed
  back for validation (pins ``baud_*``)
- Per-instance ``max_packet_size``, sharing the overall LiteX-CNC
  frame budget (255 bytes per read/write cycle)

Requirements
------------
- LinuxCNC 2.9+
- litexcnc >= 1.3.0
- Colorlight 5A-75E (example config provided)

Installation
------------
.. code:: bash

   pip install litexcnc
   pip install git+https://github.com/antoxa-kylibin/litexcnc_pktuart.git@v0.1.0
   sudo -E python3 -m litexcnc install_driver

Note: after any change to the driver sources (``.c``/``.h`` files)
re-run ``install_driver`` to rebuild the realtime modules.

Example configuration
---------------------
A full SoC configuration for the Colorlight 5A-75E, including two
pktuart instances, is provided in
``examples/colorlight_5a75e_pktuart.json``. Build the firmware with:

.. code:: bash

   litexcnc config examples/colorlight_5a75e_pktuart.json
   litexcnc build  examples/colorlight_5a75e_pktuart.json

Согласование max_packet_size (прошивка <-> драйвер <-> мост)
-----------------------------------------------------------

Значение ``max_packet_size`` задается в JSON-конфиге SoC для каждого
экземпляра pktuart и попадает в прошивку на этапе сборки. При загрузке
драйвера прошивка рапортует это значение в логе::

    PktUART: num_channels=5 max_packet_size=12

Правила согласования:

- Число каналов ограничено константой драйвера
  ``PKTUART_MAX_CHANNELS`` (8 в текущей версии). Если прошивка
  рапортует больше, драйвер отклонит модуль с
  ``PktUART: invalid num_channels=...`` и плата не зарегистрируется.
- Драйвер экспортирует пины ``send-data-00..15`` / ``recv-data-00..15``
  статически (``PKTUART_MAX_PACKET = 16``), независимо от значения в
  прошивке. Лишние пины безвредны, но записывать в них данные не имеет
  смысла: при передаче пакет обрезается до ``max_packet_size``
  прошивки, и байты сверх лимита теряются молча.

Флаг ``--max-packet-size`` моста serial_pktuart ДОЛЖЕН совпадать со
значением в JSON, из которого собрана прошивка:

- если у моста значение больше, чем в прошивке, прошивка обрежет
  пакет до своего лимита. Для Modbus RTU это фатально: обрезанный
  кадр не проходит проверку CRC, устройство молчит или отвечает
  ошибкой, а внешне все выглядит как случайные сбои связи - самый
  коварный вариант рассогласования;
- если у моста значение меньше, чем в прошивке, это безопасно, но
  напрасно: длинные кадры начнут обрезаться уже в мосту (что по
  крайней мере видно в ``--debug``), а пропускная способность
  канала используется не полностью.

Рекомендация: смотреть строку ``PktUART: num_channels=...`` в логе
загрузки драйвера и подставлять в ``--max-packet-size`` ровно то же
число. Например, для конфигурации 5 каналов x 12 байт:

.. code-block:: bash

    python3 components/serial_pktuart.py -c pktuart.00 --max-packet-size 12 \
        --symlink /tmp/serial_pktuart0

Обратите внимание: мост при переполнении сам молча обрезает
накопленный запрос до лимита (страховка от переполнения буфера),
поэтому слишком малое значение флага тоже ломает длинные
Modbus-кадры сбитым CRC - не полагайтесь на обрезку, а закладывайте
реальные длины кадров вашего устройства в ``max_packet_size``
при сборке прошивки.
Для Modbus RTU ориентир: запрос чтения/записи регистра - 8 байт,
ответ на чтение двух регистров - 9 байт; пакет 12 байт покрывает их
с запасом.

Примечание об установке драйвера: ``install_driver`` компилирует
копии исходников драйвера из установленных пакетов (в том числе из
venv). Если в системе несколько копий ``litexcnc_pktuart.c/.h``,
убедитесь, что все они синхронизированы с репозиторием, иначе
собранный модуль будет вести себя по устаревшим исходникам при
формально свежем бинарнике. Простейшая проверка того, что загружаемый
модуль собран из нужной версии исходников, - маркер сборки:

.. code-block:: bash

    strings /usr/lib/linuxcnc/modules/litexcnc_pktuart.so | grep CANARY

Калькулятор baudrate
--------------------

Инструмент ``tools/pktuart_baud_calc.py`` считает значения для HAL-пинов
``baud-tuning-word`` и ``baud-silence-ticks`` канала pktuart. Формулы
идентичны тем, что использует сама прошивка, поэтому посчитанные значения
попадают в нее без искажений:

    tuning_word    = int((baudrate / clk_freq) * 2**32)
    silence_ticks  = int(clk_freq * 3.5 * 11 / baudrate)

``silence_ticks`` — это пауза 3.5 символа, по которой прошивка определяет
конец кадра Modbus RTU (11 бит на символ: старт + 8 данных + паритет +
стоп). Минимальный поддерживаемый бод — 1200: под него еще хватает ширины
регистра silence_ticks, более низкие скорости не влезают.

Использование:

.. code-block:: bash

    python3 tools/pktuart_baud_calc.py 19200
    python3 tools/pktuart_baud_calc.py 1200 2400 4800 9600 19200 38400 57600 115200

Если прошивка собрана не со стандартной частотой 40 МГц, передайте
частоту явно:

.. code-block:: bash

    python3 tools/pktuart_baud_calc.py 9600 --clk-freq 40000000

Значения подставляются через halcmd:

.. code-block:: bash

    halcmd setp litexcnc.pktuart.0.baud-tuning-word 2061584
    halcmd setp litexcnc.pktuart.0.baud-silence-ticks 80208
    halcmd setp litexcnc.pktuart.0.baud-apply 1
    # дождитесь baud-applied == 1, затем опустите baud-apply

Значения для стандартных скоростей при clk_freq = 40 МГц:

    =========  ============  ============  ==========
    baudrate   tuning word   hex           silence
    =========  ============  ============  ==========
    1200       128849        0x0001F751    1283333
    2400       257698        0x0003EEA2     641666
    4800       515396        0x0007DD44     320833
    9600       1030792       0x000FBA88     160416
    19200      2061584       0x001F7510      80208
    38400      4123168       0x003EEA20      40104
    57600      6184752       0x005E5F30      26736
    115200     12369505      0x00BCBE61      13368
    =========  ============  ============  ==========

Важно: мост serial_pktuart (компонент ``components/serial_pktuart.py``)
не задает скорость линии — реальный baud канала меняется только через
пины baud-* канала pktuart. Для смены скорости на лету поднимите новые
значения пинов и затем baud-apply; подтверждение — выход baud-applied.

Мост serial_pktuart
-------------------

Компонент ``components/serial_pktuart.py`` — userspace-мост между
виртуальным последовательным портом (PTY) и каналом pktuart. Он позволяет
стандартным компонентам LinuxCNC вроде mb2hal работать с FPGA-каналом
как с обычным COM-портом: mb2hal открывает симлинк и ведет себя так,
как будто на другом конце настоящий RS485-адаптер, ничего не зная о том,
что транзакции на самом деле уходят через pktuart.

Мост накапливает байты от клиента, дожидается паузы «тишины» (по тому же
принципу 3.5 символа, что и прошивка pktuart), отправляет накопленный
кадр одним пакетом через пины ``send-data-*/send-length`` канала,
дожидается ответа и возвращает его клиенту в PTY.

Запуск:

.. code-block:: bash

    python3 components/serial_pktuart.py -c pktuart.00 --symlink /tmp/serial_pktuart0

Основные параметры:

    ====================  =============================================
    Параметр              Значение
    ====================  =============================================
    ``-c`` / ``--channel``  Префикс HAL-пинов канала, например ``pktuart.00``
    ``-n`` / ``--name``     Имя HAL-компонента моста
    ``--max-packet-size``   Ширина пакета канала (по умолчанию 16).
                            ДОЛЖНА совпадать с ``max_packet_size`` из
                            JSON-конфига, по которому собрана прошивка
                            (см. раздел «Согласование max_packet_size»)
    ``--symlink``           Стабильный путь к порту (по умолчанию
                            ``/tmp/serial_pktuart0``)
    ``--silence-ms``        Пауза тишины, завершающая кадр (8 мс)
    ``--debug``             Печатать каждую транзакцию
    ====================  =============================================

Далее в конфигурации mb2hal укажите:

.. code-block:: ini

    DEVICE = /tmp/serial_pktuart0

Скорость линии (baud) в mb2hal.ini можно указывать любую разумную — на
работу моста она не влияет. Реальный baud канала задается через пины
``baud-*`` канала pktuart (см. раздел про калькулятор выше).

Важно:

- Мост должен быть запущен и создать симлинк **до** того, как mb2hal
  попытается открыть порт. Обычно это делается отдельным ``loadusr``
  в .hal-файле перед загрузкой mb2hal, либо systemd-сервисом,
  стартующим раньше LinuxCNC.
- Мост привязан к HAL-интерфейсу канала pktuart (имена и семантика
  пинов send/recv) и поставляется в этом же репозитории, чтобы версии
  всегда совпадали.
- ``--max-packet-size`` должен совпадать со значением в JSON прошивки:
  рассогласование в большую сторону приводит к молчаливой обрезке
  кадров на стороне прошивки и битым CRC у Modbus RTU (см. раздел
  «Согласование max_packet_size»).
- Известное ограничение: на высоких скоростях канала (115200) опрос
  пина busy с шагом 0.5 мс может в редких случаях «не увидеть» короткий
  импульс busy — транзакция вернет пустой ответ по таймауту при
  фактически успешном обмене. На 9600 бод проблема не проявляется.
  Запланировано исправление (дополнительное условие завершения по
  изменению recv-length).
- Один мост обслуживает один канал: два моста на один канал приведут
  к конфликту HAL-пинов.


License
-------
GPL-3.0-or-later
