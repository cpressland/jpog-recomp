"""Small made-up inputs for test_tools.py, laid out as the real ones are:
an ISO 9660 image, a Microsoft cabinet (or a set of two), a PE file. Nothing
in them comes from a game. The same file is in each recomp's repository.
"""
import struct
import zlib

SECTOR = 2048


# ---- ISO 9660 ----------------------------------------------------------------

def _record(name, lba, size, folder, when=(100, 3, 24, 12, 30, 0, 4)):
    """when: years since 1900, month, day, h, m, s, quarter hours ahead of GMT."""
    n = 33 + len(name) + (1 - len(name) % 2)
    r = bytearray(n)
    r[0] = n
    struct.pack_into('<I', r, 2, lba)
    struct.pack_into('>I', r, 6, lba)
    struct.pack_into('<I', r, 10, size)
    struct.pack_into('>I', r, 14, size)
    struct.pack_into('<6Bb', r, 18, *when)
    r[25] = 2 if folder else 0
    r[32] = len(name)
    r[33:33 + len(name)] = name
    return bytes(r)


def make_iso(path, files, joliet=True):
    """files: {'Folder/Long name.txt': bytes}, a name ending in '/' an empty
    folder. The plain tree has upper-case names with ;1, the Joliet one the
    names as given."""
    image, room = {}, {'folder': 40, 'file': 400}              # folders first, as on a disc

    def put(data, kind):
        lba = room[kind]
        image[lba] = data
        room[kind] += max(1, -(-len(data) // SECTOR))
        return lba

    where = {n: put(d, 'file') for n, d in files.items() if not n.endswith('/')}

    def tree(prefix, encode):
        """The extent of one folder, its sub-folders written first."""
        entries, seen = [], set()
        for n in sorted(files):
            if not n.startswith(prefix) or n == prefix:
                continue
            head, slash, _ = n[len(prefix):].partition('/')
            if head in seen:
                continue
            seen.add(head)
            if slash:
                lba, size = tree(prefix + head + '/', encode)
                entries.append((encode(head, True), lba, size, True))
            else:
                entries.append((encode(head, False), where[n], len(files[n]), False))
        out = b''
        for e in [(b'\0', 0, SECTOR, True), (b'\1', 0, SECTOR, True)] + entries:
            r = _record(*e)
            if len(out) % SECTOR + len(r) > SECTOR:         # a record never crosses a sector
                out += b'\0' * (-len(out) % SECTOR)
            out += r
        out += b'\0' * (-len(out) % SECTOR)
        return put(out, 'folder'), len(out)

    def descriptor(kind, encode, escapes=b''):
        lba, size = tree('', encode)
        d = bytearray(SECTOR)
        d[0], d[1:6], d[6] = kind, b'CD001', 1
        d[88:88 + len(escapes)] = escapes
        d[156:190] = _record(b'\0', lba, size, True)
        return bytes(d)

    image[16] = descriptor(1, lambda n, folder: (n.upper() + ('' if folder else ';1')).encode('latin-1'))
    end = 17
    if joliet:
        image[17] = descriptor(2, lambda n, folder: (n + ('' if folder else ';1')).encode('utf-16-be'), b'%/E')
        end = 18
    image[end] = b'\xffCD001\x01'
    with open(path, 'wb') as f:
        for lba, data in image.items():
            f.seek(lba * SECTOR)
            f.write(data)
        f.truncate(room['file'] * SECTOR)


# ---- cabinets ----------------------------------------------------------------

def mszip(data, step=32768):
    """[(CK block, its uncompressed size)], each using the ones before it."""
    out = []
    for i in range(0, len(data), step):
        before = data[max(0, i - 32768):i]
        c = zlib.compressobj(9, zlib.DEFLATED, -15, **({'zdict': before} if before else {}))
        out.append((b'CK' + c.compress(data[i:i + step]) + c.flush(), len(data[i:i + step])))
    return out


def cabinet(files, blocks, kind, flags=0, index=0, set_id=7, names=b''):
    """One cabinet of one folder. files: [(name, size, offset, folder index)]."""
    head = 36 + len(names) + 8
    table = b''
    for name, size, offset, folder in files:
        table += struct.pack('<IIHHHH', size, offset, folder, (20 << 9) | (3 << 5) | 24, 12 << 11, 0x20)
        table += name.encode('latin-1') + b'\0'
    data = b''.join(struct.pack('<IHH', 0, len(d), u) + d for d, u in blocks)
    at = head + len(table)
    return struct.pack('<4sIIIIIBBHHHHH', b'MSCF', 0, at + len(data), 0, head, 0, 3, 1, 1, len(files),
                       flags, set_id, index) + names + struct.pack('<IHH', at, len(blocks), kind) + table + data


def make_cab(files, kind=1, blocks=None):
    """{name: bytes} as a cabinet: stored (0) or MSZIP (1)."""
    whole, rows = b'', []
    for name, data in files.items():
        rows.append((name, len(data), len(whole), 0))
        whole += data
    if blocks is None:
        blocks = mszip(whole) if kind == 1 else [(whole[i:i + 32768], len(whole[i:i + 32768]))
                                                 for i in range(0, len(whole), 32768)]
    return cabinet(rows, blocks, kind)


def make_cab_pair(first, spanning, last):
    """Two cabinets of one set, each a (name, bytes): the folder goes on from
    one to the next, with `spanning` and a data block both split between them."""
    whole = first[1] + spanning[1] + last[1]
    blocks = mszip(whole)
    k = len(blocks) // 2
    data, size = blocks[k]
    cut = len(data) // 2
    a = cabinet([(first[0], len(first[1]), 0, 0), (spanning[0], len(spanning[1]), len(first[1]), 0xFFFE)],
                blocks[:k] + [(data[:cut], 0)], 1, flags=2, index=0, names=b'two.cab\0\0')
    b = cabinet([(spanning[0], len(spanning[1]), len(first[1]), 0xFFFD),
                 (last[0], len(last[1]), len(first[1]) + len(spanning[1]), 0)],
                [(data[cut:], size)] + blocks[k + 1:], 1, flags=1, index=1, names=b'one.cab\0\0')
    return a, b


# ---- PE files ----------------------------------------------------------------

CODE, DATA = 0x60000020, 0xC0000040


def make_pe(path, base, sections, relocations=()):
    """A 32-bit DLL. sections: [(name, bytes, characteristics)], one a page from
    RVA 0x1000; relocations: the RVAs of the dwords holding addresses."""
    sections = list(sections)
    if relocations:
        blocks = b''
        for page in sorted({r & ~0xFFF for r in relocations}):
            rows = [0x3000 | (r & 0xFFF) for r in sorted(relocations) if r & ~0xFFF == page]
            rows += [0] * (len(rows) % 2)                   # padding to a dword
            blocks += struct.pack('<II', page, 8 + 2 * len(rows)) + struct.pack(f'<{len(rows)}H', *rows)
        sections.append(('.reloc', blocks, 0x42000040))
    rva, at, table, body = 0x1000, 0x400, b'', b''
    reloc = (0, 0)
    for name, data, flags in sections:
        raw = data + b'\0' * (-len(data) % 0x200)
        table += struct.pack('<8sIIIIIIHHI', name.encode(), len(data), rva, len(raw), at, 0, 0, 0, 0, flags)
        if name == '.reloc':
            reloc = (rva, len(data))
        body += raw
        at += len(raw)
        rva += -(-len(data) // 0x1000) * 0x1000
    opt = struct.pack('<HBBIIIIIIIIIHHHHHHIIIIHHIIIIII', 0x10B, 6, 0, 0, 0, 0, 0x1000, 0x1000, 0x2000, base, 0x1000,
                      0x200, 4, 0, 0, 0, 4, 0, 0, rva, 0x400, 0, 2, 0, 0x100000, 0x1000, 0x100000, 0x1000, 0, 16)
    folders = [(0, 0)] * 16
    folders[5] = reloc
    opt += b''.join(struct.pack('<II', *d) for d in folders)
    head = b'MZ' + b'\0' * 58 + struct.pack('<I', 0x40)
    head += b'PE\0\0' + struct.pack('<HHIIIHH', 0x14C, len(sections), 0x38DB8658, 0, 0, len(opt), 0x2102)
    with open(path, 'wb') as f:
        f.write((head + opt + table).ljust(0x400, b'\0') + body)
