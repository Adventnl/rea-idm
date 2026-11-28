# IDM 6.43 build 19

## Artifact identity

| Artifact | SHA-256 |
| --- | --- |
| `idman643build19.exe` installer | `ab577063d4d157cacf126d38db237886493e5888a3e1e259dfb72e95b297376b` |
| Embedded `IDMan.exe` | `cd14784a3b8ad439e423083229709cc0881c0b794a8ab6f49c357639336bd1f5` |

Hopper's installer document had entry point `0x405b7a`. The outer PE's last section ends at file offset `0x17400`, where the appended payload begins. The first zlib member contains an installation manifest that maps entry 5 to `IDMan.exe`. Its member header is at `0xb4bea`. The zlib stream begins 32 bytes after the header and occupies 2,862,197 bytes. Decompression produces the 6,734,704-byte PE32 x86 executable.

REA 6.7.0 identified the inner PE's resources in evidence `ev_7649d44e4bfdc1cc90c40e60c4d67b059584067b741db89ab0fbe398f1e6088f`. The English version resource starts at file offset `0x5ee3d8`. Its fields identify the original filename as `IDMan.exe` and the file version as `6.43.19.2`.

To reproduce the single-member extraction for this exact installer, verify its hash above and run the following from the repository root. The output file is created beside the installer and is only needed for analysis.

```python
from pathlib import Path
import zlib

installer = Path("idman643build19.exe").read_bytes()
start = 0xB4BEA + 32
with Path("IDMan.exe").open("xb") as output:
    output.write(zlib.decompress(installer[start:start + 2862197]))
```

## Download behavior

| Static observation in `IDMan.exe` | What it establishes |
| --- | --- |
| Hopper shows `sub_58e630` preparing two 64-bit arguments, pushing the format string at VA `0x740db0` from instruction `0x58eb1d`, then calling `0x6aa1f8`. The end offset is calculated as start plus length minus one. | One request path builds a bounded `Range: bytes=start-end` header. |
| `Content-Range:`, `accept-ranges:`, and `If-Range:` appear at VAs `0x740360`, `0x741070`, and `0x7467b0`. | The static image contains HTTP range and conditional-range header strings. |
| `MaxConnectionsNumber` appears at VA `0x730cbc`. | The static image contains a maximum-connections setting name. |

Tonec describes how IDM divides remaining work among available connections, saves segment positions, and assembles the finished file. Its main-dialog guide documents queues, scheduling, and pause and resume. The original executable was inspected statically. Its live scheduler, browser integration, and on-disk state layout remain unverified. [Tonec segmentation guide](https://support.internetdownloadmanager.com/support/segmentation.html) · [Tonec main-dialog guide](https://license.internetdownloadmanager.com/support/using_idm/using_idm.html)

Slipstream implements these workflows with its own source and interface. Workers request bounded ranges and split unrequested bytes when more workers are available. Slipstream persists the segment boundaries and reuses HTTP/1.1 sockets after reading complete responses. It checks the final URL, validator, byte bounds, and total length before combining data. It falls back to one fresh stream when range responses are unsuitable. [RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html#section-14)
