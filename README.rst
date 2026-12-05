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

License
-------
GPL-3.0-or-later
