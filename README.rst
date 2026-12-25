.. image:: https://img.shields.io/pypi/v/python-snap7.svg
   :target: https://pypi.org/project/python-snap7/

.. image:: https://img.shields.io/pypi/pyversions/python-snap7.svg
   :target: https://pypi.org/project/python-snap7/

.. image:: https://img.shields.io/github/license/gijzelaerr/python-snap7.svg
   :target: https://github.com/gijzelaerr/python-snap7/blob/master/LICENSE

.. image:: https://github.com/gijzelaerr/python-snap7/actions/workflows/test.yml/badge.svg
   :target: https://github.com/gijzelaerr/python-snap7/actions/workflows/test.yml

.. image:: https://readthedocs.org/projects/python-snap7/badge/
   :target: https://python-snap7.readthedocs.io/en/latest/


python-snap7
============

python-snap7 is a pure-Python library for communicating with Siemens S7 PLCs
using the classic S7 protocol. It supports S7-300 and S7-400 controllers, as
well as S7-1200 and S7-1500 controllers with PUT/GET access enabled. It
supports Python 3.11+ on Windows, Linux, and macOS without native dependencies.

S7-1200 and S7-1500
===================

On S7-1200 and S7-1500 controllers, python-snap7 only works when PUT/GET access
is enabled in TIA Portal, and it cannot access optimized data blocks. PUT/GET
is unauthenticated and disabled by default, so leaving it disabled is the more
secure configuration.

If PUT/GET is disabled, or you need optimized data blocks or symbolic access,
use `s7commplus <https://github.com/gijzelaerr/s7commplus-python>`_ instead::

   pip install s7commplus

s7commplus is a separate, younger project that implements S7CommPlus, the
protocol these controllers speak natively. Check the
`firmware versions validated so far <https://s7commplus.readthedocs.io/en/latest/connections.html>`_
before relying on it, and see the
`PLC support matrix <https://python-snap7.readthedocs.io/en/latest/plc-support.html>`_
for what python-snap7 supports on each controller family.

Installation
============

Install from PyPI::

   pip install python-snap7

Quick start
===========

::

   from s7 import Client

   client = Client()
   client.connect("192.168.1.10", 0, 1)
   data = client.db_read(1, 0, 4)
   client.disconnect()

The ``s7`` package is the recommended import. The ``snap7`` package name is
also available for backwards compatibility.

Documentation
=============

Read the full documentation at
`python-snap7.readthedocs.io <https://python-snap7.readthedocs.io/en/latest/>`_.

The safe volunteer hardware-test procedure is in
`Real-PLC acceptance testing <doc/real-plc-testing.rst>`_.
The CPUs and firmware versions it has passed on are listed under
`Tested and Verified Hardware <doc/plc-support.rst>`_.

Related projects
================

This project is one of a family of open-source Siemens S7 libraries and tools:

Classic S7 (S7-300/400, and PUT/GET on S7-1200/1500):

- `s7-lean <https://github.com/gijzelaerr/s7-lean>`_: Lean 4 implementation with machine-checked codec properties; its conformance corpus checks the other implementations.
- `s7-c <https://github.com/gijzelaerr/s7-c>`_: C11 client, server and tools with a header-only C++17 wrapper.
- `s7-go <https://github.com/gijzelaerr/s7-go>`_: Go client, server and tools.
- `s7-rust <https://github.com/gijzelaerr/s7-rust>`_: Rust client, server and tools.
- `s7-java <https://github.com/gijzelaerr/s7-java>`_: Java client, server and tools.
- `s7-dotnet <https://github.com/gijzelaerr/s7-dotnet>`_: C# client, server and tools for .NET.
- `s7-node <https://github.com/gijzelaerr/s7-node>`_: TypeScript client, server and tools for Node.js.

S7CommPlus (S7-1200/1500):

- `s7commplus-python <https://github.com/gijzelaerr/s7commplus-python>`_: Python client and server emulator (``pip install s7commplus``); the behavioural reference for the other implementations.
- `s7commplus-lean <https://github.com/gijzelaerr/s7commplus-lean>`_: Lean 4 implementation with machine-checked codec properties; its conformance corpus checks the other implementations.
- `s7commplus-c <https://github.com/gijzelaerr/s7commplus-c>`_: C11 client with a header-only C++17 wrapper.
- `s7commplus-go <https://github.com/gijzelaerr/s7commplus-go>`_: Go client.
- `s7commplus-rust <https://github.com/gijzelaerr/s7commplus-rust>`_: Rust client.
- `s7commplus-java <https://github.com/gijzelaerr/s7commplus-java>`_: Java client.
- `s7commplus-dotnet <https://github.com/gijzelaerr/s7commplus-dotnet>`_: C# client for .NET.
- `s7commplus-node <https://github.com/gijzelaerr/s7commplus-node>`_: TypeScript client for Node.js.

Applications, research and test material:

- `ha-s7 <https://github.com/gijzelaerr/ha-s7>`_: Home Assistant integration built on python-snap7 and s7commplus-python.
- `s7-ground-truth <https://github.com/gijzelaerr/s7-ground-truth>`_: TIA Portal test project with expected values, for checking S7 client libraries against real PLCs.
- `s7commplus-research <https://github.com/gijzelaerr/s7commplus-research>`_: Research behind the V1 SessionKey implementation of s7commplus-python.
- `ProtoForge <https://github.com/suoten/ProtoForge>`_: Zero-hardware industrial protocol simulator with an S7 server (rack/slot routing, DB/M/I/Q addressing, TSAP) among 39 protocols - test S7 clients and SCADA against simulated PLCs without TIA Portal hardware.

License
=======

MIT; see `LICENSE <https://github.com/gijzelaerr/python-snap7/blob/master/LICENSE>`_.
