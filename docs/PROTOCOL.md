# RTL9210/RTL9210B SPI flash protocol

This document describes the clean-room USB Bulk-Only Transport (BOT) and vendor
SCSI protocol implemented by `rtl9210-flasher` to inspect, configure, dump, and
flash Realtek RTL9210 and RTL9210B USB-to-NVMe/SATA bridge controllers without
root privileges or `CAP_SYS_RAWIO`.

## USB transport

`rtl9210-flasher` communicates directly with the bridge's USB Mass Storage BOT
interface via `libusb` (`pyusb`).

- **USB IDs**:
  - `0bda:9210` — main firmware mode (`mode=2`)
  - `0bda:9200` — golden/recovery firmware mode (`mode=3`)
- **Interface selection**: locate the descriptor with `bInterfaceClass = 0x08`
  (Mass Storage), `bInterfaceSubClass = 0x06` (SCSI transparent command set),
  and `bInterfaceProtocol = 0x50` (BOT).
- **USB 3.x UASP switching**: on USB 3.x ports the bridge typically attaches
  under alternate setting `1` using UASP (`08/06/62`). After detaching any
  active kernel driver (`uas` or `usb-storage`) and claiming the interface, the
  host explicitly sends `SET_INTERFACE` to select the BOT alternate setting
  before issuing bulk transfers. On exit, the interface is released and the
  previous kernel driver is reattached.

### BOT framing

Every SCSI command is wrapped in standard USB Mass Storage BOT packets:

- **CBW (Command Block Wrapper, 31 bytes, Bulk OUT)**:
  - Signature `0x43425355` (`"USBC"`), little-endian `uint32`
  - Tag (non-zero monotonic `uint32`)
  - Transfer length (`uint32`, little-endian)
  - Flags: `0x80` for data-in, `0x00` for data-out or no-data
  - LUN: `0`
  - CDB length (`1..16`)
  - 16-byte CDB payload (zero-padded)
- **CSW (Command Status Wrapper, 13 bytes, Bulk IN)**:
  - Signature `0x53425355` (`"USBS"`), little-endian `uint32`
  - Echoed tag (`uint32`)
  - Data residue (`uint32`, little-endian)
  - Status byte:
    - `0x00` — passed (SCSI GOOD)
    - `0x01` — failed (auto-issue `REQUEST SENSE`, opcode `0x03`, 18 bytes)
    - `0x02` — phase error (issue Bulk-Only Mass Storage Reset, class request
      `0xFF`, `bmRequestType = 0x21`, and clear endpoint halts)
- **STALL handling**: an `EPIPE` error during data-in, data-out, or CSW read
  clears the halt condition on the affected endpoint (`CLEAR_FEATURE`
  `ENDPOINT_HALT`) before continuing or reading the CSW.

## Vendor SCSI CDB layout

Vendor commands use 16-byte CDBs with little-endian address and length fields:

| Byte offset | Field   | Notes                               |
| ----------- | ------- | ----------------------------------- |
| `0`         | Opcode  | `0xE2` (read) or `0xE3` (write)     |
| `1..3`      | Unused  | `0x00`                              |
| `4`         | Subcmd  | Vendor subcommand selector          |
| `5..7`      | Unused  | `0x00`                              |
| `8..11`     | Address | 32-bit little-endian address        |
| `12..15`    | Length  | 32-bit little-endian transfer count |

### Read commands (`0xE2`)

| Subcmd | Length   | Address       | Purpose                                                       |
| ------ | -------- | ------------- | ------------------------------------------------------------- |
| `0x92` | variable | flash address | Read SPI flash bytes                                          |
| `0xA2` | `4`      | reg address   | Read 32-bit MMIO register                                     |
| `0xA5` | `20`     | `0`           | Query firmware version (`data[0].data[4].data[8]`)            |
| `0xA6` | `1`      | `0`           | Query boot mode (`1` = main, `2` = golden, other = ROM)       |
| `0xC2` | `4`      | `0`           | Query SPI flash JEDEC ID (LE32: `[cap, type, mfr, 0x00]`)     |
| `0xCB` | `1`      | `0`           | Query DMA flag                                                |

Notes:

- `E2/0xA6` requires transfer length to be exactly `1`.
- `E2/0xC2` returns the JEDEC ID in little-endian byte order:
  `raw[0]` is capacity code, `raw[1]` is memory type, and `raw[2]` is the
  manufacturer ID (for example `13 60 5e 00` decodes to JEDEC `5e 60 13`, Zbit
  512 KB).

### Write commands (`0xE3`)

All `0xE3` commands use the **data-out** direction, including `E3/0x30`
restart. Sending `E3/0x30` as data-in fails with `INVALID COMMAND OPERATION
CODE` (`ASC=0x20`).

| Subcmd | CDB address          | Data-out payload    | Purpose                                       |
| ------ | -------------------- | ------------------- | --------------------------------------------- |
| `0x10` | `addr \| 0x20000000` | 4-byte LE32 `uaddr` | Latch uncached SPI flash write address        |
| `0x11` | `0`                  | 4096 bytes          | Erase and program 4 KB sector at latched addr |
| `0x23` | reg address          | 4-byte LE32 value   | Write 32-bit MMIO register                    |
| `0x30` | `0`                  | 1 byte (`0x00`)     | Restart bridge into updated firmware          |

On `E3/0x11`, `CDB[8:12]` must be `0`; the target sector address comes from the
preceding `E3/0x10` command.

### Write unlock prerequisite

Before issuing `0xE3` writes, the bridge requires an exact-length `E2/0x92`
header read that unlocks the write path:

- In **main firmware mode (`mode=2`)**: read `0x60` bytes from `0xAC004000`.
- In **ROM/golden mode (`mode=1` or `mode=3`)**: read `0x18` bytes from
  `0x8C013000`.

Skipping this read or using a different length causes `0xE3` commands to be
rejected.

## 512 KB SPI flash memory map

The bridge maps SPI flash through two address aliases separated by
`0x20000000`: cached (`0x8C...`) and uncached (`0xAC...`). Writes always target
the uncached alias (`addr | 0x20000000`).

| Flash offset | Uncached address | Size      | Contents                                     |
| ------------ | ---------------- | --------- | -------------------------------------------- |
| `0x00000`    | `0xAC000000`     | `0x04000` | Empty (`0xFF`)                               |
| `0x04000`    | `0xAC004000`     | `0x00800` | Active firmware header                       |
| `0x04800`    | `0xAC004800`     | `0x00800` | TLV configuration block (outside CRC32)      |
| `0x08000`    | `0xAC008000`     | `0x04000` | Erased scratch area (`0xFF`)                 |
| `0x13000`    | `0xAC013000`     | `0x0D000` | Golden/recovery firmware payload             |
| `0x20000`    | `0xAC020000`     | `0x60000` | Main firmware payload                        |

## Firmware header layout

The first `0x60` bytes of a firmware image (and of flash offset `0x04000`) use
little-endian 32-bit fields:

| Offset       | Size  | Field                                                       |
| ------------ | ----- | ----------------------------------------------------------- |
| `0x00`       | `4`   | Signature (`0x97463136` main, `0x79817981` golden)          |
| `0x10`       | `4`   | CRC32 of the payload region (`[header_size : total_size]`)  |
| `0x14`       | `4`   | Header size                                                 |
| `0x18`       | `4`   | Payload size                                                |
| `0x1C..0x27` | `12`  | Descriptor 0 (payload): `(src_offset, dst_addr, length)`    |
| `0x28..0x33` | `12`  | Descriptor 1 (header): `(src_offset, dst_addr, length)`     |
| `0x4C`       | `4`   | Version major                                               |
| `0x50`       | `4`   | Version minor                                               |
| `0x54`       | `4`   | Version build                                               |
| `0x58`       | `4`   | Build ID                                                    |

## TLV configuration block

Offset `0x04800` stores a `0x800`-byte TLV block that is excluded from the
firmware payload CRC32 and preserved across updates:

- `0x00` bytes are padding; `0xFF` terminates the used region when the rest of
  the block is `0xFF`.
- String tags (`0x05` `PRODUCT`, `0x06` `MANUFACTURE`, `0x07` `SERIAL`) are
  variable-length: `[tag, total_len, str_type, utf16le_bytes...]`.
- Fixed-width tags are `[tag, value_bytes...]` with little-endian encoding for
  integers up to 4 bytes.
- `0x1E` (`FORCE_USB_QUIRK`) is **4 bytes** wide.
- `0x0C` (`SCSI_VENDOR_PAD`, 8 bytes) and `0x0D` (`SCSI_PRODUCT`, 16 bytes) are
  fixed-width ASCII fields.

## Two-stage backwards flashing state machine

Updating main firmware is performed in two stages so the active image is never
overwritten in place:

1. **Stage 1 (`flash-golden`, starting in `0bda:9210` / `mode=2`)**:
   - Read and preserve the existing `0x800`-byte TLV config block at
     `0xAC004800`.
   - Write the golden firmware payload descriptor sectors backwards (end to
     start), unlocking and verifying readback of each 4 KB sector (up to 3
     retries).
   - Read back the entire golden payload and confirm its CRC32 and exact bytes.
   - Write the golden header + preserved TLV config descriptor backwards so
     `0xAC004000` (containing the boot signature) is written last.
   - Best-effort clear bit 0 of `risc_dummy14` (`0xB35000F8`) via `E2/0xA2` and
     `E3/0x23`, then restart with `E3/0x30` (`data_out = b"\x00"`).
   - The bridge re-enumerates as **`0bda:9200` (`mode=3`)**.
2. **Stage 2 (`flash-main`, starting in `0bda:9200` / `mode=3`)**:
   - Read the preserved `0x800`-byte TLV config block and merge any requested
     overrides (validated by round-trip parsing).
   - Write the main firmware payload descriptor sectors backwards and verify
     every 4 KB sector.
   - Read back the full main payload and verify CRC32 and byte-exact contents
     before touching the header.
   - Write the main header + merged TLV config descriptor backwards so
     `0xAC004000` is committed last.
   - Restart with `E3/0x30` (`data_out = b"\x00"`).
   - The bridge re-enumerates as **`0bda:9210` (`mode=2`)** running the new
     main firmware.

## Acknowledgments

Protocol notes and cross-checks benefited from the public research in
[`aardbol/rtl9210-linux`](https://github.com/aardbol/rtl9210-linux),
[`bensuperpc/rtl9210`](https://github.com/bensuperpc/rtl9210), and the
Station-Drivers RTL9210 community threads.
