CHANGES
========

Unreleased
----------

### Bug fixes

* All getters in `snap7.util` read signed buffers, such as a `c_byte` array, and ctypes arrays and pointers, such as the
  `pData` of an `S7DataItem`. Most raised an error; `get_lreal()` read the address in a pointer instead of the data and
  returned a wrong value (#1081).

3.9.1
-----

### Upgrading

* `write_tag()` and `encode_tag()` raise `ValueError` when an array tag does not get exactly as many values as it has
  elements, also for a string that is shorter than a `CHAR[n]` tag. Such a string used to be filled up with 0 (#1076).
* `set_time()` raises `ValueError` for text without a decimal point before the milliseconds (#1074).

### Bug fixes

* `set_time()` now requires a literal decimal point before the milliseconds. Strings such as `0:0:0:1x500`
  previously wrote a valid TIME value instead of raising `ValueError` (#1074).
* A `DB` or `Row` layout can have a `#` comment after the type again, as `example/db_layouts.py` has. Since 2.1.0
  `43.1  Occupied  BOOL  # used by route` was read as a member `Occupied  BOOL  # used by` of type `route`, so
  `row["Occupied"]` raised `KeyError`. The type before the comment must be in upper case; any other `#`, as
  in `Main Pump #1` or `Valve Time #1`, is still part of the name (#1067).
* `Row` writes an `int` to an `LREAL` field, as it already does for `REAL`. `row["x"] = 5` on an `LREAL` member
  raised a bare `ValueError`; only a `float` was accepted (#1068).
* After `connect_routed()`, an automatic reconnect goes to the routed PLC again. It connected to the gateway PLC
  itself, so later reads and writes reached the wrong PLC (#1072).
* A reply that the PLC splits over several COTP data TPDUs is read whole. `Client`, `AsyncClient` and `Partner` took the
  first part for the whole reply and the next part for the answer to a later request (#1072).
* `list_blocks_of_type()` and `read_szl()` no longer cut a long answer short. They stopped after 100 follow-up replies;
  they now read up to 1000 and raise `S7ProtocolError` beyond that, or when an SZL does not fit in `S7SZL` (#1072).
* With a heartbeat, a request that met a heartbeat probe no longer takes its own reply for a stale one and times out
  (#1075).
* An error reply in an optimized parallel read no longer leaves the other replies for later requests, and a timeout there
  ends the connection, as any other timeout does (#1075).
* `set_ltod()` and `set_ldt()` raise `ValueError` for a value below their range, a negative LTOD or an LDT before
  1970-01-01, as `set_tod()` does for a negative TIME_OF_DAY. They raised `struct.error` from packing the negative
  nanosecond count (#1073).
* `write_tag()` and `encode_tag()` raise `ValueError` when an array tag gets the wrong number of values, as they already
  did for `BOOL` arrays. `write_tag("DB1:0:INT[5]", [1, 2])` wrote 0 to the other three elements in the PLC (#1076).
* The text of a tag for a BOOL array keeps the number of elements. `str(parse_tag("DB1.DBX9.4:BOOL[6]"))` was
  `DB1.DBX9.4:BOOL`, which reads back as a single bit (#1077).
* `get_byte()`, `get_word()`, `get_int()` and `get_uint()` read a read-only buffer, such as `memoryview(bytes)`.
  They masked each byte by writing it back into a slice of the buffer, which raised `TypeError: cannot modify
  read-only memory` for a read-only `memoryview`; they now mask without writing (#1079).

3.9.0
-----

### Upgrading

* `connect_routed()` needs the new keyword argument `dest_address`, and `COTP_PARAM_SUBNET_ID` and
  `COTP_PARAM_ROUTING_TSAP` are removed (#1042).
* `read_force_table()` is deprecated and returns an empty list; `read_process_image_partitions()` reads the SZL it used
  to read (#1059).
* `BOOL[n]` tags are read and written bit by bit, so `Tag.size` of such a tag is now the number of bytes the bits touch
  (#1043).
* Malformed tag and LOGO! VM addresses that used to be read as another address now raise `ValueError` (#1036, #1038).

### Bug fixes

* `set_dtl()` and `get_dtl()` accept the last second of the DTL range. They compared against
  2554-12-31 23:59:59 and so refused `DTL#2554-12-31-23:59:59.5`, although DTL runs to
  `DTL#2554-12-31-23:59:59.999999999` (#1065).
* `DB` rows can be looked up with an integer again: `db[0]`, as the documentation shows, and `7 in db` for an integer
  `id_field`. Rows are stored under string keys, so an integer key found nothing and `db[0]` returned `None`. A repeated
  integer id is now logged as not unique, as a repeated string id already was (#1064).
* `get_pg_block_info()` now reads a block the way Snap7's `Cli_GetPgBlockInfo` does. It read the MC7 size, load
  size, checksum and version from the wrong offsets and returned fixed dates; it now returns the flags, MC7, load,
  local data and SBB sizes from the block header, the code and interface dates it holds, and the author, family and
  name from the footer, with checksum and version 0 as in Snap7. It raises `S7ProtocolError` when the header's load
  size is not the block's size or no footer follows the MC7 code. Unlike Snap7, the local data and SBB sizes are not
  shifted left by 16 bits (#1060).
* `read_force_table()` is deprecated and returns an empty list without a request. SZL 0x0025, which it read, is not a
  force table: Siemens defines it as the assignment of process image partitions to OBs, with 4-byte records, and no
  S7 CPU reports forced bits through an SZL. It also parsed the partial-list header as the first entry. The new
  `read_process_image_partitions(ob=None)` reads SZL 0x0025 (or 0x0225 for one OB) into `ProcessImagePartition`
  records and raises when the CPU refuses the list, as S7-1200 and S7-1500 CPUs do (0xD401) (#1059).
* The server emulator now answers a native Snap7 client the way a CPU does. SZL 0x0000 has its partial-list header
  (`LENTHDR` 2, `N_DR`) and lists the diagnostic buffer, SZL 0x00A0 answers one record, and an uploaded DB is a whole
  block: the compact header, the DB bytes as MC7 code and a 56-byte footer, without which Snap7's `Cli_Download` and
  `Cli_GetPgBlockInfo` refuse it. A download larger than its DB is accepted when its MC7 code fits, and a downloaded
  block stores its MC7 code, so an uploaded block downloads back; other bytes are still stored as they are.
  `Client.upload()` returns the MC7 code the block header declares (not the footer after it), and `read_szl_list()`
  returns the SZL IDs without the partial-list header (#1057).
* A passive `Partner` now accepts the active partner's connection. `start()` started the accept thread before it set
  `running`, so the thread found nothing to do and exited: a passive partner never connected. A start that fails now
  leaves `running` false (#1056).
* `set_time()` now accepts every value in the TIME range, `-24:20:31:23.648` to `24:20:31:23.647`. It refused many
  values of day 24 and -24, such as `24:8:35:40.634` and `24:0:0:40.000` (#1051).
* nodeS7 text is now written only for tags nodeS7 can name, so it always reads back as the same tag. `str()` of a
  `NodeS7Tag` and the nodeS7 renderer wrote text that read back as another tag, or not at all: an array lost its
  count (`DB1:0:INT[5]` became `DB1,I0`), an FSTRING became a WSTRING (`DB1,WS0.8`), `STRING[020]` became
  `STRING[20]`, and a type without a nodeS7 typecode was written by name (`DB1,UINT0`), which does not parse. The
  renderer now raises `ValueError` for such tags, and `str()` of a `NodeS7Tag` built directly with one falls back to
  PLC4X syntax, which `parse_tag()` reads back (#1054).
* `discover()` and `identify()` now ignore a DCP response that pnio-dcp cannot parse. pnio-dcp raises on a malformed
  frame (a truncated block, a name that is not UTF-8), and that ended the whole `discover()` call: one device sending
  a bad Identify response hid every other device on the network. Such a frame is now logged at debug level and
  dropped (#1052).
* The server emulator no longer starts the CPU on a delete-block job: only a hot or cold start does. It accepts the
  century byte 0x20 when a client sets its clock, as it sends 0x20 itself from 2000 on. A USER_DATA error reply now
  names the request's function group, subfunction and sequence and carries the error code (such as `0x8104`) in the
  parameter error field, so a client that checks the group sees the error instead of a mismatch. Block numbers and
  download sizes must be ASCII digits: `int()` read ` +1_2` as block 12, and a download whose declared size read as
  `-00001` was acknowledged and could never complete, refusing every later job on the connection (#1049).
* `Row.set_value()` (and `row["name"] = value`) now reads the type case-insensitively, as `Row.get_value()` already
  did. A member specified as `Int` or `Bool` could be read but not written: `set_value` raised `ValueError`. `Row`
  also reads a specification index of 16 or more digits exactly; it went through `float()`, so
  `12345678901234567` named byte `12345678901234568` (#1048).
* `Partner.b_recv()` and the partner's background receiver now check a BSEND fragment before acknowledging it. A
  block whose fragments did not add up to the announced length was refused after its last fragment had been
  acknowledged, so the sender's `b_send()` reported the block as delivered while the receiver dropped it. Now the
  bad fragment gets no acknowledgement, so the sender's `b_send()` does not report success (#1047).
* `download()` and `AsyncClient.download()` now close the connection when a download fails after the PLC
  acknowledged REQUEST_DOWNLOAD. The PLC's download then stayed open on the live connection, and the PLC (and the
  emulator) refused every later job on it with `0x8104` until the client disconnected. With `auto_reconnect=True`
  the next operation reconnects (#1046).
* `AsyncClient` no longer fails a request with "Max stale packet retries" after more than three earlier requests
  were cancelled (for example by `asyncio.wait_for`) once they had been sent. Their replies still arrive first, and
  each counted as a stale packet against the next request although its own reply was on the way. The client now
  remembers the sequence numbers of cancelled requests and skips their replies without counting them (#1045).
* With `auto_reconnect=True`, `db_write()` and `write_area()` no longer send a write again after the connection
  drops once the write has been sent. The PLC may already have carried it out and only its acknowledgement was lost;
  sending it again on the new connection undid any write another party made in between, and still reported success.
  The client still reconnects, then raises `S7ConnectionError` so the caller knows the outcome is unknown. A write
  that never left, and every read, is still sent again (#1044).
* `read_tag()`, `write_tag()` and their async versions now pack a `BOOL[n]` tag bit by bit from the tag's bit, as
  a DB stores Array of Bool. `DB1.DBX0.0:BOOL[8]` read bit 0 of bytes 0 to 7, and writing it set bytes 1 to 7 to 0 or
  1, erasing whatever they held. `Tag.size` now counts the bytes the bits touch, and `write_tag()` keeps every other
  bit of those bytes (#1043).
* `connect_routed()` now sends the S7 subnet ID and the target's address inside the Connection Request's calling and
  called TSAPs, in libnodave's layout. It sent them as COTP parameters 0xC6 and 0xC7, which ISO 8073 defines as option
  selection and alternative protocol classes, and named no target address, so a gateway could connect to itself instead.
  **Upgrade:** `connect_routed()` needs the keyword argument `dest_address` (MPI/PROFIBUS or IPv4 address of the
  target), `subnet` also takes the two-part form `"0152-0013"`, `set_routing()` takes `dest_address`, and
  `COTP_PARAM_SUBNET_ID` and `COTP_PARAM_ROUTING_TSAP` are removed (#1042).
* `read_diagnostic_buffer()` now decodes the SZL 0x00A0 reply as Siemens documents it. It took the 4-byte
  partial-list header (`LENTHDR`, `N_DR`) for the start of the first record, and it read each record's time stamp
  from bytes 2–9 and its `info` from bytes 10–19. It now skips the header, reads `info` from bytes 2–11 and the
  time stamp from bytes 12–19, and raises `S7ProtocolError` when the header is missing, the record length is not
  20 or the reply holds fewer records than it announces (#1041).
* `Logo.read()` and `Logo.write()` now refuse a malformed VM address instead of reading or writing somewhere else.
  `parse_address` matched only the start of the address and parsed the number with `int()`, so `V10.3.4` was bit
  `V10.3`, `VW1_0` was `VW10`, `V10 ` was `V10` and `V1\u0660` (a non-ASCII digit) was `V10`. It now accepts only
  the whole address in ASCII digits, and every refusal raises `ValueError("Unknown address format: ...")` (#1038).
* The server no longer changes an area on a single-item write it refuses. A write that crossed the end of the area
  stored the bytes that fit and then answered with header error `0x8404`. Like a multi-item write, and like a real
  CPU, a single-item write is now all or nothing and is refused with an item return code and no header error: `0x05`
  when it does not fit the area and `0x0A` when the area is not registered. The client still raises `S7ProtocolError` (#1028).
* The server now reads and writes BIT items as single bits. It turned a BIT item's bit address into a byte address and
  dropped the bit number, so a BIT read returned the whole byte and a BIT write put the 0 or 1 into the whole byte,
  which also cleared or set the other seven bits. A BIT read now returns 0 or 1 with transport size BIT, and a BIT write
  changes only that bit, in single-item and multi-item requests (#1029).
* The server's SZL 0x0011 (module identification) now has the three records a real CPU sends: module (index
  `0x0001`), hardware (`0x0006`) and firmware (`0x0007`, with the version). It had only the module record, so tools
  that expect all three, such as nmap's `s7-info` script, failed against it (#1031).
* The `TypeError` from `get_string` for a string longer than its declared maximum now shows the actual and maximum lengths instead of the literal `{str_length}` and `{max_string_size}` placeholders (#1030).
* The clients now reject three malformed USER_DATA replies that they used to accept, which lean-s7's conformance
  corpus rejects: a success reply (return code `0xFF`) whose transport size is not `0x09` (octet string); a clock,
  set-clock, block-info or session-password reply that announces more data, although those services are never
  fragmented; and an SZL or block-list fragment whose data-unit reference differs from the first fragment's. Each now
  raises `S7ProtocolError`. Every USER_DATA reply in the public captures that lean-s7 replays already has these
  shapes, so real PLCs are not expected to be affected (#1033).
* Tag addresses (`parse_tag`, `PLC4XTag.parse`, `NodeS7Tag.parse`) now refuse malformed numbers. They took a sign
  (`DB1:-4:INT`, `M-1.0:BOOL`, which gave negative offsets and DB numbers), digit separators (`DB1:1_0:INT`), spaces
  inside the address and non-ASCII digits. An array count must now be at least 1 (`REAL[0]` gave a tag of size 0),
  and only a BOOL tag takes a bit index: `DB1:0.5:INT` used to drop the `.5` silently. Each now raises `ValueError`
  (#1036).

3.8.0
-----

### Upgrading

* python-snap7 now needs Python 3.11 or newer. Python 3.10 stopped receiving security fixes in October 2026, and the
  fixed releases of `filelock`, a development dependency, no longer support it. On Python 3.10, pip keeps installing
  3.7.0 (#1026).

### Bug fixes

* `AsyncClient` no longer hangs on a PLC that has stopped reading. A send now waits at most the connection timeout
  for the data to leave, then raises `S7TimeoutError` and drops the connection; before, it waited forever. A send that
  the caller cancels part-way also drops the connection, since part of a request may still be queued. `disconnect()`
  now returns even when unsent data is queued: it drops the connection instead of waiting for the data to drain.
  Found while adding the same bound to lean-s7 (gijzelaerr/lean-s7#26) (#1025).
* `as_upload()`, `as_full_upload()` and `as_list_blocks_of_type()` now contact the PLC. Since 3.0.0 they returned 0
  without doing anything. Like the other `as_*` methods they finish before they return. If the result does not fit in
  the buffer, `as_upload()` and `as_list_blocks_of_type()` store what fits and raise `S7Error` with code `0x02100000`
  (`errCliPartialDataRead`) (#1014).
* The callback from `set_as_callback()` is now called with the native Snap7 operation code and 0 each time an `as_*`
  method succeeds. Since 3.0.0 it was stored but never called. It runs before the method returns, and not when the method
  raises (#1015).
* Reads and writes whose start or last element does not fit the 24-bit address field of an S7 request now raise
  `ValueError` before anything is sent: a byte address above 2097151 (0x1FFFFF), or a counter or timer number above
  16777215 (0xFFFFFF). Before, the top bits were dropped and the request read or wrote a different address. This
  covers `read_area()`, `write_area()`, the `db_*`, `mb_*`, `eb_*`, `ab_*`, `ct_*` and `tm_*` helpers,
  `read_multi_vars()` and `write_multi_vars()` on `Client` and `AsyncClient`; a chunked transfer or multi-variable
  call is checked as a whole, so no part of it is sent (#1017).
* `get_bool()` and `set_bool()` now raise `ValueError` for a bit index outside 0-7. Before, `get_bool()` returned
  `False` for index 8 or more and `set_bool()` with `False` did nothing, so a wrong bit index went unnoticed. This
  also applies to `Row`/`DB` `BOOL` fields such as `"10.8"`, to `db_read_bool()` and `db_write_bool()`, which now
  check before they read from the PLC, to `BOOL` tags such as `DB1.DBX0.8:BOOL`, which now fail when parsed, and to
  the CLI's `--bit` option (#1018).
* `Client.read_multi_vars()` with the read optimizer on (two or more dict items) now reads counter (`Area.CT`) and
  timer (`Area.TM`) items on their own with `read_area()`, so `size` counts counters or timers as it does with the
  optimizer off. Before, the optimizer requested them as bytes at byte offset `start`, which returned the wrong data
  (half the bytes, from the wrong place), and the 24-bit address check used the byte rule for them. Results keep the
  order of the items (#1020).
* `Client.read_multi_vars()` now reads each ctypes `S7DataItem` with its `WordLen`, as native Snap7 does: `Start` is
  a bit address for `WordLen.Bit`, and `Amount` counts elements of the word length, so a `WordLen.Word` item with
  `Amount` 2 fills four bytes of `pData`. Before, every item was read as `Amount` bytes from byte `Start`, and the
  24-bit address check followed that byte rule. Counter and timer items are still read as counters and timers,
  whatever their `WordLen`, as in native Snap7. Any other item with an invalid `WordLen` or a negative `Amount` now
  raises `ValueError` before anything is sent, as in `write_multi_vars()` (#1019).
* `Client.write_multi_vars()` now writes ctypes `S7DataItem` counter (`Area.CT`) and timer (`Area.TM`) items as
  counters and timers whatever their `WordLen`, as native Snap7 does and as `read_multi_vars()` reads them. `Amount`
  counts counters or timers, two bytes each, and `Start` is the counter or timer number. Before, a counter or timer
  item with `WordLen.Byte` was sent with the byte transport size and a byte address, and `Amount` counted bytes;
  code that relied on that must halve `Amount`, or it now writes twice as many bytes from `pData`. A counter or timer
  item with `WordLen` 0 is now accepted (#1021).

### Tests

* `tests/test_lean_properties.py` checks python-snap7 against properties proved in the
  [lean-s7](https://github.com/gijzelaerr/lean-s7) model: chunked `read_area()` and `write_area()` requests cover the
  range in order without gaps or overlap and stay within the PDU budget, counter and timer chunks advance by numbers,
  and the util getters and setters round trip at any offset without touching other bytes (#1016).

3.7.0
-----

### New features

* U-SEND and U-RECV communication with up to 4 data blocks. Sending is performed using the function
  `u_send(number of blocks)`. `b_recv()` and `as_b_recv()` process both b_send and u_send data. Since the payload of
  u_send transmissions can be split into up to 4 parts, new helpers are required for the data buffers:
   * `set_u_send_data(data_1, data_2, data_3, data_4)`.
     The data_1 is shared with the data for b_send. Data 2-4 can be None when not needed.
   * `get_u_recv_data()` returns a tuple with:
     * data_1: Received data from b_send or u_send transmissions
     * data_2: Received data from u_send transmissions
     * data_3: Received data from u_send transmissions
     * data_4: Received data from u_send transmissions
     * datablock_count: 0 for b_send or 1-4 for u_send transmissions.

  (#998)
* `set_s5time()` writes an `S5TIME` value from a `timedelta`, or from the string that `get_s5time()` returns. It picks
  the smallest time base that holds the value and truncates to that base's resolution, as STEP 7 does for an `S5T#`
  constant. `S5TIME` tags can now be written with `write_tag` and `encode_tag`, and `Row` sets `S5TIME` fields.
  Previously writing an `S5TIME` tag raised `ValueError` (#1002).

### Bug fixes

* `set_param(Parameter.RecvTimeout, ms)` sets how long `Client` and `AsyncClient` wait for a reply, before or after
  connecting, and after an automatic reconnect. Previously the value was stored but never used: every reply wait was
  5 seconds, while `get_param()` reported 3000. The default is now 5000 ms, the wait the clients already used, so a
  client that never sets it behaves as before. A value of 0 or less raises `ValueError`. `connect_routed()` still waits
  its `timeout` argument until `RecvTimeout` is set after connecting (#1011).
* `get_cp_info()` reads SZL 0x0131 index 0x0001 and `get_protection()` SZL 0x0232 index 0x0004, the records Snap7
  reads, and both decode them after the SZL header and record index. `S7CpInfo.MaxMpiRate` and `MaxBusRate` are
  32-bit, as in the record. Previously `get_cp_info()` failed with 0xD402 on an S7-1500 (CPU 1511-1 PN FW V2.9,
  1512SP F-1 PN FW V4.1), and against any real PLC both decoders returned the SZL header as the values (#1010).
* Getters raise `BufferTooShortError` when the buffer holds fewer bytes than the value needs from `byte_index`, with
  the setters' message (`2 bytes at index 0 do not fit in a buffer of 1 bytes`). Setters raise it too. It subclasses
  `ValueError`, `IndexError` and `struct.error`, so code that caught what a getter raised before still catches it.
  Previously getters raised one of those three depending on the type, and `get_s5time()`, `get_time()` and
  `get_fstring()` returned a wrong value; `get_time()` could turn a negative `TIME` positive (#1008, #1009).
* `get_s5time()` ignores bits 14 and 15 of the word, which are not part of an `S5TIME` value. Previously a value with
  either bit set raised `ValueError: This value should not be greater than 3`. A count digit that is not BCD now
  raises a `ValueError` that says so, instead of an `int()` parse error (#1005).
* `get_ltime()` truncates a negative value towards zero to whole microseconds, as it already did for a positive one.
  Previously `LTIME#-1500NS` read as -2 µs and `LTIME#-999NS` as -1 µs (#1006).
* `Row` reads and writes `LINT`, `ULINT`, `LWORD`, `LTIME`, `LTOD` and `LDT` fields, and accepts `DT` as a short name for
  `DATE_AND_TIME`, as tags already do. Previously a layout with one of these types raised a bare `ValueError` on read
  and write, although the getters and setters exist (#1004).
* `disconnect()` no longer sends a COTP disconnect request, in both clients. It closes its sending side of the TCP
  connection, waits up to one second for the PLC to close its own, and then closes the socket; RFC 1006 releases a
  connection that way. A CP 343-1 answered the disconnect request with a reset and kept the connection's resource
  until the PLC restarted. The reporter confirmed on a CPU 313C behind a CP 343-1 that the resource is now
  released (#972, #987).
* get_status(): A lost connection drops the status from 2 (connected) to 1 (started). Previously, the status remained
  at 2. (#1000).
* `b_recv()` returns 1 and not -1 on a timeout, as documented (#1000).
* `ISOTCPConnection._recv_exact()`: If a timeout occurs before the first byte of a frame, the connection remains
  intact. If a frame is incomplete, an S7ConnectionError is raised and the connection state is reset (#1000).

3.6.0
-----

### New features

* `Server.register_area()` takes a `read_only` keyword. The server refuses a client write to a read-only area with
  item return code `0x03`, "accessing the object not allowed", and no header error, as an S7-1214C V4.2 does for a
  write-protected DB. Reads still work, and a block download is not refused (#992).

* `b_send()`, `b_recv()`, `as_b_send()` and `as_b_recv()` now allow fragmentation into multiple network frames.
  This enables transmissions of up to 65,534 bytes per request (#994).
  A BSend that fits in one frame now carries an incrementing data-unit reference, as a CPU's own BSEND does in
  captures from an S7-300 and an S7-1500; the rest of that frame is unchanged (#994).

3.5.0
-----

### Bug fixes

* `get_cpu_state()` now reads the CPU's operating state from SZL 0x0424, in both clients. Previously it sent a read
  request with no address and returned `"S7CpuStatusRun"` whatever the PLC answered. Startup, HOLD and DEFECT are
  reported as `"S7CpuStatusStop"`, as native Snap7 does. A PLC that refuses SZL 0x0424 now raises `S7ProtocolError`;
  the heartbeat of the synchronous client counts such a refusal as a live connection. Not yet tested on hardware (#988).
* The server answers SZL 0x0424 from its CPU state, and refuses a read request that has no address specification.
  Previously it answered such a request with the first four bytes of DB1 (#988).
* `read_tags` and `read_multi_vars` with a list of dicts now accept more than 20 items, in both clients. Previously
  they raised `ValueError` over `MAX_VARS`, although the read optimizer already splits a read over several requests.
  The optimizer now also puts at most 20 items in one request; `optimizer.packetize` takes a `max_items` argument
  for this. The ctypes form of `read_multi_vars` and `write_multi_vars` keep the limit (#989).
* `read_tags` now raises `NotImplementedError` for a symbolic tag, as `read_tag` does, in both clients (#989).

3.4.0
-----

### New features

* Add `snap7.tags.decode_tag` and `snap7.tags.encode_tag`, which convert between a tag's raw bytes and a Python
  value, for applications that batch their own raw reads and writes. The private names in `snap7.client` still
  work (#973).

### Bug fixes

* `set_wchar` now raises `ValueError` for a character above U+FFFF, as `set_wstring` does. Previously it grew the
  buffer by two bytes, shifting every later field (#968).
* Clock data with a milliseconds digit above 9 is now rejected, by the client when reading the clock and by the server
  when setting it. Previously `12 a3` decoded to `.130` (#966).
* `parse_tag` now raises `ValueError` under `strict=True`, the default, for a type with no known size, such as
  `DB1.DBB0:STRING` without a length. Previously this failed only when `.size` was read. `S5TIME` now has a size
  and can be read, but not yet written (#974).
* `read_szl` and `list_blocks_of_type` now check the PDU reference of follow-up replies, in both clients. Previously a
  stale fragment was added to the result (#967).
* `disconnect()` now addresses its COTP disconnect request to the PLC's connection reference, in both clients.
  Previously it used the client's own reference. The passive `Partner` now echoes the active partner's reference in
  its connection confirm (#979). This does not fix #972: a capture with this change shows a CP 343-1 still keeping
  each connection allocated until it is restarted.
* All `snap7.util` setters now raise `ValueError` when the value doesn't fit in the buffer. Most of them silently grew
  a short `bytearray`, which changed the length written to the PLC or shifted later fields, and `set_lreal`,
  `set_string`, `set_bool` and the other single-byte setters raised `struct.error` or `IndexError` (#975).

3.3.1
-----

### Bug fixes

* The server now handles multi-item WRITE_VAR requests, such as a `PUT` with several areas. Previously only the
  first item was written while the response still reported success; now every item is written and gets its own
  return code (#959).

3.3.0
-----

### New features

* Add the typed DB accessors (`db_read_int`, `db_write_real`, `db_read_string`, ...,
  `db_read_array`/`db_write_array`) and the tag helpers (`read_tag`, `write_tag`,
  `read_tags`) to `AsyncClient`, matching the synchronous `Client`, as well as
  `is_alive`, `connect_routed`, and `read_diagnostic_buffer`. (#922)

### Bug fixes

* `get_string` and `get_wstring` now raise `ValueError` when the buffer is shorter than the declared current length,
  instead of silently returning a truncated value (#945).
* USERDATA responses whose last-data-unit byte is neither `0x00` nor `0x01` are rejected with `S7ProtocolError`
  instead of being treated as "more data" (#946).
* `get_wstring` compared the declared maximum in bytes with the 16382-character limit, so any WSTRING with a
  capacity of 8192 characters or more was rejected, including ones written by `set_wstring` (#923).
* The get-block-info request now places the trailing `A` after the block number, as native Snap7 does
  (`'0' type '00001' 'A'`), instead of before it. The bundled server parses the new layout (#929).
* `set_plc_datetime` encoded the weekday as Monday=1, but S7 DATE_AND_TIME counts Sunday=1 .. Saturday=7, so every
  day was off by one position. The bundled server's clock reply uses the same convention now (#932).
* `set_plc_datetime` now raises `ValueError` for years outside 1990-2089 instead of silently sending a different
  year, since the two-digit S7 year cannot represent them (#933).
* `parse_get_clock_response` now accepts the ten-byte S7 clock reply (reserved, century, then the time with milliseconds)
  that native Snap7 and PLCs send, and still accepts the legacy eight-byte form. The bundled server emits the
  ten-byte form (#934).
* `parse_response` now fails on any nonzero S7 header error word, as native Snap7 does, instead of only when the error
  class is nonzero. Read and upload responses with error class 0 and a nonzero error code were previously treated as
  successes while the write path rejected them (#930).
* `parse_list_blocks_response` now requires exactly the seven four-byte block-type entries (28 bytes) that native Snap7
  expects, with distinct, known type codes. Empty or partial tables and duplicate entries are rejected instead of being
  reported as zero block counts (#939).
* `set_plc_datetime` and the session-password calls now accept the null acknowledgement (return code 0x0A, no data) that
  real PLCs send for services that return no data, instead of failing with "Object does not exist". The bundled
  server acknowledges these services the same way (#940).
* Compress now uses the PI service `_GARB` and copy RAM to ROM uses file system `EP` with `_MODU`, matching real
  engineering tools and native Snap7, instead of the invented `_MSZL`. The bundled server recognises the new
  requests (#941).
* Read-SZL requests now carry the `0xFF`/octet-string data header and continuation requests the 12-byte parameter
  block (method `0x12`) that real engineering tools send; both previously used the header of a request without data
  and an 8-byte parameter block (#942).
* `get_order_code` no longer keeps the trailing space padding of the order code on S7-1200/1500 CPUs, for example
  `6ES7 212-1BE40-0XB0 ` is now `6ES7 212-1BE40-0XB0` (#949).

### Documentation

* Add a "Tested and Verified Hardware" section to the PLC support matrix, listing the CPUs, firmware versions and
  python-snap7 versions the real-PLC acceptance suite has passed on (S7-1200 CPU 1212C V4.7.3, S7-1500 CPU 1511F-1 PN
  V2.9.7). (#947)

3.2.1
-----

Bug-fix and packaging release, with a few small additions.

### Packaging

* Include the full test suite (`tests/__init__.py`, `tests/conftest.py`, PLC setup
  files), examples, docs, and `CHANGES.md` in the source distribution (#912, #913).
* Remove leftover HarpoS7 test fixtures and transpiler from the S7CommPlus
  split (#914).

### New features

* Add an `on_operation` callback to the synchronous and asynchronous clients,
  invoked after each PLC operation with its name, duration, and whether it
  raised, plus an example Prometheus metrics exporter (#843, #901).
* Add a safe, Gherkin-based real-PLC acceptance program with restored scratch
  writes and sanitized JSON/JUnit reports (#840, #892, #908).

### Bug fixes

* Match the classic Snap7 upload wire layout, collect every upload fragment, and
  reject malformed, truncated, or mismatched S7/USERDATA responses (#903).
* Use the PLC-driven request/response sequence for block download and match
  classic S7 wire vectors for list-blocks-of-type, set clock, get block info,
  and password requests (#904).
* Fix the return type annotations of `snap7.util.get_byte` and `get_word`, which
  return `int`, not `bytes`/`bytearray` (#910).

3.2.0
-----

Feature and robustness release for the classic S7 protocol implementation.

### Packaging

* Move S7CommPlus support to the standalone
  [`s7commplus`](https://github.com/gijzelaerr/s7commplus) package. The `s7`
  import remains available as an alias for the classic `snap7` package.

### New features

* Add configurable request rate limiting to synchronous and asynchronous
  clients, including fixed-interval and token-bucket modes (#823).
* Add synchronous and asynchronous APIs for forcing I/O bits, cancelling
  forces, and reading the PLC force table (#796, #800).
* Add synchronous and asynchronous session password set/clear APIs for
  password-protected PLCs (#792, #799).
* Support LOGO reconnection, heartbeat, rate-limiting, and connection callback
  options while preserving explicit TSAPs (#875).
* Add an experimental serial PPI client for S7-200 PLCs, including V-memory,
  system-memory, I/O, counter, and timer access (#824).

### Bug fixes

* Parse structured and flat SZL 0x0011 records correctly when reading order
  codes and firmware versions from S7-1500 and classic PLCs (#783, #789).
* Dispatch server callbacks and queue protocol events for client requests
  instead of reporting only the server start event (#853, #856).
* Validate classic S7 TPKT bounds and COTP Class 0 headers in synchronous and
  asynchronous clients (#874).
* Reject incomplete reads and mismatched or missing read/write
  acknowledgements (#874).
* Size read/write chunks in whole elements and preserve ctypes write
  datatypes; correct BIT lengths and timer/counter index addressing (#874).
* Validate `write_multi_vars()` inputs consistently and preserve each item's
  declared datatype (#855, #874).
* Echo the calling and called TSAP values in server connection confirmations,
  and restart the receive deadline after each complete TPKT header (#893).
* Return S7 item errors for reads from unregistered server areas or addresses
  outside registered memory instead of returning fabricated data (#896).

3.1.2
-----

Corrective bug fix and robustness release replacing the yanked 3.1.1 release.

### Corrections

* Withdraw the vulnerability and CWE characterizations published with 3.1.1.
  Independent review found that those descriptions overstated or incorrectly
  described the affected code paths.

### Robustness fixes

* Bound the server to 64 simultaneous clients by default, enforce the existing
  `MaxClients` parameter, and allow `max_clients` configuration.
* Validate block-download targets and declared sizes before allocating transfer
  state, cap accumulated data at the declared size and registered area's
  capacity, and clean up abandoned upload/download state on disconnect.
* Correct block-download address parsing so the requested DB number is used
  instead of silently falling back to DB1.
* Bound COTP request reassembly to 1 MiB and apply one absolute deadline across
  all fragments of a request.
* Apply COTP TPDU-size validation consistently to sync and async clients.
* Add regression tests for invalid PDU negotiation, TPDU-size validation,
  connection limits, request reassembly, and block-download limits.

3.1.1 (yanked)
----------------

This release was yanked because its security descriptions were inaccurate and
some of its input-hardening changes were incomplete. Use 3.1.2 instead.

### Robustness changes

* Validate COTP TPDU-size encodings in the synchronous client.
* Normalize implausibly small negotiated PDU lengths and ensure read/write
  chunk sizes remain positive.
* Stop finalizing downloads into unregistered server memory areas. This did not
  bound the download accumulator and was completed in 3.1.2.

### Bug fixes

* Fix `connection_type` not applied in TSAP composition during
  `connect()` (#766)
* Fix auto-reconnect not triggered on multi-block read path (#787)
* Support multi-byte string encodings (GBK, UTF-8) in `get_string`,
  `set_string`, `get_fstring`, `set_fstring` (#788)
* Thread encoding parameter through `read_tag` / `write_tag` /
  `read_tags` (#786)
* Server: reassemble COTP-fragmented requests; include TPDU size
  parameter in Connection Confirm so clients don't fall back to the
  128-byte ISO 8073 default (#804)
* Server: fix `INT` and `DINT` word lengths returning wrong byte count
  in read requests (#804)

### Thanks

* [@b1163646804](https://github.com/b1163646804) — multi-byte encoding
  support and testing (#788)
* [@domelg](https://github.com/domelg) — server COTP fragmentation and
  INT/DINT byte count bug reports (#804)

3.1.0
-----

Feature and bug fix release for the pure Python S7 communication library.

### New features

* **AsyncClient** for `asyncio` support (#593)
* **Unified Tag API**: `client.read_tag("DB1.DBD0:REAL")` with PLC4X /
  Siemens STEP7 syntax (#697)
* **Dual-dialect tag parsing**: PLC4X and nodeS7 tag formats with
  auto-detection (#701)
* **Multi-variable read optimizer** with parallel dispatch (experimental, #641)
* **S7 routing** for multi-subnet PLC access (experimental, #639)
* **Heartbeat monitoring** and auto-reconnect with exponential backoff (#635)
* **Structured logging** with PLC connection context (`snap7.log`, #688)
* **PROFINET DCP** network discovery (#634)
* **CLI tools** for PLC interaction (`pip install "python-snap7[cli]"`, #631)
* **Demo server** exposing real host metrics (#704)
* Typed DB access methods (`db_read_bool`, `db_read_int`, etc., #632)
* Symbolic addressing — read/write by tag name (experimental, #638)
* Diagnostic buffer reading (#690)
* Array read/write helpers (`db_read_array`, `db_write_array`, #693)
* Missing data type setters: `set_lint`, `set_ulint`, `set_ltime`, `set_ltod`, `set_ldt` (#693)
* Property-based testing with Hypothesis (#636)

### Bug fixes

* Fix `AttributeError` from `__del__` during interpreter shutdown (#707)
* Fix server SZL 0x001C response to match real PLC format (#694)
* Fix `connection_type` in TSAP composition during connect (#766)
* Accept `memoryview` in setter and getter type annotations (#647)
* Zero-pad milliseconds in `get_time` (#716)
* Fix PI service PDU format for PLC control commands (#743)
* Fix `get_cpu_info` and `S7SZL.__str__` (#692)
* Fix partner S7 Communication Setup and bsend/brecv PDU format (#669)
* Fix `get_dtl` microsecond parsing (4-byte nanosecond field)
* Fix `set_date` unsigned short for day count
* Fix `set_tod` float precision loss
* Validate BMP range in `set_wstring`
* Fix async `get_cpu_info` SZL offsets (#702)
* Fix demo primary-IP guess with VPN/tunnel interfaces (#708)
* Fix mypy errors in server SZL list (#695)
* Robustness: 210+ S7 error codes, auto PDU splitting, stale packet retry (#580)

### Improvements

* Set `TCP_NODELAY` and `SO_KEEPALIVE` on all sockets (#677)
* Export `get_ulint`, `get_lint`, `get_date_time_object` from `snap7.util` (#652)
* Documentation restructured: API Reference + Internals sections

### Thanks

* [@hs2bws-hash](https://github.com/hs2bws-hash) — extensive real PLC testing of Partner BSend/BRecv (#668)
* [@QuakeString](https://github.com/QuakeString) — read optimizer inspiration via python-snap7-optimized fork

3.0.0
-----

Major release: python-snap7 is now a pure Python S7 communication library.
This version completely breaks with the previous approach of wrapping the C snap7
shared library. The entire S7 protocol stack is now implemented in pure Python,
greatly improving portability and making it easier to install and extend.

* **Breaking**: The C snap7 library is no longer required or used
* Complete rewrite of the S7 protocol stack in pure Python
* Native Python implementation of TPKT (RFC 1006) and COTP (ISO 8073) layers
* Native S7 protocol PDU encoding/decoding
* Pure Python server implementation for testing and simulation
* No platform-specific binary dependencies — works on any platform that runs Python
* Improved error handling and connection management
* Full type annotations with mypy strict mode
* CLI interface for running an S7 server emulator (`pip install "python-snap7[cli]"`)

If you experience issues with 3.0, please report them on the
[issue tracker](https://github.com/gijzelaerr/python-snap7/issues) with a clear
description and the version you are using. As a workaround, pin to the last
pre-3.0 release:

    $ pip install "python-snap7<3"

### Thanks

Special thanks to the following people for testing, reporting issues, and providing
feedback during the 3.0 development:

* [@lupaulus](https://github.com/lupaulus) — extensive testing and bug reports
* [@spreeker](https://github.com/spreeker) — testing and feedback
* [@nikteliy](https://github.com/nikteliy) — review and feedback on the rewrite
* [@amorelettronico](https://github.com/amorelettronico) — testing
* [@razour08](https://github.com/razour08) — testing
* [@core-engineering](https://github.com/core-engineering) — bug reports (#553)
* [@AndreasScharf](https://github.com/AndreasScharf) — bug reports (#572)
* [@Robatronic](https://github.com/Robatronic) — bug reports (#574)
* [@hirotasoshu](https://github.com/hirotasoshu) — feedback (#545)
* [@PoitrasJ](https://github.com/PoitrasJ) — bug reports (#479)

1.2
---

* fix wheel tag for linux x86_64 by @nikteliy in https://github.com/gijzelaerr/python-snap7/pull/297
* Fixed typo area doesn't exist areas does by @Ofloo in https://github.com/gijzelaerr/python-snap7/pull/306
* add get_time and set_time in util by @Yingliangzhe in https://github.com/gijzelaerr/python-snap7/pull/308
* modification of TIME data type by @Yingliangzhe in https://github.com/gijzelaerr/python-snap7/pull/311
* added DATE_AND_TIME Value as Datetime object by @zsisamci in https://github.com/gijzelaerr/python-snap7/pull/312
* #273 by @nikteliy in https://github.com/gijzelaerr/python-snap7/pull/321
* Add byte type parsing to DB_Row API + set parsing case insensitive by @LoicGRENON in https://github.com/gijzelaerr/python-snap7/pull/315
* added missing types in  WordLen by @zsisamci in https://github.com/gijzelaerr/python-snap7/pull/326
* Add support for read/write unsigned value from bytearray by @LoicGRENON in https://github.com/gijzelaerr/python-snap7/pull/316
* fixing ip string paramters to c function by @zsisamci in https://github.com/gijzelaerr/python-snap7/pull/329
* Add py.typed marker file by @mthuurne in https://github.com/gijzelaerr/python-snap7/pull/342
* require correct package name, fixes issue #344 by @gijzelaerr in https://github.com/gijzelaerr/python-snap7/pull/345
* Fix warnings by @nikteliy in https://github.com/gijzelaerr/python-snap7/pull/350
* Update license identifier by @Shortfinga in https://github.com/gijzelaerr/python-snap7/pull/349
* Update client db_write docs by @pwablito in https://github.com/gijzelaerr/python-snap7/pull/352
* Fix db_offset calculation error by @lubbbert in https://github.com/gijzelaerr/python-snap7/pull/351
* fix #355 by @swamper123 in https://github.com/gijzelaerr/python-snap7/pull/359
* fix #272 by @swamper123 in https://github.com/gijzelaerr/python-snap7/pull/360
* fix get_time for small values by @swamper123 in https://github.com/gijzelaerr/python-snap7/pull/358
* add more getter methods for utils by @swamper123 in https://github.com/gijzelaerr/python-snap7/pull/357
* Prepare for 1.2 by @gijzelaerr in https://github.com/gijzelaerr/python-snap7/pull/364

### New Contributors

* @Ofloo made their first contribution in https://github.com/gijzelaerr/python-snap7/pull/306
* @zsisamci made their first contribution in https://github.com/gijzelaerr/python-snap7/pull/312
* @LoicGRENON made their first contribution in https://github.com/gijzelaerr/python-snap7/pull/315
* @mthuurne made their first contribution in https://github.com/gijzelaerr/python-snap7/pull/342
* @Shortfinga made their first contribution in https://github.com/gijzelaerr/python-snap7/pull/349
* @pwablito made their first contribution in https://github.com/gijzelaerr/python-snap7/pull/352
* @lubbbert made their first contribution in https://github.com/gijzelaerr/python-snap7/pull/351

**Full Changelog**: https://github.com/gijzelaerr/python-snap7/compare/1.1...1.2

1.1
---

* Make a binary wheel for all platforms (#232)
* Improve doc strings of all functions (#242)

Special thanks for this release to
 * Fabian Beitler
 * Nikteliy
 * Lautaro Nahuel Dapino

1.0
---

 *  Drop python 2 support  (#214)
 *  Feature request: ReadSZL()  (#196)
 *  Keep argument format across the functions  (#193)
 *  Drop Python2 Tests  (#167)
 *  Support for S5TIME  (#163)
 *  Add type annotations  (#157)
 *  client.full_upload() return bytearray size 65536  (#127)
 *  Some client tests segfault on Linux  (#26)
 *  Not all functions are implemented yet  (#25)

special thanks to [Fabian Beitler](https://github.com/swamper123) and
[Nikteliy](https://github.com/nikteliy>) for their contributions to the 1.0 release!




0.11
----

 * Update read_multi.py (#132)
 * Added fixes to snap7/client.py read_area function to allow for Counter and Timer Reads  (#121)
 * Post to a public docker repository? (#119)
 * Implementation of Cli_SetDateTime, Cli_GetDateTime enhancement (#114)


0.10
----

 * Fix OSX travis build #99
 * util.get_int() broken #101
 * Compatibility issue with Python3 #109
 * Logo 8 improvements bug #105


0.7
---

* util.get_int() broken (#65, #71)
* fix Add files via upload bug (#59)

Special thanks to Pelle van der Heide for solving issues


0.6
---

* Add __del__ to client, server and partner (#69)
* Add files via upload (#59)

Special thanks to xybsoft for solving issues

0.5
---

* adding some missing functions
* fixing Python3 support (issue #43)
* improving the documentation

0.4
---

More functions added:

* client.plc_stop
* client.plc_cold_start
* client.plc_hot_start
* client.read_multi_vars

0.2.1
-----

Small fix, README.rst was not included in sdist


0.2
---

- Add support for Windows
- Add functions added in Snap7 1.1.0
- Add missing client functions
- fix some partner functions
- simplified API

0.1
---

- Initial release.
