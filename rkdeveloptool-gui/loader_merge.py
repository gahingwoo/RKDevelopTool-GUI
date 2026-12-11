"""
Builds a Rockchip Loader (the file rkdeveloptool's `db` and `ul` take) from
the pieces in Rockchip's rkbin repository, the way rkbin's boot_merger does.

rkbin ships no ready-made Loader, only the DDR init, usbplug and SPL blobs
plus an RKBOOT/<CHIP>MINIALL.ini saying how to combine them, and boot_merger
itself is an x86 Linux binary. The layout here follows the open-source
boot_merger.c (rockchip-linux/u-boot, tools/rockchip) for the original
"BOOT" format. The newer "LDR " format used by NEWIDB chips (RK35xx, RV1106,
...) adds a "UsbHead" and a "FlashHead" entry, each an idblock header (magic,
image table, SHA-256 of each image; see header0_info_v2 in mainline U-Boot's
tools/rkcommon.c). An unsigned header is RKNS and carries a SHA-256 of
itself at 0x600; a signed one is RKSS and carries an RSA-PSS signature
there instead. Its details were
read off Rockchip-built loaders: generating rk3576_spl_loader_v1.09.107.bin
and rk3588_spl_loader_v1.15.113.bin from the matching rkbin commits gives
the same bytes apart from the build time and the CRC that covers it.
"""
import configparser
import hashlib
import struct
import time

from .rkfw import rkcrc32

TAG_BOOT = b"BOOT"
TAG_LDR = b"LDR "
MERGER_VERSION_BOOT = 0x01030000
MERGER_VERSION_LDR = 0x01000000

HEADER_SIZE = 102
ENTRY_SIZE = 57
NAME_CHARS = 20
SECTOR = 512
DEFAULT_ALIGN = 2048        # boot_merger's ENTRY_ALIGN

ENTRY_471 = 1
ENTRY_472 = 2
ENTRY_LOADER = 4

RKNS_MAGIC = b"RKNS"
RKSS_MAGIC = b"RKSS"
RKNS_HASH_AT = 0x600
RKNS_WORDS_AT = 0x58        # [BOOT1_PARAM] WORD_0..WORD_7
RKNS_IMAGES_AT = 0x78
RKNS_IMAGE_SIZE = 88
RKNS_MAX_IMAGES = 4
RKNS_KEY_AT = 0x200         # RKSS: RSA modulus (little-endian)
RKNS_EXPONENT_AT = 0x400    # RKSS: RSA exponent (little-endian)

# The "LDR " header records both flags just before its reserved area.
LDR_SIGN_FLAG_AT = 0x2b     # 'S' for a signed Loader
LDR_RC4_FLAG_AT = 0x2c      # non-zero: loader entries are RC4 encrypted

_RC4_KEY = bytes([124, 78, 3, 4, 85, 5, 9, 7, 45, 44, 123, 56, 23, 13, 23, 17])


class LoaderMergeError(Exception):
    """The INI doesn't describe a Loader this module knows how to build."""


def _rc4_stream(length):
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + _RC4_KEY[i % len(_RC4_KEY)]) & 0xFF
        s[i], s[j] = s[j], s[i]
    out = bytearray(length)
    i = j = 0
    for x in range(length):
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out[x] = s[(s[i] + s[j]) & 0xFF]
    return bytes(out)


def _xor(data, stream):
    n = len(data)
    return (int.from_bytes(data, "little") ^ int.from_bytes(stream[:n], "little")) \
        .to_bytes(n, "little")


def rc4(data):
    """Rockchip's P_RC4 over the whole buffer (it is its own inverse)."""
    return _xor(data, _rc4_stream(len(data)))


def rc4_sectors(data):
    """P_RC4 restarted every 512 bytes, as boot_merger stores loader entries."""
    stream = _rc4_stream(SECTOR)
    return b"".join(_xor(data[i:i + SECTOR], stream) for i in range(0, len(data), SECTOR))


def _pad(data, align):
    return data + b"\0" * (-len(data) % align)


def _flag(cfg, section, key):
    return cfg.get(section, key, fallback="").strip().lower() == "true"


def _int(value, default=0):
    value = (value or "").strip()
    if not value:
        return default
    return int(value, 0)


def parse_ini(text):
    """The parts of an RKBOOT .ini that decide what goes into the Loader."""
    cfg = configparser.ConfigParser(strict=False, interpolation=None)
    cfg.optionxform = str
    try:
        cfg.read_string(text)
    except configparser.Error as exc:
        raise LoaderMergeError(f"can't read the RKBOOT ini: {exc}") from exc

    def paths(section):
        count = _int(cfg.get(section, "NUM", fallback="0"))
        found = [cfg.get(section, f"Path{i}", fallback="").strip() for i in range(1, count + 1)]
        if not all(found):
            raise LoaderMergeError(f"[{section}] lists fewer paths than NUM")
        return found

    try:
        loaders = []
        for i in range(1, _int(cfg.get("LOADER_OPTION", "NUM", fallback="0")) + 1):
            name = cfg.get("LOADER_OPTION", f"LOADER{i}").strip()
            param = f"LOADER{i}_PARAM"
            loaders.append({
                "name": name,
                "path": cfg.get("LOADER_OPTION", name).strip(),
                "address": _int(cfg.get(param, "LOAD_ADDR", fallback=""), 0xFFFFFFFF),
                "flag": _int(cfg.get(param, "FLAG", fallback="")),
            })
        options = {
            "chip": cfg.get("CHIP_NAME", "NAME").strip(),
            "major": _int(cfg.get("VERSION", "MAJOR")),
            "minor": _int(cfg.get("VERSION", "MINOR"), 0),
            "code471": paths("CODE471_OPTION"),
            "code471_sleep": _int(cfg.get("CODE471_OPTION", "Sleep", fallback="")),
            "code472": paths("CODE472_OPTION"),
            "code472_sleep": _int(cfg.get("CODE472_OPTION", "Sleep", fallback="")),
            "loaders": loaders,
            "output": cfg.get("OUTPUT", "PATH").strip(),
            "new_idb": _flag(cfg, "SYSTEM", "NEWIDB"),
            "align": _int(cfg.get("SYSTEM", "ALIGN", fallback="")) * SECTOR or DEFAULT_ALIGN,
            "rc4_471": not _flag(cfg, "FLAG", "471_RC4_OFF"),
            "words": [_int(cfg.get("BOOT1_PARAM", f"WORD_{i}", fallback="")) for i in range(8)],
        }
    except (configparser.Error, ValueError) as exc:
        raise LoaderMergeError(f"incomplete RKBOOT ini: {exc}") from exc
    if not options["code471"] or not options["code472"] or not loaders:
        raise LoaderMergeError("the RKBOOT ini has no DDR, usbplug or loader entries")
    if options["new_idb"] and max(len(options["code471"]) + len(options["code472"]),
                                  len(loaders)) > RKNS_MAX_IMAGES:
        raise LoaderMergeError("more images than an RKNS header holds")
    return options


def blob_paths(options):
    """Every rkbin file the Loader is built from, without duplicates."""
    seen = []
    for path in options["code471"] + options["code472"] + [l["path"] for l in options["loaders"]]:
        if path not in seen:
            seen.append(path)
    return seen


def _chip_type(chip):
    # "RK3576" -> the ASCII of "3576" read as a big-endian word.
    return int.from_bytes(chip[2:6].encode("ascii").ljust(4, b"\0"), "big")


def _bcd(value):
    return ((value // 10 % 10) << 4) | (value % 10)


def _entry_name(path, new):
    # The file name up to the extension, cut to fit the entry. The current
    # boot_merger stops at the first dot ("rk3576_usbplug_v1"), the
    # open-source one at the last and one character shorter.
    base = path.rsplit("/", 1)[-1]
    if new:
        return base.split(".", 1)[0][:NAME_CHARS]
    if "." in base:
        base = base[:base.rindex(".")]
    return base[:NAME_CHARS - 1]


def _rkns_header(images, size, words=None):
    """An RKNS header of `size` bytes for `images` [(data, address, flag)],
    which follow it back to back."""
    header = bytearray(size)
    header[0:4] = RKNS_MAGIC
    struct.pack_into("<II", header, 8, (len(images) << 16) + 384, 1)   # 1: SHA-256
    for i, word in enumerate(words or ()):
        struct.pack_into("<I", header, RKNS_WORDS_AT + 4 * i, word)
    sector = size // SECTOR
    for i, (data, address, flag) in enumerate(images):
        at = RKNS_IMAGES_AT + i * RKNS_IMAGE_SIZE
        count = len(data) // SECTOR
        struct.pack_into("<IIII", header, at, (count << 16) + sector, address, flag, i + 1)
        header[at + 24:at + 56] = hashlib.sha256(data).digest()
        sector += count
    header[RKNS_HASH_AT:RKNS_HASH_AT + 32] = hashlib.sha256(header[:RKNS_HASH_AT]).digest()
    return bytes(header)


def merge(options, read, when=None):
    """Build the Loader. `read(path)` returns the bytes of an rkbin file;
    `when` is a time.struct_time for the header (default: now, local)."""
    new = options["new_idb"]
    align = options["align"] if new else DEFAULT_ALIGN
    blobs = {path: read(path) for path in blob_paths(options)}

    def padded(path, sectors):
        data = blobs[path]
        if sectors:
            data = _pad(data, SECTOR)
        return _pad(data, align)

    # (type, name, delay, stored bytes)
    entries = []
    usb = [padded(p, False) for p in options["code471"] + options["code472"]]
    flash = [(padded(l["path"], True), l["address"], l["flag"]) for l in options["loaders"]]
    if new:
        entries.append((ENTRY_471, "UsbHead", options["code471_sleep"],
                        _rkns_header([(d, 0xFFFFFFFF, 0) for d in usb], align,
                                     options["words"])))
    for path, data in zip(options["code471"], usb):
        stored = rc4(data) if options["rc4_471"] else data
        entries.append((ENTRY_471, _entry_name(path, new), options["code471_sleep"], stored))
    for path, data in zip(options["code472"], usb[len(options["code471"]):]):
        stored = rc4(data) if options["rc4_471"] else data
        entries.append((ENTRY_472, _entry_name(path, new), options["code472_sleep"], stored))
    if new:
        entries.append((ENTRY_LOADER, "FlashHead", 0,
                        rc4_sectors(_rkns_header(flash, align, options["words"]))))
    for loader, (data, _, _) in zip(options["loaders"], flash):
        entries.append((ENTRY_LOADER, loader["name"][:NAME_CHARS], 0, rc4_sectors(data)))

    counts = [sum(1 for e in entries if e[0] == t) for t in (ENTRY_471, ENTRY_472, ENTRY_LOADER)]
    when = when or time.localtime()
    header = bytearray(HEADER_SIZE)
    if new:
        version = (options["major"] << 8) | (options["minor"] & 0xFF)
    else:
        version = (_bcd(options["major"]) << 8) | _bcd(options["minor"])
    struct.pack_into("<4sHII", header, 0, TAG_LDR if new else TAG_BOOT, HEADER_SIZE,
                     version, MERGER_VERSION_LDR if new else MERGER_VERSION_BOOT)
    struct.pack_into("<HBBBBBI", header, 14, when.tm_year, when.tm_mon, when.tm_mday,
                     when.tm_hour, when.tm_min, when.tm_sec, _chip_type(options["chip"]))
    offset = HEADER_SIZE
    at = 25
    for count in counts:
        struct.pack_into("<BIB", header, at, count, offset, ENTRY_SIZE)
        offset += count * ENTRY_SIZE
        at += 6
    header[at + 1] = 1                      # rc4Flag: no --rc4
    if new:
        header[at + 2] = 1
        header[at + 3] = 1 if options["align"] != DEFAULT_ALIGN else 0

    table = bytearray()
    data_at = offset
    for kind, name, delay, stored in entries:
        entry = bytearray(ENTRY_SIZE)
        struct.pack_into("<BI", entry, 0, ENTRY_SIZE, kind)
        entry[5:5 + 2 * len(name)] = name.encode("utf-16-le")
        struct.pack_into("<III", entry, 45, data_at, len(stored), delay)
        table += entry
        data_at += len(stored)

    out = bytes(header) + bytes(table) + b"".join(e[3] for e in entries)
    return out + struct.pack("<I", rkcrc32(out))


# The boot ROM of a NEWIDB chip reads its bootloader from this sector.
IDB_SECTOR = 0x40


def loader_entries(data):
    """[(type, name, bytes)] of a Loader file, in file order."""
    if len(data) < HEADER_SIZE or data[:4] not in (TAG_BOOT, TAG_LDR):
        raise LoaderMergeError("not a Rockchip Loader")
    entries = []
    at = 25
    for _ in range(3):
        count, offset, size = struct.unpack_from("<BIB", data, at)
        at += 6
        for i in range(count):
            entry = data[offset + i * size:offset + (i + 1) * size]
            if len(entry) < ENTRY_SIZE:
                raise LoaderMergeError("Loader entry table is cut short")
            kind, = struct.unpack_from("<I", entry, 1)
            name = entry[5:45].decode("utf-16-le", "replace").split("\0")[0]
            data_at, data_size, _ = struct.unpack_from("<III", entry, 45)
            if data_at + data_size > len(data):
                raise LoaderMergeError(f"Loader entry {name} runs past the end")
            entries.append((kind, name, data[data_at:data_at + data_size]))
    return entries


def _mgf1(seed, length):
    """MGF1 with SHA-256, as RSA-PSS uses it."""
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hashlib.sha256(seed + counter.to_bytes(4, "big")).digest()
        counter += 1
    return bytes(out[:length])


def _verify_pss(message, signature, modulus, exponent):
    """Verify an RSA-PSS/SHA-256 signature with the salt length equal to the
    digest length, as rk_sign_tool writes it (little-endian on disk)."""
    bits = modulus.bit_length()
    if bits < 1024:
        return False
    em_len = (bits - 1 + 7) // 8
    if len(signature) < em_len:
        return False
    value = int.from_bytes(signature[:em_len], "little")
    if value >= modulus:
        return False
    em = pow(value, exponent, modulus).to_bytes(em_len, "big")
    h_len = hashlib.sha256().digest_size
    if em_len < h_len + 2 or em[-1] != 0xBC:
        return False
    db_len = em_len - h_len - 1
    masked_db = em[:db_len]
    digest = em[db_len:db_len + h_len]
    unused = 8 * em_len - (bits - 1)
    if unused and masked_db[0] >> (8 - unused):
        return False
    db = bytes(a ^ b for a, b in zip(masked_db, _mgf1(digest, db_len)))
    db = bytes([db[0] & (0xFF >> unused)]) + db[1:]
    padding_len = db_len - h_len - 1
    if padding_len < 0 or any(db[:padding_len]) or db[padding_len] != 1:
        return False
    salt = db[padding_len + 1:]
    expected = hashlib.sha256(b"\0" * 8 + hashlib.sha256(message).digest() + salt).digest()
    return digest == expected


def _idblock_problem(idb):
    """Why `idb` isn't a bootloader image the boot ROM would accept, or None."""
    if len(idb) < RKNS_HASH_AT + 32:
        return "the header is cut short"
    magic = idb[:4]
    if magic == RKNS_MAGIC:
        if hashlib.sha256(idb[:RKNS_HASH_AT]).digest() != idb[RKNS_HASH_AT:RKNS_HASH_AT + 32]:
            return "the header hash doesn't match"
    elif magic == RKSS_MAGIC:
        if len(idb) < RKNS_EXPONENT_AT + 16:
            return "the signed header is cut short"
        flags, = struct.unpack_from("<I", idb, 12)
        if not flags & 1:
            return "the signed header uses an unsupported hash"
        modulus = int.from_bytes(idb[RKNS_KEY_AT:RKNS_EXPONENT_AT], "little")
        exponent = int.from_bytes(idb[RKNS_EXPONENT_AT:RKNS_EXPONENT_AT + 16], "little")
        em_len = (modulus.bit_length() - 1 + 7) // 8 if modulus.bit_length() >= 1024 else 0
        if not em_len or len(idb) < RKNS_HASH_AT + em_len:
            return "the signed header is cut short"
        signature = idb[RKNS_HASH_AT:RKNS_HASH_AT + em_len]
        if not _verify_pss(idb[:RKNS_HASH_AT], signature, modulus, exponent):
            return "the signature doesn't verify"
    else:
        return f"its magic is {magic!r}, not RKNS or RKSS"
    for i in range(RKNS_MAX_IMAGES):
        at = RKNS_IMAGES_AT + i * RKNS_IMAGE_SIZE
        if at + RKNS_IMAGE_SIZE > len(idb):
            return "the image table is cut short"
        size_and_off, = struct.unpack_from("<I", idb, at)
        if not size_and_off:
            continue
        start, count = (size_and_off & 0xFFFF) * SECTOR, (size_and_off >> 16) * SECTOR
        image = idb[start:start + count]
        if len(image) != count or hashlib.sha256(image).digest() != idb[at + 24:at + 56]:
            return f"component {i + 1} doesn't match its hash"
    return None


def _check_rkns(idb):
    """Kept for callers of the old name; True when `idb` verifies."""
    return _idblock_problem(idb) is None


def idblock_from_loader(data):
    """The bootloader image a NEWIDB ("LDR ") Loader puts at IDB_SECTOR:
    its FlashHead and the loader entries after it, decrypted, which is what
    rkbin's *_idblock_*.img holds. None for an old "BOOT" Loader, whose IDB
    rkdeveloptool's ul writes correctly. Raises LoaderMergeError when the
    result doesn't verify, so nothing broken gets written.

    Both unsigned (RKNS) and signed (RKSS) Loaders are accepted: the
    signature is checked with the key embedded in the FlashHead itself.

    rkdeveloptool 1.32's ul doesn't know the NEWIDB layout: on an RK3576 it
    wrote an RKNS header whose image hashes didn't match what followed, the
    boot ROM rejected it and the board came back in Maskrom.
    """
    if data[:4] != TAG_LDR:
        return None
    entries = loader_entries(data)
    encrypted = data[LDR_RC4_FLAG_AT] != 0
    flash = [(name, rc4_sectors(blob) if encrypted else blob)
             for kind, name, blob in entries if kind == ENTRY_LOADER]
    start = next((i for i, (name, _) in enumerate(flash) if name == "FlashHead"), None)
    if start is None:
        start = next((i for i, (_, blob) in enumerate(flash)
                      if blob[:4] in (RKNS_MAGIC, RKSS_MAGIC)), None)
    if start is None:
        raise LoaderMergeError("the Loader has no FlashHead")
    idb = b"".join(blob for _, blob in flash[start:])
    problem = _idblock_problem(idb)
    if problem:
        raise LoaderMergeError(f"the Loader's bootloader image doesn't verify ({problem})")
    return idb
